"""``make bootstrap``: one command from a bare clone to a green test run (``mini-hv3.5``).

The command's promise is about a machine this test suite is not sitting on: a bare clone, on a
box that may have no uv, may have no ``libportaudio2``, may have no network, and must never be
touched with ``sudo``. So the tests build that box rather than assume the runner is one.
``Box`` is a temp HOME, a sandbox ``bin`` whose stubs log every call they get, and a copy of the
four files the script actually needs into a throwaway ``git init``-ed clone. The ``PATH`` handed
to the script is *only* that ``bin`` - which is what makes "no uv on this box" and "no network
on this box" facts the script cannot cheat, instead of properties of whatever the CI image
happened to carry. The ``curl`` stub is a tripwire: it records the call and refuses unless a
test says the wire is live.

Two kinds of assertion, deliberately:

* **behaviour** - the plan a dry run prints and does not execute; what ``--offline`` refuses and
  what it reuses; the exact ``apt``/``dnf`` line for a missing ``libportaudio2``, which must not
  stop the fake-backend test run; uv installed at a pinned version behind a pinned sha256, and
  the pip fallback when it cannot be; the hook installed once and then reported as current;
  ``doctor`` skipped out loud when the tree predates it; and a second run that changes no byte.
* **the contract around it** - the ``make bootstrap`` target both Makefile helps list, the two
  pages a stranger reads leading with the one command, ``docs/ci.md`` naming which parts of CI
  it covers, and the uv install pin still satisfying ``[tool.uv] required-version``.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
BOOTSTRAP = REPO / "scripts" / "setup" / "bootstrap.sh"
UV_ENV = REPO / "scripts" / "ci" / "uv_env.sh"
MAKEFILE = REPO / "Makefile"
README = REPO / "README.md"
CI_DOC = REPO / "docs/ci.md"
QUICKSTART = REPO / "docs/quickstart.md"
PYPROJECT = REPO / "pyproject.toml"

BASH = shutil.which("bash")
REAL_PYTHON = sys.executable

#: The files bootstrap needs from the real tree. It sources `uv_env.sh` by path and installs the
#: hook through `install-hooks.sh`, so a fake clone has to carry the same layout to be a clone.
COPIED = (
    "scripts/setup/bootstrap.sh",
    "scripts/ci/uv_env.sh",
    "scripts/dev/install-hooks.sh",
    "scripts/dev/post-commit",
)

#: What the script shells out to, taken from the real PATH. Anything it does not find here is
#: genuinely absent in the sandbox: no ambient tool can leak in and answer for the box.
TOOLS = (
    "sh",
    "bash",
    "dirname",
    "sed",
    "tr",
    "head",
    "tail",
    "grep",
    "sort",
    "cut",
    "awk",
    "git",
    "mktemp",
    "rm",
    "cp",
    "mv",
    "mkdir",
    "chmod",
    "cat",
    "touch",
    "diff",
    "uname",
    "id",
    "sha256sum",
    "env",
    "printf",
)
#: Genuinely optional, exactly as the script treats them.
OPTIONAL_TOOLS = ("node",)

#: What `ldconfig -p` prints on a box that has Debian's libportaudio2 - and nothing without.
PORTAUDIO_LINE = "libportaudio.so.2 (libc6,x86-64) => /lib/x86_64-linux-gnu/libportaudio.so.2"

# -------------------------------------------------------------------------------------- stubs
# Every stub logs to $LOG_DIR, so a test can ask "was that command called at all, and with what".

#: Stands in for `uv sync --frozen`: it builds a real venv, because what the step under test
#: cares about is "does this tree have an environment that can import minirew".
STUB_UV = """#!@BASH@
echo "uv $*" >>"$LOG_DIR/uv.log"
case "$1" in
  --version) echo "uv 0.11.13 (stub)" ;;
  sync) "$MAKE_VENV" "$PWD/.venv" ;;
esac
exit 0
"""

#: What the pinned installer would be: it puts a uv where bootstrap said it would put it.
STUB_UV_INSTALLER = """#!/bin/sh
echo "installer $*" >>"$LOG_DIR/installer.log"
mkdir -p "$UV_INSTALL_DIR"
cp "$STUB_UV_SRC" "$UV_INSTALL_DIR/uv"
chmod 755 "$UV_INSTALL_DIR/uv"
touch "$UV_INSTALL_DIR/installed.marker"
"""

#: The network tripwire. Records always; serves a body only when a test wired one up.
#: `--version` is answered without being logged, because asking a tool its own version is not
#: the network, and `used_network()` is the assertion a whole group of tests rests on.
STUB_CURL = """#!@BASH@
case "$*" in
  *--version*) echo "curl 8.5.0 (stub) libcurl/8.5.0"; exit 0 ;;
esac
echo "curl $*" >>"$LOG_DIR/curl.log"
if test "${STUB_CURL_FAIL:-0}" = 1; then
  echo "curl: (6) Could not resolve host (stub)" >&2
  exit 6
fi
dest=""
while test "$#" -gt 0; do
  if test "$1" = "-o"; then dest="$2"; fi
  shift
done
if test -n "${STUB_CURL_BODY:-}"; then
  cp "$STUB_CURL_BODY" "$dest"
  exit 0
fi
echo "curl: (22) stub has nothing to serve for: $*" >&2
exit 22
"""

STUB_MAKE = """#!@BASH@
case "$*" in
  *--version*) echo "GNU Make 4.3 (stub)"; exit 0 ;;
esac
echo "make $*" >>"$LOG_DIR/make.log"
if test "${STUB_MAKE_FAIL:-0}" = 1; then
  echo "make: *** [quick] Error 1 (stub)" >&2
  exit 1
fi
exit 0
"""

STUB_LDCONFIG = """#!@BASH@
if test -n "${STUB_PORTAUDIO:-}"; then
  echo "$STUB_PORTAUDIO"
fi
exit 0
"""

STUB_MINIREW = """#!@BASH@
echo "minirew $*" >>"$LOG_DIR/minirew.log"
case "$*" in
  *"doctor --help"*)
    # The probe bootstrap uses to decide whether this minirew ships `doctor` at all.
    if test "${STUB_DOCTOR_MISSING:-0}" = 1; then
      echo "usage: minirew [-h] {measure,config}" >&2
      exit 2
    fi
    exit 0
    ;;
  *doctor*)
    echo "doctor (fake): 3 ok, 0 warn, 0 failed, 0 skipped"
    ;;
esac
exit "${STUB_DOCTOR_RC:-0}"
"""

#: Only `-m pip` is intercepted - that is the pip fallback's whole surface. Everything else,
#: including the interpreter version probes the script runs, goes to the real interpreter.
STUB_PYTHON = """#!@BASH@
if test "$1" = "-m" && test "$2" = "pip"; then
  echo "pip $*" >>"$LOG_DIR/pip.log"
  exit 0
fi
exec @REAL_PYTHON@ "$@"
"""

#: Builds a real venv that can `import minirew`, on the version running the suite.
MAKE_VENV = """#!@REAL_PYTHON@
import pathlib
import subprocess
import sys

venv = pathlib.Path(sys.argv[1])
if not (venv / "bin" / "python").is_file():
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True)
probe = (
    "import pathlib, sysconfig; "
    "p = pathlib.Path(sysconfig.get_paths()['purelib']); "
    "p.mkdir(parents=True, exist_ok=True); "
    "(p / 'minirew').mkdir(exist_ok=True); "
    "(p / 'minirew' / '__init__.py').write_text('__version__ = \\"0.1.0\\"')"
)
subprocess.run([str(venv / "bin" / "python"), "-c", probe], check=True)
"""


def uv_pin() -> str:
    """The uv version bootstrap installs, read out of the script that pins it."""
    match = re.search(
        r'^UV_VERSION="\$\{UV_VERSION:-(\d+(?:\.\d+)*)\}"', BOOTSTRAP.read_text(), re.M
    )
    assert match is not None, "bootstrap.sh no longer pins UV_VERSION in the shape tests read"
    return match.group(1)


class Box:
    """A temp HOME, a closed sandbox PATH of stubs, and a bare clone of just enough of the repo."""

    def __init__(self, tmp_path: Path, *, with_uv: bool = False, portaudio: bool = True) -> None:
        self.root = tmp_path
        self.home = tmp_path / "home"
        self.logs = tmp_path / "logs"
        self.bin = tmp_path / "bin"
        self.clone = tmp_path / "clone"
        for directory in (self.home, self.logs, self.bin):
            directory.mkdir(parents=True)

        self.stub: dict[str, str] = {"STUB_PORTAUDIO": PORTAUDIO_LINE if portaudio else ""}
        self._build_clone()
        self._stub("make_venv.py", MAKE_VENV)
        self._stub("uv-src", STUB_UV, mode=0o755)
        self._stub("uv-installer.sh", STUB_UV_INSTALLER, mode=0o755)
        self._stub("curl", STUB_CURL)
        self._stub("ldconfig", STUB_LDCONFIG)
        self._stub("make", STUB_MAKE)
        self._stub("python3", STUB_PYTHON)
        self._link_tools()
        if with_uv:
            self.put_uv_on_path()

    # -- construction ------------------------------------------------------------------
    def _stub(self, name: str, body: str, mode: int = 0o755) -> Path:
        path = self.bin / name
        text = body.replace("@BASH@", str(BASH)).replace("@REAL_PYTHON@", str(REAL_PYTHON))
        path.write_text(text, encoding="utf-8")
        path.chmod(mode)
        return path

    def _build_clone(self) -> None:
        for rel in COPIED:
            dst = self.clone / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(REPO / rel, dst)
        #: The clone's own copy is what gets run - `bootstrap.sh` derives its repo root from its
        #: own path, so running the file under the real tree would bootstrap the real tree.
        self.script = self.clone / "scripts/setup/bootstrap.sh"
        # `make` is a stub, so this Makefile only has to exist for the tree to look like a clone.
        (self.clone / "Makefile").write_text(
            "help:\n\t@echo fake help\nquick:\n\t@echo fake quick\n", encoding="utf-8"
        )
        subprocess.run(
            ["git", "init", "-q", str(self.clone)],
            check=True,
            capture_output=True,
            text=True,
        )

    def put_uv_on_path(self) -> None:
        """This box already has uv - the ordinary developer machine, or an earlier run."""
        shutil.copy(self.bin / "uv-src", self.bin / "uv")

    def _link_tools(self) -> None:
        """Symlink the plain tools the script needs into the sandbox, so PATH can be *only* this.

        Anything not linked here is absent for the script, which is the point: "no uv", "no curl"
        and "no node" are then properties of the box under test and not of the CI image.
        """
        for tool in (*TOOLS, *OPTIONAL_TOOLS):
            target = self.bin / tool
            if target.exists():
                continue
            located = shutil.which(tool)
            if located is None:
                continue
            target.symlink_to(located)

    def drop_curl(self) -> None:
        (self.bin / "curl").unlink()

    def add_minirew(self) -> None:
        """A `minirew` console script that answers `doctor` (a tree where mini-hv3.2 shipped)."""
        self._stub("minirew", STUB_MINIREW)

    # -- running ------------------------------------------------------------------------
    def env(self, **extra: str | None) -> dict[str, str]:
        """A closed environment: the sandbox PATH, a temp HOME, and nothing leaked in."""
        base = {
            key: value
            for key, value in os.environ.items()
            if key
            not in {
                "VIRTUAL_ENV",
                "PYTHON",
                "MINIREW",
                "UV_VERSION",
                "UV_INSTALL_DIR",
                "UV_INSTALLER_SHA256",
                "UV_INSTALLER_URL",
                "OS_RELEASE",
                "JSDOM_PATH",
                "JSDOM_PREFIX",
                "MAKEFLAGS",
                "MAKELEVEL",
            }
        }
        base["PATH"] = str(self.bin)
        base["HOME"] = str(self.home)
        base["LOG_DIR"] = str(self.logs)
        base["MAKE_VENV"] = str(self.bin / "make_venv.py")
        base["STUB_UV_SRC"] = str(self.bin / "uv-src")
        base.update(self.stub)
        for key, value in extra.items():
            if value is None:
                base.pop(key, None)
            else:
                base[key] = value
        return base

    def run(self, *args: str, **extra: str | None) -> subprocess.CompletedProcess[str]:
        return self._run(list(args), **extra)

    def _run(self, args: list[str], **extra: str | None) -> subprocess.CompletedProcess[str]:
        assert BASH is not None
        return subprocess.run(
            [BASH, str(self.script), *args],
            cwd=self.clone,
            env=self.env(**extra),
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            check=False,
            timeout=300,
        )

    def with_env(self, **extra: str | None) -> dict[str, str]:
        return self.env(**extra)

    # -- observations --------------------------------------------------------------------
    def install_the_pinned_uv(self) -> None:
        """Wire the tripwire to serve the installer, and the pin to that installer's digest."""
        self.stub["STUB_CURL_BODY"] = str(self.bin / "uv-installer.sh")
        self.stub["UV_INSTALLER_SHA256"] = hashlib.sha256(
            (self.bin / "uv-installer.sh").read_bytes()
        ).hexdigest()

    def no_network(self) -> None:
        self.stub["STUB_CURL_FAIL"] = "1"
        self.clear_logs()

    def clear_logs(self) -> None:
        """Forget what an earlier run did, so `used_network()` means *this* run."""
        for path in self.logs.glob("*.log"):
            path.unlink()

    def log(self, name: str) -> str:
        path = self.logs / name
        return path.read_text(encoding="utf-8") if path.is_file() else ""

    def used_network(self) -> bool:
        return (self.logs / "curl.log").is_file()

    def path(self, rel: str) -> Path:
        return self.clone / rel

    def state(self) -> dict[str, tuple[int, int]]:
        """Every path under the clone and HOME with size and mtime: what a no-op may not change."""
        out: dict[str, tuple[int, int]] = {}
        for root in (self.clone, self.home):
            for path in sorted(root.rglob("*")):
                stat = path.stat()
                out[f"{root.name}/{path.relative_to(root)}"] = (stat.st_size, stat.st_mtime_ns)
        return out


@pytest.fixture
def box(tmp_path: Path) -> Box:
    """A bare clone: no uv, no `.venv`, no hook, PortAudio present, network a tripwire."""
    return Box(tmp_path)


@pytest.fixture
def warm_box(tmp_path: Path) -> Box:
    """The same box with uv already on PATH."""
    return Box(tmp_path, with_uv=True)


# ================================================================================ the dry run
def test_dry_run_prints_the_plan_and_changes_nothing(box: Box) -> None:
    before = box.state()
    run = box.run("--dry-run")

    assert run.returncode == 0, run.stdout + run.stderr
    assert "DRY RUN" in run.stdout
    for step in (
        "1  prerequisites",
        "2  uv",
        "3  environment",
        "4  git hook",
        "5  doctor",
        "6  tests",
    ):
        assert step in run.stdout, step
    # The report before the doing: the platform, what it will touch, and what it never will.
    assert "bootstrap: platform" in run.stdout
    assert "sudo: never" in run.stdout
    assert "make quick" in run.stdout

    assert not box.used_network(), "a dry run touched the network"
    assert box.state() == before, "a dry run wrote something"
    assert not box.path(".venv").exists()
    assert not box.path(".git/hooks/post-commit").exists()


def test_dry_run_plans_the_pinned_uv_download_when_uv_is_missing(box: Box) -> None:
    run = box.run("--dry-run")
    # The installer URL is text the bootstrap *prints* in its plan; the dry run fetches nothing.
    installer = f"https://astral.sh/uv/{uv_pin()}/install.sh"  # hermetic: documentation-only
    expected = f"install {uv_pin()} from {installer}, sha256-pinned"
    assert expected in run.stdout, run.stdout
    # ... and it already knows the install itself has to fall back, because uv is what is missing.
    assert "pip install -e '.[dev]' (fallback for no uv" in run.stdout
    assert "network steps: 2" in run.stdout


def test_dry_run_with_uv_installed_plans_only_the_package_install(warm_box: Box) -> None:
    run = warm_box.run("--dry-run")
    assert "already here: 0.11.13 (stub)" in run.stdout
    assert "uv sync --frozen from uv.lock" in run.stdout
    assert "network steps: 1" in run.stdout


def test_dry_run_says_an_existing_venv_is_reused(tmp_path: Path) -> None:
    box = Box(tmp_path, with_uv=True)
    subprocess.run([str(box.bin / "make_venv.py"), str(box.clone / ".venv")], check=True)
    run = box.run("--dry-run")
    assert ".venv exists: reused" in run.stdout
    assert not box.used_network()


def test_an_unknown_flag_is_a_usage_error(box: Box) -> None:
    run = box.run("--whenever")
    assert run.returncode == 2
    assert "usage:" in run.stderr


# ===================================================================================== offline
def test_offline_refuses_everything_that_needs_the_network(box: Box) -> None:
    run = box.run("--offline")

    assert run.returncode != 0, run.stdout
    assert "NOT READY" in run.stdout
    assert "offline mode (--offline)" in run.stdout
    assert "[block ]" in run.stdout
    # It says what it refused *and* what would have fixed it, instead of just failing.
    assert "pip install --no-index" in run.stdout
    assert not box.used_network(), "offline mode touched the network"
    assert not box.path(".venv").exists()
    # ... and it does not run the suite it could not install.
    assert "quick" not in box.log("make.log")


def test_offline_still_uses_the_uv_and_venv_that_are_already_there(tmp_path: Path) -> None:
    box = Box(tmp_path, with_uv=True)
    assert box.run("--yes").returncode == 0, box.clone
    box.no_network()

    run = box.run("--offline")
    assert run.returncode == 0, run.stdout + run.stderr
    assert "NOT READY" not in run.stdout
    assert "reusing .venv" in run.stdout
    assert "quick" in box.log("make.log")
    assert not box.used_network()


def test_offline_finds_a_uv_that_is_installed_but_not_on_path(tmp_path: Path) -> None:
    """The second run on a box bootstrap itself set up: no PATH entry, no network wanted."""
    box = Box(tmp_path)
    box.install_the_pinned_uv()
    assert box.run("--yes").returncode == 0
    assert (box.home / ".local/bin/uv").is_file()
    box.no_network()

    run = box.run("--offline")
    assert run.returncode == 0, run.stdout + run.stderr
    assert "from an earlier run" in run.stdout
    assert not box.used_network()


# =============================================================================== libportaudio2
def test_missing_libportaudio_names_the_command_and_does_not_stop_the_run(tmp_path: Path) -> None:
    """The acceptance line: report it, print the paste-able fix, and run the tests anyway."""
    box = Box(tmp_path, with_uv=True, portaudio=False)
    run = box.run("--yes")

    assert run.returncode == 0, run.stdout + run.stderr
    assert "libportaudio.so.2 is NOT in the loader cache" in run.stdout
    assert "sudo apt-get install -y libportaudio2 alsa-utils" in run.stdout
    assert "needs your password" in run.stdout
    assert "needs hardware" in run.stdout
    assert "not fatal" in run.stdout
    assert "quick" in box.log("make.log"), "the suite did not run without PortAudio"
    assert "NOT READY" not in run.stdout


def test_the_package_manager_decides_the_advice(box: Box, tmp_path: Path) -> None:
    """A Fedora box is told `dnf`: `apt-get install libportaudio2` is a dead end there."""
    fedora = tmp_path / "os-release-fedora"
    fedora.write_text('ID=fedora\nID_LIKE="rhel"\nPRETTY_NAME="Fedora 41"\n', encoding="utf-8")
    box.stub["STUB_PORTAUDIO"] = ""
    run = box.run("--dry-run", OS_RELEASE=str(fedora))
    assert "sudo dnf install -y portaudio alsa-utils" in run.stdout, run.stdout
    assert "Fedora 41" in run.stdout


def test_portaudio_present_is_a_fact_and_not_a_warning(tmp_path: Path) -> None:
    box = Box(tmp_path, with_uv=True)
    run = box.run("--yes")
    assert "libportaudio.so.2 is in the loader cache" in run.stdout
    assert "needs your password" not in run.stdout


def test_node_and_jsdom_are_reported_as_optional(box: Box) -> None:
    run = box.run("--dry-run")
    assert "web-check" in run.stdout, run.stdout


# ============================================================================== uv, pinned
def test_uv_is_installed_at_the_pin_and_only_after_its_checksum_matches(box: Box) -> None:
    box.install_the_pinned_uv()
    run = box.run("--yes")

    assert run.returncode == 0, run.stdout + run.stderr
    assert "matches the pin" in run.stdout
    assert f"installed uv into {box.home / '.local/bin'}" in run.stdout
    assert (box.home / ".local/bin/installed.marker").is_file(), "the installer never ran"
    assert "uv sync --frozen" in box.log("uv.log"), "the installed uv did not do the install"
    assert "quick" in box.log("make.log")


def test_a_checksum_mismatch_refuses_to_run_the_installer(box: Box) -> None:
    box.install_the_pinned_uv()
    box.stub["UV_INSTALLER_SHA256"] = "0" * 64
    run = box.run("--yes")

    assert run.returncode != 0, run.stdout
    assert "MISMATCH" in run.stdout
    assert "expected 0000000" in run.stdout
    assert not (box.home / ".local/bin/installed.marker").is_file(), "it ran the installer anyway"


def test_an_installer_that_cannot_write_its_directory_repeats_why(box: Box) -> None:
    """A root-owned ~/.local/bin in a container: the installer's own error, not a silent skip."""
    useless = box.bin / "useless-installer.sh"
    useless.write_text(
        "#!/bin/sh\n"
        "echo 'failed to create directory /home/you/.local/bin: Permission denied' >&2\n"
        "exit 1\n",
        encoding="utf-8",
    )
    useless.chmod(0o755)
    box.stub["STUB_CURL_BODY"] = str(useless)
    box.stub["UV_INSTALLER_SHA256"] = hashlib.sha256(useless.read_bytes()).hexdigest()

    run = box.run("--yes")
    assert "left no" in run.stdout, run.stdout
    assert "Permission denied" in run.stdout, run.stdout
    assert "-m pip install" in box.log("pip.log"), "the install did not fall back to pip"


def test_an_unreachable_network_falls_back_to_pip_and_says_so_on_stderr(box: Box) -> None:
    """The airgapped split is `uv_env.sh`'s split, in its own words, on stderr."""
    box.no_network()
    run = box.run("--yes")

    assert "could not be downloaded" in run.stdout
    assert "falling back to pip" in run.stderr, run.stderr
    pip_log = box.log("pip.log")
    assert "-m pip install" in pip_log and ".[dev]" in pip_log, pip_log
    assert "quick" in box.log("make.log"), "the fallback still ends in the test run"


def test_no_curl_and_no_wget_says_so_rather_than_guessing(box: Box) -> None:
    box.drop_curl()
    run = box.run("--yes")
    assert "neither curl nor wget" in run.stdout, run.stdout


# ================================================================================ idempotence
def test_a_second_run_changes_nothing_on_disk(tmp_path: Path) -> None:
    box = Box(tmp_path, with_uv=True)
    first = box.run("--yes")
    assert first.returncode == 0, first.stdout + first.stderr
    after_first = box.state()

    second = box.run("--yes")
    assert second.returncode == 0, second.stdout + second.stderr
    assert "nothing changed on disk" in second.stdout
    assert box.state() == after_first, "the second run wrote something"

    # uv was asked to install once, not twice; the hook was re-checked, not rewritten.
    assert box.log("uv.log").count("sync --frozen") == 1, box.log("uv.log")
    assert "installed and current" in second.stdout
    # The test run is still the point of the command, so it runs both times.
    assert box.log("make.log").count("make quick") == 2


def test_a_partial_failure_resumes_where_it_stopped(tmp_path: Path) -> None:
    box = Box(tmp_path, with_uv=True)
    box.stub["STUB_MAKE_FAIL"] = "1"
    first = box.run("--yes")
    assert first.returncode != 0
    assert "make quick is RED" in first.stdout
    assert "NOT READY" in first.stdout

    box.stub["STUB_MAKE_FAIL"] = "0"
    second = box.run("--yes")
    assert second.returncode == 0, second.stdout + second.stderr
    # What succeeded the first time is reused rather than redone: the venv is there, and uv is
    # not asked again.
    assert "already there" in second.stdout
    assert box.log("uv.log").count("sync --frozen") == 1
    assert "NOT READY" not in second.stdout


def test_the_environment_is_not_reinstalled_when_the_venv_exists(warm_box: Box) -> None:
    warm_box.run("--yes")
    warm_box.run("--yes")
    assert warm_box.log("uv.log").count("sync --frozen") == 1


def test_force_install_re_syncs_on_an_existing_venv(warm_box: Box) -> None:
    warm_box.run("--yes")
    warm_box.run("--yes", "--force-install")
    assert warm_box.log("uv.log").count("sync --frozen") == 2


def test_skip_tests_leaves_the_suite_to_the_operator(warm_box: Box) -> None:
    run = warm_box.run("--yes", "--skip-tests")
    assert run.returncode == 0, run.stdout + run.stderr
    assert "--skip-tests: the suite was not run" in run.stdout
    assert "quick" not in warm_box.log("make.log"), warm_box.log("make.log")
    assert "make quick" in run.stdout  # ... and it says what to run next


# ==================================================================================== the hook
def test_the_act_mcp_hook_is_installed_then_reported_current(tmp_path: Path) -> None:
    box = Box(tmp_path, with_uv=True)
    assert box.run("--yes").returncode == 0
    hook = box.path(".git/hooks/post-commit")
    assert hook.is_file() and hook.stat().st_mode & 0o111
    assert "act-mcp post-commit" in hook.read_text(encoding="utf-8")

    second = box.run("--yes")
    assert "installed and current" in second.stdout


def test_skip_hooks_leaves_git_alone(warm_box: Box) -> None:
    run = warm_box.run("--yes", "--skip-hooks")
    assert run.returncode == 0, run.stdout + run.stderr
    assert not warm_box.path(".git/hooks/post-commit").exists()
    assert ".git/hooks untouched" in run.stdout


def test_a_box_with_no_git_warns_and_skips_the_hook(tmp_path: Path) -> None:
    """No git: the tests still run, the hook is skipped by name, and the fix line is printed."""
    box = Box(tmp_path, with_uv=True)
    (box.bin / "git").unlink()
    run = box.run("--yes")
    assert "git is missing" in run.stdout, run.stdout
    assert "sudo apt-get install -y git" in run.stdout
    assert "the hook cannot be installed" in run.stdout
    assert "quick" in box.log("make.log"), "the suite stopped over a missing git"


def test_a_tree_with_no_hook_source_skips_instead_of_failing(box: Box) -> None:
    box.path("scripts/dev/install-hooks.sh").unlink()
    box.put_uv_on_path()
    run = box.run("--yes")
    assert "nothing to install" in run.stdout
    assert run.returncode == 0, run.stdout + run.stderr


# ==================================================================================== doctor
def test_doctor_is_skipped_gracefully_before_it_ships(box: Box) -> None:
    """No `.venv/bin/minirew`, no `minirew` on PATH: a named skip, not a failure."""
    box.put_uv_on_path()
    run = box.run("--yes")
    assert run.returncode == 0, run.stdout + run.stderr
    assert "minirew doctor is not here yet" in run.stdout
    # The verdict still says what was not answered, and who has to answer it.
    assert "needs hardware" in run.stdout


def test_doctor_without_the_subcommand_is_a_skip(tmp_path: Path) -> None:
    box = Box(tmp_path, with_uv=True)
    box.add_minirew()
    box.stub["STUB_DOCTOR_MISSING"] = "1"
    run = box.run("--yes")
    assert "has no `doctor` subcommand yet" in run.stdout
    assert run.returncode == 0, run.stdout + run.stderr


def test_a_red_doctor_is_a_warning_not_a_failure(tmp_path: Path) -> None:
    box = Box(tmp_path, with_uv=True)
    box.add_minirew()
    box.stub["STUB_DOCTOR_RC"] = "1"
    run = box.run("--yes")
    assert run.returncode == 0, run.stdout + run.stderr
    assert "not ready to measure" in run.stdout
    assert "0 blocked, 0 failed" in run.stdout, run.stdout
    assert "needs you:" in run.stdout


# ============================================================================ the contract
def test_the_script_parses_and_builds_the_environment_the_ci_way() -> None:
    assert BOOTSTRAP.is_file() and BOOTSTRAP.stat().st_mode & 0o111
    assert BOOTSTRAP.read_text(encoding="utf-8").startswith("#!/usr/bin/env bash")
    parsed = subprocess.run(
        [str(BASH), "-n", str(BOOTSTRAP)], capture_output=True, text=True, check=False
    )
    assert parsed.returncode == 0, parsed.stderr
    text = BOOTSTRAP.read_text(encoding="utf-8")
    # The install decision is `uv_env.sh`'s, not this script's: same split as every CI job.
    assert "scripts/ci/uv_env.sh" in text and "ensure_venv" in text
    assert "-m pip" not in text, "bootstrap must not run pip itself - that is uv_env.sh's call"
    assert not re.search(r"^\s*sudo\b", text, re.M), (
        "bootstrap prints sudo lines; it must not run one"
    )
    assert UV_ENV.is_file()


def test_makefile_has_the_target_and_both_helps_list_it() -> None:
    text = MAKEFILE.read_text(encoding="utf-8")
    assert "bash scripts/setup/bootstrap.sh" in text
    assert re.search(r"^bootstrap: ## .+$", text, re.M), "make help would not list it"
    assert "bootstrap" in re.search(r"^\.PHONY:.*$", text, re.M).group(0)
    assert re.search(r"^\tbash scripts/setup/bootstrap\.sh \$\(BOOTSTRAP_ARGS\)$", text, re.M), (
        "the recipe line must be tab-indented and pass BOOTSTRAP_ARGS through"
    )
    help_ci = text[text.index("help-ci:") :]
    assert "make bootstrap" in help_ci, "help-ci does not map the target"


def test_readme_and_quickstart_lead_with_the_single_command() -> None:
    def section(text: str, heading: str) -> str:
        rest = text[text.index(heading) + len(heading) :]
        match = re.search(r"^#{1,2} ", rest, re.MULTILINE)
        return rest[: match.start()] if match else rest

    for path, heading in ((README, "## Install"), (QUICKSTART, "## 1. Install")):
        body = section(path.read_text(encoding="utf-8"), heading)
        assert "make bootstrap" in body, f"{path.name} {heading} does not lead with the command"
        assert body.index("make bootstrap") < body.index("uv sync"), (
            f"{path.name} {heading}: the one command should come before the manual steps"
        )
        # Still the whole list for the reader who will not run a script.
        for needle in ("uv sync", "libportaudio2"):
            assert needle in body, f"{path.name} {heading} lost {needle!r}"


def test_the_ci_page_says_which_parts_bootstrap_covers() -> None:
    doc = CI_DOC.read_text(encoding="utf-8")
    assert "scripts/setup/bootstrap.sh" in doc
    assert "make bootstrap" in doc
    for covered in ("uv sync --frozen", "install-hooks.sh", "minirew doctor", "make quick"):
        assert covered in doc, f"docs/ci.md does not say bootstrap covers {covered!r}"
    for not_covered in ("coverage floor", "benchmark"):
        assert not_covered in doc, f"docs/ci.md does not say bootstrap leaves {not_covered!r}"


def test_every_flag_is_documented_in_the_scripts_own_header() -> None:
    """`--help` is a `sed` of the header, so a flag nobody wrote down is a flag nobody finds."""
    text = BOOTSTRAP.read_text(encoding="utf-8")
    header = text[: text.index("set -uo")]
    flags = set(re.findall(r"^[ \t]+(--[a-z-]+)(?: \| -[a-z])?\)", text, re.M))
    undocumented = {flag for flag in flags if flag not in header}
    assert not undocumented, f"flags missing from the header: {sorted(undocumented)}"
    assert "--help" in header


def test_the_uv_pin_still_satisfies_the_required_version_floor() -> None:
    """The installer pin and the manifest floor have to agree, or a fresh box fails its own gate."""
    text = BOOTSTRAP.read_text(encoding="utf-8")
    digest = re.search(
        r'^UV_INSTALLER_SHA256="\$\{UV_INSTALLER_SHA256:-([0-9a-f]{64})\}"', text, re.M
    )
    assert digest, "bootstrap.sh must pin the installer's sha256, not only its version"
    floor = re.search(r'required-version = ">=([0-9.]+)"', PYPROJECT.read_text(encoding="utf-8"))
    assert floor is not None, "pyproject.toml no longer declares a uv floor to compare with"

    def as_tuple(raw: str) -> tuple[int, ...]:
        return tuple(int(part) for part in raw.split("."))

    assert as_tuple(uv_pin()) >= as_tuple(floor.group(1)), (
        f"bootstrap installs uv {uv_pin()}, below pyproject.toml's floor of {floor.group(1)}: "
        f"the install it performs would refuse this lock file"
    )
