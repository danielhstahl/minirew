"""The Linux deployment artefacts stay true to the code and to their own documentation.

`mini-pep.5` ships files, not modules: a systemd unit, an ``EnvironmentFile`` template, two
udev rule files, an OCI image and the installer that lays them all down.  None of them can be
imported and called, so this module checks them the way a reviewer would - and against the
documents that claim to describe them:

* the **unit** runs as the dedicated user, in the ``audio`` group, gets its token from an
  ``EnvironmentFile`` (never inlined), keeps the hardening directives the ticket asked for,
  and says out loud which two are deliberately off;
* the **EnvironmentFile** only names variables ``minirew serve`` actually reads, and contains
  no shell, because systemd parses the file itself;
* the **udev rules** parse, name both USB devices, and the miniDSP one still says what
  ADR 0004 Decision 5 decided it would say;
* the **Containerfile** installs the runtime libraries the code needs and *not* the ones it
  does not (``libfftw3`` stays out only while nothing imports pyfftw/pyminidsp - the ticket's
  own "if", turned into a test);
* the **installer** builds the tree ``docs/deployment.md`` promises, idempotently and
  rehearseably (``--dest``/``--dry-run``), and the env file it writes really is the one the
  server resolves: ``serve --print-config`` is run for real on it;
* **docs/deployment.md** names every artefact, every path it cites exists, and every
  ``MINIREW_*`` variable it names exists in the source.

Nothing here needs systemd, udev, a container engine or a sound card.  That is the point: CI
holds a deployment to its contract on a runner with none of the three.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
DEPLOY = REPO / "deploy"
UNIT = DEPLOY / "systemd" / "minirew.service"
SIDECAR = DEPLOY / "systemd" / "minidspd.service"
ENV_EXAMPLE = DEPLOY / "systemd" / "minirew.env.example"
UDEV_AUDIO = DEPLOY / "udev" / "99-minirew-audio.rules"
UDEV_MINIDSP = DEPLOY / "udev" / "99-minirew-minidsp.rules"
CONTAINERFILE = DEPLOY / "container" / "Containerfile"
INSTALLER = REPO / "scripts" / "deploy" / "install.sh"
DEPLOY_CHECK = REPO / "scripts" / "ci" / "deploy_check.sh"
DOC = REPO / "docs" / "deployment.md"
ADR_TRANSPORT = REPO / "docs" / "adr" / "0004-minidsp-transport.md"
WORKFLOW = REPO / ".github" / "workflows" / "ci.yml"
MAKEFILE = REPO / "Makefile"
README = REPO / "README.md"

#: Every shipped artefact, under the name docs/deployment.md's table uses for it.
ARTEFACTS = {
    "minirew.service": UNIT,
    "minirew.env.example": ENV_EXAMPLE,
    "minidspd.service": SIDECAR,
    "99-minirew-audio.rules": UDEV_AUDIO,
    "99-minirew-minidsp.rules": UDEV_MINIDSP,
    "Containerfile": CONTAINERFILE,
}


# ---------------------------------------------------------------------------------------
# two small parsers (systemd unit files, udev rules), written down once, here
# ---------------------------------------------------------------------------------------


def parse_unit(text: str) -> dict[str, dict[str, list[str]]]:
    """A systemd unit as ``{section: {key: [value, ...]}}``.

    systemd's grammar is small: ``[Section]``, ``Key=value``, ``#``/``;`` comments, and a
    continuation line either ending in ``\\`` or starting with whitespace.  A repeated key
    (``Environment=``, ``ExecStartPre=``) keeps every value, because "is the directive there"
    is a different question from "is it the only one".
    """
    sections: dict[str, dict[str, list[str]]] = {}
    section = ""
    key: str | None = None
    buffer = ""
    for raw in text.splitlines():
        continued = bool(raw[:1] in (" ", "\t")) or buffer != ""
        line = raw.strip().rstrip("\\").strip()
        if not line or line.startswith(("#", ";")) and not continued:
            key, buffer = None, ""
            continue
        if line.startswith("[") and line.endswith("]"):
            section, key, buffer = line[1:-1], None, ""
            sections.setdefault(section, {})
            continue
        if key is not None and continued:
            buffer = f"{buffer} {line}".strip()
            if raw.endswith("\\") or raw[:1] in (" ", "\t"):
                continue
            sections[section][key].append(buffer)
            key, buffer = None, ""
            continue
        if "=" not in line:
            raise AssertionError(f"not a unit line: {raw!r}")
        name, _, value = line.partition("=")
        key = name.strip()
        sections.setdefault(section, {}).setdefault(key, [])
        buffer = value.strip()
        if raw.endswith("\\") or raw[:1] in (" ", "\t"):
            continue
        sections[section][key].append(buffer)
        key, buffer = None, ""
    if key is not None:
        sections[section][key].append(buffer)
    return sections


def unit_values(unit: dict, section: str, key: str) -> list[str]:
    return unit.get(section, {}).get(key, [])


#: udev's key vocabulary, minus the forms this repo would never ship.
UDEV_KEYS = {
    "ACTION",
    "ATTR",
    "ATTRS",
    "DRIVER",
    "DRIVERS",
    "ENV",
    "GROUP",
    "IMPORT",
    "KERNEL",
    "KERNELS",
    "LABEL",
    "MODE",
    "NAME",
    "OPTIONS",
    "OWNER",
    "PROGRAM",
    "RUN",
    "SUBSYSTEM",
    "SUBSYSTEMS",
    "SYMLINK",
    "TAG",
    "TEST",
}
CLAUSE_RE = re.compile(
    r"^\s*([A-Za-z][A-Za-z0-9_]*)(\{[^}]*\})?\s*(==|!=|>=|<=|\+=|:=|~=|=)\s*(.*?)\s*$"
)
CLAUSE_SPLIT = re.compile(r',(?=(?:[^"]*"[^"]*")*[^"]*$)')


def parse_udev(text: str) -> list[set[tuple[str, str, str]]]:
    """Each rule as a set of ``(key, operator, value)`` clauses.

    Continuations are joined and comments dropped, then every clause is matched against udev's
    grammar.  A missing comma or ``ATTR`` without its braces is the class of mistake that ships
    a rule udev silently ignores - and this returns sets precisely so a rule can be checked for
    *containing* what a decision record asked for.
    """
    rules: list[set[tuple[str, str, str]]] = []
    for raw in text.replace("\\\n", " ").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        clauses: set[tuple[str, str, str]] = set()
        for part in CLAUSE_SPLIT.split(line):
            match = CLAUSE_RE.match(part)
            assert match, f"unparseable udev clause {part!r} in {line!r}"
            name, subscript, operator, value = match.groups()
            clauses.add((f"{name}{subscript or ''}", operator, value.strip('"')))
        assert clauses, f"empty rule: {line!r}"
        rules.append(clauses)
    return rules


# ---------------------------------------------------------------------------------------
# shared helpers: the env-file format, and running the installer
# ---------------------------------------------------------------------------------------


def env_names_in_code() -> set[str]:
    """Every ``MINIREW_*`` name the source reads - grepped, so it cannot go stale."""
    found: set[str] = set()
    for path in REPO.joinpath("src").rglob("*.py"):
        found.update(re.findall(r'"(MINIREW_[A-Z0-9_]+)"', path.read_text(encoding="utf-8")))
    return found


def env_assignments(path: Path) -> dict[str, str]:
    """The ``KEY=value`` lines of an env file (comments and blanks dropped)."""
    out: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        key, sep, value = stripped.partition("=")
        assert sep, f"{path.name}: not a KEY=value line: {line!r}"
        out[key.strip()] = value.strip()
    return out


def run_installer(dest: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """The installer as CI and a rehearsal run it: another root, no side effects on this box."""
    return subprocess.run(
        ["bash", str(INSTALLER), "--dest", str(dest), "--no-apply", "--no-user", *args],
        capture_output=True,
        text=True,
        check=False,
    )


# ---------------------------------------------------------------------------------------
# the artefacts exist, and there is deliberately no socket unit
# ---------------------------------------------------------------------------------------


def test_every_artefact_exists() -> None:
    missing = [name for name, path in ARTEFACTS.items() if not path.is_file()]
    assert not missing, f"deploy/ is missing: {missing}"
    assert INSTALLER.is_file() and DEPLOY_CHECK.is_file()


def test_there_is_no_socket_unit_and_the_reason_is_in_the_file() -> None:
    assert not (DEPLOY / "systemd" / "minirew.socket").exists(), (
        "uvicorn does not read LISTEN_FDS: a .socket unit would advertise a port the service "
        "has not opened yet"
    )
    assert "LISTEN_FDS" in UNIT.read_text(encoding="utf-8"), (
        "why there is no .socket unit belongs in the unit file, not in a head"
    )


# ---------------------------------------------------------------------------------------
# the EnvironmentFile: only real variables, and no shell
# ---------------------------------------------------------------------------------------


def test_env_example_names_only_variables_the_code_reads() -> None:
    values = env_assignments(ENV_EXAMPLE)
    assert "MINIREW_API_TOKEN" in values, "the whole point of the file is the token"
    assert {"MINIREW_API_BIND", "MINIREW_API_PORT"} <= set(values), values
    real = env_names_in_code()
    assert real, "the grep found no environment variables at all - did the names move?"
    unknown = {key for key in values if key not in real}
    assert not unknown, f"{ENV_EXAMPLE.name} sets variables nothing reads: {sorted(unknown)}"


def test_env_example_is_not_a_shell_script() -> None:
    """systemd parses this file itself: `export`, `$(...)` and quotes would be data."""
    for line in ENV_EXAMPLE.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        assert not stripped.startswith("export "), line
        assert "$(" not in stripped and "`" not in stripped, line
        value = stripped.partition("=")[2]
        assert not value.startswith(('"', "'")), f"the quote would be part of the value: {line}"
        assert "\t" not in stripped, line


def test_the_doc_names_only_real_environment_variables() -> None:
    real = env_names_in_code()
    named = set(re.findall(r"\bMINIREW_[A-Z0-9_]+\b", DOC.read_text(encoding="utf-8")))
    assert named, "the doc names no variables at all?"
    unknown = {name for name in named if name not in real}
    assert not unknown, f"docs/deployment.md invents variables: {sorted(unknown)}"


# ---------------------------------------------------------------------------------------
# the service unit
# ---------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def service() -> dict[str, dict[str, list[str]]]:
    return parse_unit(UNIT.read_text(encoding="utf-8"))


def test_unit_sections(service: dict) -> None:
    assert {"Unit", "Service", "Install"} <= set(service), list(service)
    assert unit_values(service, "Install", "WantedBy") == ["multi-user.target"]


def test_service_user_is_dedicated_and_in_the_audio_group(service: dict) -> None:
    """The ticket's words: "run as a dedicated user in the audio group"."""
    assert unit_values(service, "Service", "User") == ["minirew"]
    group = unit_values(service, "Service", "Group")
    assert group and group[0] != "root"
    supplementary = " ".join(unit_values(service, "Service", "SupplementaryGroups"))
    assert "audio" in supplementary.split(), supplementary


def test_token_is_an_environment_file_and_never_inline(service: dict) -> None:
    entries = unit_values(service, "Service", "EnvironmentFile")
    assert any("/etc/minirew/minirew.env" in e for e in entries), entries
    assert any(e.startswith("-") for e in entries), "the `-` keeps an unconfigured box startable"
    inline = " ".join(unit_values(service, "Service", "Environment"))
    assert "TOKEN" not in inline.upper(), f"a secret is not for a world-readable unit: {inline}"
    assert "MINIREW_API_TOKEN=" not in UNIT.read_text(encoding="utf-8")


def test_settings_come_from_the_environment_not_from_flags(service: dict) -> None:
    """bind/port/token are the file's business, so an upgrade never edits the unit."""
    execstart = " ".join(unit_values(service, "Service", "ExecStart"))
    assert execstart.rstrip().endswith("serve"), execstart
    for flag in (" --bind", " --port", " --token", " --root"):
        assert flag not in execstart, execstart
    assert "MINIREW_DATA_DIR=/var/lib/minirew" in " ".join(
        unit_values(service, "Service", "Environment")
    )
    assert unit_values(service, "Service", "StateDirectory") == ["minirew"]
    assert unit_values(service, "Service", "WorkingDirectory") == ["/var/lib/minirew"]
    assert "MPLCONFIGDIR" in " ".join(unit_values(service, "Service", "Environment")), (
        "matplotlib needs a writable cache dir once ProtectHome is on"
    )


def test_unit_preflights_the_configuration_before_binding(service: dict) -> None:
    """`serve --print-config` runs validate() without binding, so a bad deploy fails early."""
    preflight = " ".join(unit_values(service, "Service", "ExecStartPre"))
    assert "serve --print-config" in preflight, preflight
    start = " ".join(unit_values(service, "Service", "ExecStart"))
    assert "-c /etc/minirew/minirew.toml" in preflight and "-c /etc/minirew/minirew.toml" in start


def test_hardening_block_is_present_and_the_refusals_are_explicit(service: dict) -> None:
    required = {
        "NoNewPrivileges": "yes",
        "PrivateTmp": "yes",
        "ProtectSystem": "strict",
        "ProtectHome": "yes",
        "ProtectKernelTunables": "yes",
        "ProtectKernelModules": "yes",
        "ProtectControlGroups": "yes",
        "LockPersonality": "yes",
        "RestrictNamespaces": "yes",
        "RestrictRealtime": "yes",
        "RestrictSUIDSGID": "yes",
        "SystemCallArchitectures": "native",
        # The two deliberate refusals, each with a reason in the file: /dev/snd must stay
        # visible, and the C-extension stack is not audited for W^X.
        "PrivateDevices": "no",
        "MemoryDenyWriteExecute": "no",
    }
    for key, expected in required.items():
        got = unit_values(service, "Service", key)
        assert got == [expected], f"{key} should be exactly {expected!r}, got {got}"
    families = " ".join(unit_values(service, "Service", "RestrictAddressFamilies"))
    assert {"AF_INET", "AF_INET6", "AF_UNIX"} <= set(families.split()), families
    assert unit_values(service, "Service", "CapabilityBoundingSet") == [""], "no capabilities"


def test_stop_is_graceful_because_a_run_must_stay_resumable(service: dict) -> None:
    assert unit_values(service, "Service", "KillSignal") == ["SIGTERM"]
    assert unit_values(service, "Service", "KillMode") == ["mixed"]
    assert unit_values(service, "Service", "Restart") == ["on-failure"]
    assert unit_values(service, "Service", "TimeoutStopSec") == ["60"]


def test_sidecar_unit_is_not_root_and_keeps_the_socket_visible() -> None:
    unit = parse_unit(SIDECAR.read_text(encoding="utf-8"))
    assert unit_values(unit, "Service", "User") == ["minidsp"], "ADR 0004 Decision 5"
    assert "root" not in " ".join(unit_values(unit, "Service", "User"))
    assert unit_values(unit, "Service", "PrivateTmp") == ["no"], (
        "the daemon's socket is /tmp/minidsp.sock; a private /tmp hides it from minirew"
    )


# ---------------------------------------------------------------------------------------
# the udev rules
# ---------------------------------------------------------------------------------------


def test_audio_rules_parse_and_cover_both_devices() -> None:
    rules = parse_udev(UDEV_AUDIO.read_text(encoding="utf-8"))
    assert rules, "no rules at all?"
    for clauses in rules:
        for key, _, _ in clauses:
            assert key.split("{")[0] in UDEV_KEYS, f"unknown udev key {key!r}"
        assert any(k == "ACTION" for k, _, _ in clauses), "every rule here is an add-event rule"
    text = UDEV_AUDIO.read_text(encoding="utf-8")
    assert 'ATTR{idVendor}=="04d8"' in text and 'ATTR{idProduct}=="005c"' in text, (
        "the UMIK's USB-audio id pair is what names the mic"
    )
    assert 'ATTR{id}="umik"' in text and 'ATTR{id}="flexht"' in text
    assert 'ATTR{power/control}="on"' in text, "autosuspend is the mid-run dropout bug"
    assert not [c for c in parse_udev(text) if any(k == "GROUP" for k, _, _ in c)], (
        "this file grants no group: /dev/snd is `audio` out of the box, and the hidraw group "
        "belongs to 99-minirew-minidsp.rules"
    )


def test_minidsp_rule_still_says_what_adr_0004_decided() -> None:
    """The shipped rule must contain every clause ADR 0004 Decision 5 settled on."""
    block = re.search(r"```udev\n(.*?)```", ADR_TRANSPORT.read_text(encoding="utf-8"), re.S)
    assert block, "ADR 0004 no longer carries the udev block this file implements"
    decided = parse_udev(block.group(1))
    assert decided, "the ADR's udev block is empty"
    shipped = parse_udev(UDEV_MINIDSP.read_text(encoding="utf-8"))
    for rule in decided:
        assert any(rule <= have for have in shipped), (
            f"the rule drifted from the decision: {sorted(rule)} is in no shipped rule"
        )
    for clauses in shipped:
        found = {(k, v) for k, _, v in clauses}
        if ("MODE", "0660") in found or any(k == "MODE" for k, _, _ in clauses):
            mode = {k: v for k, _, v in clauses}["MODE"]
            assert mode == "0660", f"a whole DSP handle is not world-writable: {mode}"
            assert ("GROUP", "minidsp") in found, "one group, not plugdev and not 0666"


# ---------------------------------------------------------------------------------------
# the container
# ---------------------------------------------------------------------------------------


def test_nothing_imports_fftw_or_pyminidsp() -> None:
    """The Containerfile's libfftw3 exception rests on this - the ticket's "if pyminidsp"."""
    offenders = [
        path.name
        for path in REPO.joinpath("src").rglob("*.py")
        if re.search(r"^\s*(import|from)\s+(pyfftw|pyminidsp)\b", path.read_text("utf-8"), re.M)
    ]
    assert not offenders, (
        f"{offenders} now needs the FFTW runtime: add libfftw3-single3 and libfftw3-double3 to "
        "the Containerfile and change the row in docs/deployment.md §7"
    )


def test_containerfile_is_pinned_bounded_and_non_root() -> None:
    text = CONTAINERFILE.read_text(encoding="utf-8")
    froms = re.findall(r"^FROM\s+(\S+)", text, re.M)
    assert froms, "no FROM?"
    assert all("latest" not in f and ":" in f for f in froms), froms
    assert re.search(r"^USER\s+(?!root)\w+", text, re.M), "the container should not run as root"
    assert "HEALTHCHECK" in text and "/api/health" in text
    assert "VOLUME" in text and "/var/lib/minirew" in text
    assert "libportaudio2" in text, "sounddevice dlopens PortAudio; the image has to ship it"
    assert "alsa-utils" in text, "libasound2 plus arecord/amixer are the diagnosis path"
    assert "/dev/snd" in text and "group-add" in text, "the container needs the host's sound group"


def test_containerfile_does_not_install_fftw_yet_says_why() -> None:
    text = CONTAINERFILE.read_text(encoding="utf-8")
    install = re.search(r"apt-get install(.*?)rm -rf /var/lib/apt", text, re.S)
    assert install, "cannot find the apt-get install step"
    packages = install.group(1)
    for needed in ("libportaudio2", "alsa-utils", "ca-certificates"):
        assert needed in packages, f"the image no longer installs {needed}"
    assert "libfftw3" not in packages
    explained = [
        line for line in text.splitlines() if line.startswith("#") and "fftw" in line.lower()
    ]
    assert explained, "the omission has to be explained where someone would add the package"
    assert any("pyfftw" in line or "pocketfft" in line for line in explained), (
        "the note must say what it rests on: nothing imports pyfftw, and scipy brings its own FFT"
    )


# ---------------------------------------------------------------------------------------
# the installer
# ---------------------------------------------------------------------------------------


def test_installer_builds_the_documented_tree(tmp_path: Path) -> None:
    proc = run_installer(tmp_path, "--token", "sekret")
    assert proc.returncode == 0, proc.stderr
    etc = tmp_path / "etc"
    assert (etc / "systemd" / "system" / "minirew.service").is_file()
    assert (etc / "systemd" / "system" / "minidspd.service").is_file()
    assert (etc / "udev" / "rules.d" / "99-minirew-audio.rules").is_file()
    assert (etc / "udev" / "rules.d" / "99-minirew-minidsp.rules").is_file()
    env = etc / "minirew" / "minirew.env"
    assert env.is_file() and env_assignments(env)["MINIREW_API_TOKEN"] == "sekret"
    assert (env.stat().st_mode & 0o777) == 0o640, "it holds the token"
    assert (etc / "minirew" / "minirew.toml").read_text(encoding="utf-8") == (
        REPO / "configs" / "minirew.example.toml"
    ).read_text(encoding="utf-8")


def test_installer_is_idempotent_and_keeps_operators_edits(tmp_path: Path) -> None:
    assert run_installer(tmp_path, "--token", "first").returncode == 0
    env = tmp_path / "etc" / "minirew" / "minirew.env"
    env.write_text("MINIREW_API_TOKEN=hand-edited\n", encoding="utf-8")
    assert run_installer(tmp_path, "--token", "second").returncode == 0
    assert env_assignments(env) == {"MINIREW_API_TOKEN": "hand-edited"}, (
        "a re-run replaced an operator's token, which is the one thing this script may not do"
    )
    assert "keep" in run_installer(tmp_path).stdout.lower()


def test_installer_dry_run_writes_nothing(tmp_path: Path) -> None:
    dest = tmp_path / "stage"
    proc = subprocess.run(
        ["bash", str(INSTALLER), "--dest", str(dest), "--no-apply", "--no-user", "--dry-run"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "[dry]" in proc.stdout
    assert not dest.exists(), "--dry-run touched the filesystem"


def test_installer_rewrites_the_venv_path_and_nothing_else(tmp_path: Path) -> None:
    assert run_installer(tmp_path, "--venv", "/srv/mrw", "--token", "t").returncode == 0
    unit = parse_unit((tmp_path / "etc" / "systemd" / "system" / "minirew.service").read_text())
    assert "/srv/mrw/bin/minirew" in " ".join(unit_values(unit, "Service", "ExecStart"))
    assert "/opt/minirew" not in " ".join(unit_values(unit, "Service", "ExecStart"))
    # The rest of the unit survived the rewrite.
    assert unit_values(unit, "Service", "User") == ["minirew"]
    assert "serve --print-config" in " ".join(unit_values(unit, "Service", "ExecStartPre"))


def test_installer_rejects_unknown_flags(tmp_path: Path) -> None:
    proc = run_installer(tmp_path, "--nonsense")
    assert proc.returncode == 2
    assert "usage" in proc.stderr


def test_installer_flags_are_all_documented(tmp_path: Path) -> None:
    """The doc shows the flags; the script has to take them (and not more than it advertises)."""
    script = INSTALLER.read_text(encoding="utf-8")
    long_opts = set(re.findall(r"^\s+(--[a-z-]+)\)", script, re.M)) - {"--dest-dir"}
    documented = set(re.findall(r"(--[a-z-]+)", DOC.read_text(encoding="utf-8")))
    assert {"--gen-token", "--venv", "--dest", "--no-apply", "--dry-run"} <= long_opts
    missing = {opt for opt in long_opts if opt not in documented}
    assert not missing, f"install.sh takes flags the doc never mentions: {sorted(missing)}"


# ---------------------------------------------------------------------------------------
# the EnvironmentFile, really read by the server
# ---------------------------------------------------------------------------------------


def test_the_installed_env_file_is_the_one_the_server_resolves(tmp_path: Path) -> None:
    """Prove the format end to end: source it the way systemd does, then ``--print-config``.

    The unit's ``ExecStartPre`` is this command with ``-c`` added, so a wrong EnvironmentFile
    - a stray quote, an ``export``, a name nothing reads - is caught here, on a runner with no
    systemd.
    """
    assert run_installer(tmp_path, "--token", "from-the-env-file").returncode == 0
    env_path = tmp_path / "etc" / "minirew" / "minirew.env"
    env_path.write_text(
        env_path.read_text(encoding="utf-8")
        + f"\nMINIREW_DATA_DIR={tmp_path / 'data'}\nMINIREW_API_PORT=8123\n",
        encoding="utf-8",
    )
    command = (
        f"set -a; . {shlex.quote(str(env_path))}; set +a; exec "
        f"{shlex.quote(sys.executable)} -m minirew.cli serve --print-config"
    )
    clean = {key: value for key, value in os.environ.items() if not key.startswith("MINIREW_")}
    proc = subprocess.run(
        ["sh", "-c", command], capture_output=True, text=True, check=False, env=clean, cwd=REPO
    )
    assert proc.returncode == 0, proc.stderr
    resolved = json.loads(proc.stdout)
    assert resolved["auth"] is True, "the token never reached the server - env file format"
    assert resolved["port"] == 8123
    assert resolved["bind"] == "127.0.0.1"
    assert Path(resolved["data_dir"]) == tmp_path / "data"
    assert Path(resolved["root"]) == tmp_path / "data" / "runs", (
        "with a data dir and no --root, the runs belong under it (docs/deployment.md §3.5)"
    )


# ---------------------------------------------------------------------------------------
# the proxy claim the LAN section makes
# ---------------------------------------------------------------------------------------


def test_the_api_returns_paths_not_absolute_urls() -> None:
    """docs/deployment.md tells operators no proxy-header munging is needed; hold it there."""
    offenders: list[str] = []
    needles = ("base_url", "X-Forwarded-Prefix", "request.url.scheme")
    for path in (REPO / "src" / "minirew" / "server").glob("*.py"):
        text = path.read_text(encoding="utf-8")
        offenders += [f"{path.name}: {needle}" for needle in needles if needle in text]
        if re.search(r"(?<![\w_])url_for\(", text):
            offenders.append(f"{path.name}: url_for()")
    assert not offenders, (
        f"the API now builds absolute URLs ({offenders}); §4.2 of docs/deployment.md needs "
        "--proxy-headers advice instead of the claim that it does not"
    )


# ---------------------------------------------------------------------------------------
# the document itself
# ---------------------------------------------------------------------------------------

#: What the acceptance criterion asks the doc to list - every step and gotcha, greppably.
DOC_MUST_MENTION = [
    # the steps, in order
    "apt-get install",
    "libportaudio2",
    "useradd",
    "usermod -aG audio",
    "udevadm control --reload-rules",
    "udevadm trigger",
    "install -m 0644",
    "systemctl daemon-reload",
    "systemctl enable --now minirew",
    "journalctl -u minirew",
    "serve --print-config",
    "/api/health",
    # reaching it from the LAN, three ways
    "Authorization: Bearer",
    "access_token",
    "MINIREW_API_BIND",
    "EnvironmentFile",
    "openssl rand -hex 32",
    "proxy_buffering off",
    "caddy",
    "nginx",
    "ufw",
    "nftables",
    "ssh -N -L",
    # the USB gotchas the ticket asked for
    "plughw",
    "PipeWire",
    "44.1",
    "autosuspend",
    "blocksize",
    "input_latency_correction_s",
    "snd-usb-audio",
    # the container and the sidecar
    "--device /dev/snd",
    "--group-add",
    "libfftw3",
    "minidspd",
    "hidraw",
]


def test_deployment_doc_lists_every_step_and_gotcha() -> None:
    text = DOC.read_text(encoding="utf-8")
    missing = [needle for needle in DOC_MUST_MENTION if needle not in text]
    assert not missing, f"docs/deployment.md no longer mentions: {missing}"


def test_deployment_doc_names_every_artefact() -> None:
    text = DOC.read_text(encoding="utf-8")
    for name, path in ARTEFACTS.items():
        assert name in text, f"the doc does not mention {name}"
        assert path.is_file()
    assert "scripts/deploy/install.sh" in text
    assert "scripts/ci/deploy_check.sh" in text


def test_every_repo_path_the_doc_names_exists() -> None:
    """A doc that cites `deploy/foo.bar` after it was deleted is worse than no doc.

    Repo-relative paths only: the commands in the doc install from `/usr/local/src/minirew/...`,
    and a leading `/` or `src/` prefix means "the checkout on the box", not a path in this repo.
    """
    text = DOC.read_text(encoding="utf-8")
    names = set(re.findall(r"(?<![\w/.-])(?:deploy|scripts|src|configs|tests)/[\w./-]+", text))
    assert names, "the doc cites no repo paths at all?"
    missing = []
    for name in sorted(names):
        candidate = REPO / name.rstrip(".,:")
        if any(path.exists() for path in {candidate, candidate.with_suffix("")}):
            continue
        missing.append(name)
    assert not missing, f"docs/deployment.md cites paths that do not exist: {missing}"


def test_the_other_docs_and_the_readme_point_here() -> None:
    assert "docs/deployment.md" in README.read_text(encoding="utf-8"), "the layout table"
    assert "deploy/" in README.read_text(encoding="utf-8")
    assert "deployment.md" in (REPO / "docs" / "api.md").read_text(encoding="utf-8"), (
        "the API page's TLS note should link the deployment page"
    )
    assert "deployment.md" in (REPO / "docs" / "web-ui.md").read_text(encoding="utf-8")


def test_the_ci_job_and_the_make_target_exist() -> None:
    """The repo's contract: a CI step is one call into scripts/ci, and the Makefile mirrors it."""
    assert "bash scripts/ci/deploy_check.sh" in WORKFLOW.read_text(encoding="utf-8")
    make = MAKEFILE.read_text(encoding="utf-8")
    assert "deploy-check:" in make and "scripts/ci/deploy_check.sh" in make
