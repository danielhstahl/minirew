"""The dev container is CI's toolchain, and it is checked against CI rather than trusted.

``deploy/container/Containerfile.dev`` (``mini-hv3.8``) is the *development* image - the runtime
image's system libraries plus everything a job installs: the interpreter of ``.python-version``,
uv at its pinned version, node for the jsdom render check, ``act`` and the ``docker`` client,
git/curl/make.  ``.devcontainer/devcontainer.json`` builds that same image and runs
``make bootstrap`` in it.

A second machine description is a second thing to let go stale, so the pin here is not "the
Containerfile mentions python" but "the Containerfile asks for the version **CI** asks for",
read out of the files CI itself reads:

* ``.python-version`` and the ``ci.yml`` test matrix - the interpreter has to be that one and a
  row of that matrix, so a bump in one place cannot leave the container on an interpreter no job
  runs;
* ``[tool.uv] required-version`` in ``pyproject.toml`` and ``UV_VERSION`` in
  ``scripts/setup/bootstrap.sh`` - the container's uv has to clear the floor and match the pin
  the one-command bootstrap uses;
* ``actions/setup-node``'s version in ``ci.yml`` and ``engines.node`` in ``package.json`` -
  major as installed by the job, at or above the floor the render check declares;
* ``devcontainer.json``'s ``build.args``, which repeat every version the Containerfile declares -
  twice written, once sourced: a mismatch between the two copies is red here.

The comparisons are plain functions (:func:`python_problems`, :func:`uv_problems`,
:func:`node_problems`) and the parametrised tests below feed them versions they must refuse, so
the acceptance criterion "the test fails when the container pins a python outside the ci.yml
matrix or a uv outside the required-version floor" is itself under test, not an aspiration.

The rest is the container's own contract: an engine-reachable ``make`` target that says
``skipped, not passed`` instead of pretending (``scripts/ci/dev_container_check.sh``), the two
opt-in mounts and their caveats written where someone would add them, the CI environment
defaults, and the three documents that promise all of it.

Nothing here needs docker, podman or a sound card - the one subprocess it runs is the check
script, told to pretend it has no engine.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
CONTAINERFILE = REPO / "deploy" / "container" / "Containerfile.dev"
DEVCONTAINER = REPO / ".devcontainer" / "devcontainer.json"
CHECK = REPO / "scripts" / "ci" / "dev_container_check.sh"
DOCKERIGNORE = REPO / ".dockerignore"
CI_WORKFLOW = REPO / ".github" / "workflows" / "ci.yml"
PYPROJECT = REPO / "pyproject.toml"
DOT_PYTHON = REPO / ".python-version"
BOOTSTRAP = REPO / "scripts" / "setup" / "bootstrap.sh"
PACKAGE_JSON = REPO / "package.json"
MAKEFILE = REPO / "Makefile"
README = REPO / "README.md"
CI_DOC = REPO / "docs" / "ci.md"
DEPLOY_DOC = REPO / "docs" / "deployment.md"
RUN_ALL = REPO / "scripts" / "ci" / "run_all.sh"


# ---------------------------------------------------------------------------------------
# the two files under test, parsed
# ---------------------------------------------------------------------------------------


def containerfile_text() -> str:
    return CONTAINERFILE.read_text(encoding="utf-8")


def build_args() -> dict[str, str]:
    """``ARG NAME=default`` lines in the Containerfile, as ``{NAME: default}``.

    These are the pins. An ``ARG`` with no default is not a pin and does not belong in this
    file; the refusal is :func:`test_every_pin_names_an_exact_version`.
    """
    found = dict(re.findall(r"^ARG\s+([A-Z_][A-Z0-9_]*)=(\S+)\s*$", containerfile_text(), re.M))
    assert found, "no pinned ARGs in the Containerfile?"
    return found


def base_images() -> list[str]:
    """Every ``FROM`` target, including the ``${VAR}`` forms the pins feed."""
    return re.findall(r"^FROM\s+(\S+)", containerfile_text(), re.M)


def strip_jsonc(text: str) -> str:
    """Remove ``//`` and ``/* */`` comments from a JSONC document, outside string literals.

    The Dev Containers spec allows comments and ``devcontainer.json`` needs them: the two opt-in
    mounts have to sit where somebody would uncomment them, caveats attached. Everything that
    reads this file has to strip them first, which is this function - no dependency on a
    jsonc parser the test suite does not have.
    """
    out: list[str] = []
    i, n = 0, len(text)
    in_string = False
    while i < n:
        ch = text[i]
        if in_string:
            out.append(ch)
            if ch == "\\" and i + 1 < n:  # an escaped quote is not the end of the string
                out.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
        elif ch == "/" and text[i : i + 2] == "//":
            while i < n and text[i] != "\n":
                i += 1
        elif ch == "/" and text[i : i + 2] == "/*":
            end = text.find("*/", i + 2)
            i = n if end < 0 else end + 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def devcontainer() -> dict[str, object]:
    return json.loads(strip_jsonc(DEVCONTAINER.read_text(encoding="utf-8")))


def devcontainer_comments() -> list[str]:
    """The ``//`` comment lines, stripped - where the commented-out mounts live."""
    return [
        line.strip()[2:].strip()
        for line in DEVCONTAINER.read_text(encoding="utf-8").splitlines()
        if line.strip().startswith("//")
    ]


# ---------------------------------------------------------------------------------------
# what CI says, read out of CI's own files
# ---------------------------------------------------------------------------------------


def ci_workflow() -> dict:
    return yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))


def ci_python_matrix() -> list[str]:
    """The ``python-version`` rows of the test job's matrix."""
    matrix = ci_workflow()["jobs"]["test"]["strategy"]["matrix"]
    return [str(v) for v in matrix["python-version"]]


def ci_dot_python() -> str:
    """``.python-version``, first non-comment line (the same rule ``scripts/ci/uv_env.sh`` uses)."""
    for line in DOT_PYTHON.read_text(encoding="utf-8").splitlines():
        line = line.split("#")[0].strip()
        if line:
            return line
    raise AssertionError(".python-version pins nothing")


def ci_setup_node_version() -> str:
    """The ``node-version:`` the workflow hands ``actions/setup-node``."""
    for job in ci_workflow()["jobs"].values():
        for step in job.get("steps", []):
            if "setup-node" in str(step.get("uses", "")):
                return str(step["with"]["node-version"])
    raise AssertionError("ci.yml installs node with no actions/setup-node step?")


def uv_required_floor() -> str:
    """``[tool.uv] required-version``'s floor, i.e. the ``0.5`` of ``>=0.5``."""
    match = re.search(
        r'required-version\s*=\s*">=\s*([0-9.]+)"', PYPROJECT.read_text(encoding="utf-8")
    )
    assert match, "pyproject.toml no longer declares [tool.uv] required-version"
    return match.group(1)


def bootstrapped_uv_version() -> str:
    """The uv ``scripts/setup/bootstrap.sh`` installs when uv is missing."""
    match = re.search(
        r'^UV_VERSION="\$\{UV_VERSION:-(\d+(?:\.\d+)*)\}"',
        BOOTSTRAP.read_text(encoding="utf-8"),
        re.M,
    )
    assert match, "bootstrap.sh no longer pins UV_VERSION in the shape tests read"
    return match.group(1)


def node_engine_floor() -> str:
    """The ``engines.node`` floor in package.json (``>=20.19.0`` -> ``20.19.0``)."""
    spec = json.loads(PACKAGE_JSON.read_text(encoding="utf-8"))["engines"]["node"]
    match = re.search(r">=\s*([0-9.]+)", str(spec))
    assert match, f"package.json engines.node is not a >= floor: {spec!r}"
    return match.group(1)


# ---------------------------------------------------------------------------------------
# versions: compare, and say what is wrong instead of raising on the first odd shape
# ---------------------------------------------------------------------------------------


def version_tuple(value: str) -> tuple[int, ...]:
    """``"v0.2.99"`` / ``"20.20.2"`` / ``"3.12"`` -> the digits, as a tuple."""
    parts = re.findall(r"\d+", str(value))
    if not parts:
        raise AssertionError(f"{value!r} is not a version")
    return tuple(int(p) for p in parts)


def at_least(version: str, floor: str) -> bool:
    """``version >= floor`` by number, not by string (so 3.9 does not beat 3.11)."""
    a, b = version_tuple(version), version_tuple(floor)
    width = max(len(a), len(b))
    return a + (0,) * (width - len(a)) >= b + (0,) * (width - len(b))


def python_problems(pinned: str, *, matrix: list[str], dot_python: str) -> list[str]:
    """Why ``pinned`` is not the interpreter CI runs (empty means it is)."""
    problems: list[str] = []
    if pinned != dot_python:
        problems.append(f"the container pins python {pinned} but .python-version pins {dot_python}")
    if pinned not in matrix:
        problems.append(
            f"the container pins python {pinned}, which is no row of the ci.yml matrix {matrix}"
        )
    return problems


def uv_problems(pinned: str, *, floor: str, bootstrap_pin: str) -> list[str]:
    """Why ``pinned`` is not a uv this repository would accept (empty means it is)."""
    problems: list[str] = []
    if not at_least(pinned, floor):
        problems.append(
            f"the container pins uv {pinned}, below the required-version >= {floor} floor "
            "in pyproject.toml - that uv may read uv.lock a second way and rewrite it"
        )
    if pinned != bootstrap_pin:
        problems.append(
            f"the container pins uv {pinned} but scripts/setup/bootstrap.sh installs {bootstrap_pin}"
        )
    return problems


def node_problems(pinned: str, *, setup_node: str, engines_floor: str) -> list[str]:
    """Why ``pinned`` is not the node the web check runs on (empty means it is)."""
    problems: list[str] = []
    if version_tuple(pinned)[0] != version_tuple(setup_node)[0]:
        problems.append(
            f"the container pins node {pinned} but ci.yml installs {setup_node} with setup-node"
        )
    if not at_least(pinned, engines_floor):
        problems.append(
            f"the container pins node {pinned}, below the >={engines_floor} engines floor "
            "package.json declares for the render check"
        )
    return problems


# ---------------------------------------------------------------------------------------
# the pins, agreed with CI
# ---------------------------------------------------------------------------------------


def test_the_container_pins_cis_interpreter() -> None:
    problems = python_problems(
        build_args()["PYTHON_VERSION"], matrix=ci_python_matrix(), dot_python=ci_dot_python()
    )
    assert not problems, "; ".join(problems)


@pytest.mark.parametrize("pinned", ["3.9", "3.10", "3.13", "3.14", "4.0"])
def test_a_python_outside_the_ci_matrix_is_refused(pinned: str) -> None:
    """The ticket's own acceptance case, in both directions.

    3.13 is in the matrix but is not the pin; 3.14 is neither. Either way the container would be
    a machine no CI job runs on, which is the drift this file exists to catch.
    """
    assert python_problems(pinned, matrix=ci_python_matrix(), dot_python=ci_dot_python())


def test_the_container_pins_a_uv_this_repository_accepts() -> None:
    problems = uv_problems(
        build_args()["UV_VERSION"],
        floor=uv_required_floor(),
        bootstrap_pin=bootstrapped_uv_version(),
    )
    assert not problems, "; ".join(problems)


@pytest.mark.parametrize("pinned", ["0.4", "0.4.99", "0.1", "0.0.1"])
def test_a_uv_below_the_required_version_floor_is_refused(pinned: str) -> None:
    assert uv_problems(pinned, floor=uv_required_floor(), bootstrap_pin=bootstrapped_uv_version())


@pytest.mark.parametrize("pinned", ["18.20.4", "22.12.0", "20.17.0"])
def test_a_node_the_web_check_cannot_use_is_refused(pinned: str) -> None:
    """Wrong major (18, 22) or under the engines floor (20.17.0 < 20.19.0)."""
    assert node_problems(
        pinned, setup_node=ci_setup_node_version(), engines_floor=node_engine_floor()
    )


def test_the_container_pins_the_ci_node() -> None:
    problems = node_problems(
        build_args()["NODE_VERSION"],
        setup_node=ci_setup_node_version(),
        engines_floor=node_engine_floor(),
    )
    assert not problems, "; ".join(problems)


def test_every_pin_names_an_exact_version() -> None:
    """No ``latest``, no floating majors, no untagged bases - and no ``ARG`` without a default.

    The three ``FROM`` lines take their versions from ARGs, so "pinned" means the ARG has a
    default and that default carries digits.
    """
    args = build_args()
    for from_ref in base_images():
        assert "latest" not in from_ref, from_ref
        name, _, tag = from_ref.partition(":")
        assert tag, f"an untagged base image: {from_ref}"
        pinned = re.fullmatch(r"\$\{(\w+)\}.*", tag)
        if pinned:
            assert pinned.group(1) in args, f"{from_ref} uses an ARG with no default"
            assert re.search(r"\d", args[pinned.group(1)]), args[pinned.group(1)]
        else:
            assert re.search(r"\d", tag), f"{name}:{tag} is not a version"
    # ...and the pins that are not interpreter bases still have to look like versions.
    for name in ("UV_VERSION", "ACT_VERSION"):
        assert re.fullmatch(r"v?\d+(\.\d+)+", args[name]), f"{name}={args[name]!r}"
    # The uv installer is checked by sha256 before it runs, like bootstrap's copy of the pin.
    assert re.fullmatch(r"[0-9a-f]{64}", args["UV_INSTALLER_SHA256"]), args["UV_INSTALLER_SHA256"]
    assert args["UV_INSTALLER_SHA256"] == re.search(
        r'UV_INSTALLER_SHA256="\$\{UV_INSTALLER_SHA256:-([0-9a-f]{64})\}"',
        BOOTSTRAP.read_text(encoding="utf-8"),
    ).group(1), "the uv installer sha256 differs from scripts/setup/bootstrap.sh's"


def test_the_digests_act_is_installed_with_are_the_ones_per_architecture() -> None:
    """One per architecture, both 64 hex, and not the same string twice."""
    args = build_args()
    digests = {k: v for k, v in args.items() if k.startswith("ACT_SHA256_")}
    assert set(digests) == {"ACT_SHA256_X86_64", "ACT_SHA256_ARM64"}, sorted(digests)
    for digest in digests.values():
        assert re.fullmatch(r"[0-9a-f]{64}", digest), digest
    assert len(set(digests.values())) == 2, "both architectures cannot share one tarball"


# ---------------------------------------------------------------------------------------
# the two files, one source of truth
# ---------------------------------------------------------------------------------------


def test_devcontainer_builds_the_containerfile_it_points_at() -> None:
    config = devcontainer()
    build = config["build"]  # type: ignore[index]
    assert "dockerfile" in build and "image" not in build, (
        "the dev container has to BUILD deploy/container/Containerfile.dev, not pull an image "
        "that may be someone's local tag"
    )
    resolved = (DEVCONTAINER.parent / build["dockerfile"]).resolve()
    assert resolved == CONTAINERFILE.resolve(), resolved
    assert (DEVCONTAINER.parent / build["context"]).resolve() == REPO


def test_devcontainer_repeats_the_pins_exactly_as_the_containerfile_declares_them() -> None:
    """Two copies of a version are only safe if they are checked against each other."""
    args = build_args()
    declared = devcontainer()["build"]["args"]  # type: ignore[index]
    assert set(declared) <= set(args), (
        f"devcontainer.json invents ARGs: {set(declared) - set(args)}"
    )
    for name, value in declared.items():
        assert str(value) == args[name], (
            f"{name}: devcontainer.json says {value!r}, "
            f"deploy/container/Containerfile.dev says {args[name]!r} - one of them is stale"
        )
    for name in ("PYTHON_VERSION", "UV_VERSION", "NODE_VERSION", "ACT_VERSION"):
        assert name in declared, f"devcontainer.json does not pass {name}"


def test_devcontainer_is_a_developer_with_the_right_groups() -> None:
    config = devcontainer()
    assert config.get("remoteUser", "root") != "root", "a dev container that roots everything"
    text = DEVCONTAINER.read_text(encoding="utf-8")
    for group in ("audio", "docker"):
        assert group in text, f"devcontainer.json never mentions the {group} group"


def test_devcontainer_bootstraps_on_create() -> None:
    config = devcontainer()
    assert "postCreateCommand" in config, "nothing runs on create: the box is empty"
    assert "make bootstrap" in str(config["postCreateCommand"]), config["postCreateCommand"]
    # bootstrap is idempotent, but an unattended container must not be waiting on a prompt.
    assert "--yes" in str(config["postCreateCommand"]), "postCreateCommand would stop at a prompt"


def test_the_opt_in_mounts_and_their_caveats_are_in_the_file() -> None:
    """Opt-in means commented out, and the caveats where somebody would uncomment them.

    The ticket is explicit that the docker-socket and ``/dev/snd`` mounts - and what act can
    still not do with them - are not to be hidden, so they are checked for in this file's own
    comments, next to the lines they qualify.
    """
    config = devcontainer()
    assert config.get("runArgs", []) == [], (
        "the audio and docker mounts are opt-in: live `runArgs` would hand every container a "
        "host device and the host's daemon"
    )
    comments = "\n".join(devcontainer_comments())
    for needle in ("--device", "/dev/snd", "/var/run/docker.sock", "--group-add"):
        assert needle in comments, f"the commented mounts do not name {needle!r}"
    for caveat in ("gid", "host"):
        assert caveat in comments.lower(), "the mounts are listed without what they cost"
    assert "docs/ci.md" in comments, "the caveats do not point at the document that has the rest"
    # The hardware-labelled jobs stay skipped either way, and say so here too.
    assert "self-hosted" in comments and "hardware" in comments


def test_the_devcontainer_holds_its_own_shutdown_behaviour() -> None:
    """With the host socket mounted, a default `shutdownActions` stops containers it does not own."""
    assert devcontainer().get("shutdownActions") == [], (
        "devcontainer.json should pin shutdownActions to [] - the default stops and removes "
        "containers on a daemon that is the host's"
    )


# ---------------------------------------------------------------------------------------
# the image's own promises
# ---------------------------------------------------------------------------------------


def test_the_image_is_a_toolbox_not_a_server() -> None:
    text = containerfile_text()
    assert "ENTRYPOINT" not in text, (
        "this is a development image: a service entrypoint is the runtime Containerfile's job"
    )
    assert re.search(r"^CMD\s*\[", text, re.M), "no CMD: a bare `docker run` should get a shell"
    assert re.search(r"^USER\s+(?!root)\w+", text, re.M), "the container should not run as root"
    assert re.search(r"^WORKDIR\s+\S+", text, re.M)


def test_the_image_installs_the_system_libraries_and_the_basic_tools() -> None:
    """The apt list is `make bootstrap`'s prerequisite check answered in advance.

    libportaudio2 + alsa-utils are the runtime pair from the runtime image; git, curl and make
    are what the CI scripts shell out to.
    """
    install = re.search(r"apt-get install(.*?)rm -rf /var/lib/apt", containerfile_text(), re.S)
    assert install, "cannot find the apt-get install step"
    packages = install.group(1)
    for needed in (
        "libportaudio2",
        "alsa-utils",
        "git",
        "curl",
        "make",
        "ca-certificates",
        # the node binary arrives by COPY out of the node image, and it is linked against the
        # C++ runtime python:slim has no reason to carry
        "libstdc++6",
    ):
        assert needed in packages, f"the dev image does not install {needed}"
    assert "sudo" not in packages, "sudo in a dev image is an invitation to drift from CI"


def test_the_image_carries_the_ci_environment() -> None:
    """The workflow's `env:` block, so a container run mirrors the jobs."""
    text = containerfile_text()
    env_block = re.search(r"^ENV((?:.*\\\n)*.*)", text, re.M)
    assert env_block, "no ENV block"
    env = env_block.group(1)
    for declaration in (
        "PYTHONUNBUFFERED=1",
        "PIPELINE_LOG_LEVEL=WARNING",
        "UV_PYTHON_DOWNLOADS=never",
    ):
        assert declaration in env, f"the image does not set {declaration} (ci.yml does)"
    assert "PIPELINE_LOG_LEVEL" in CI_WORKFLOW.read_text(encoding="utf-8")


def test_the_image_makes_the_two_groups_that_decide_what_it_can_see() -> None:
    text = containerfile_text()
    assert re.search(r"getent group audio", text), "no audio group: /dev/snd would be unreadable"
    assert re.search(r"getent group docker", text), (
        "no docker group: the mounted socket is unusable"
    )
    assert re.search(r"useradd[^\n]*--groups[^\n]*audio[^\n]*docker", text), (
        "the developer has to be a member of both, or the mounts buy nothing"
    )
    assert "/dev/snd" in text and "/var/run/docker.sock" in text, (
        "the two host mounts belong in the image's own header, not only in the json"
    )


def test_the_image_says_what_a_container_cannot_do() -> None:
    """The act caveats, in the file a person edits when the jobs will not run."""
    text = containerfile_text()
    comments = "\n".join(line for line in text.splitlines() if line.startswith("#"))
    for needle in ("self-hosted", "hardware", "daemon", "docs/ci.md"):
        assert needle in comments, f"the header does not explain {needle!r}"


def test_the_image_proves_its_own_pins_during_the_build() -> None:
    """A RUN that compares what is installed with what the ARGs claim - so a base image that
    quietly moves cannot produce an image whose tools disagree with its own metadata."""
    text = containerfile_text()
    if "RUN set -eux" not in text:
        pytest.fail("the final version self-check RUN is gone")
    body = text[text.rindex("RUN set -eux") :]
    for probe in (
        "PYTHON_VERSION",
        "UV_VERSION",
        "NODE_VERSION",
        "act --version",
        "docker --version",
        "libportaudio.so.2",
    ):
        assert probe in body, f"the build no longer checks {probe}"


def test_the_image_warms_both_lock_files_at_build_time() -> None:
    """`uv sync --frozen --no-install-project` + `npm ci` from the committed locks.

    That is the build-time proof that the locked sets install on this interpreter, and the
    reason the first `uv sync` / `npm ci` inside a container is not a download.
    """
    text = containerfile_text()
    assert "uv sync --frozen --no-install-project" in text
    assert "npm ci" in text
    assert "COPY pyproject.toml uv.lock" in text and "COPY package.json package-lock.json" in text


# ---------------------------------------------------------------------------------------
# the check script, the Makefile target, and the honest skip
# ---------------------------------------------------------------------------------------


def test_the_check_script_exists_and_parses() -> None:
    assert CHECK.is_file() and CHECK.stat().st_mode & 0o111, "make devcontainer-check needs it"
    assert CHECK.read_text(encoding="utf-8").startswith("#!/")
    parsed = subprocess.run(["bash", "-n", str(CHECK)], capture_output=True, text=True, check=False)
    assert parsed.returncode == 0, parsed.stderr


def test_the_check_script_reports_the_skip_instead_of_inventing_a_pass() -> None:
    """`--engine none` is the case a CI runner without docker hits: exit 0, and it says skipped."""
    proc = subprocess.run(
        ["bash", str(CHECK), "--engine", "none"],
        capture_output=True,
        text=True,
        check=False,
        cwd=REPO,
    )
    assert proc.returncode == 0, proc.stderr
    assert "SKIPPED, not passed" in proc.stdout, proc.stdout
    assert "tests/test_dev_container.py" in proc.stdout, (
        "the skip should say what was checked instead"
    )


def test_the_check_scripts_usage_and_its_bad_argument() -> None:
    help_run = subprocess.run(
        ["bash", str(CHECK), "--help"], capture_output=True, text=True, check=False, cwd=REPO
    )
    assert help_run.returncode == 0
    for flag in ("--fast", "--engine", "--image", "--no-build"):
        assert flag in help_run.stdout, f"--help does not document {flag}"
    bad = subprocess.run(
        ["bash", str(CHECK), "--nope"], capture_output=True, text=True, check=False, cwd=REPO
    )
    assert bad.returncode == 2 and "usage:" in bad.stderr


def test_the_check_script_runs_the_acceptance_commands() -> None:
    """`make bootstrap`, `make lint`, `make quick` inside the image, and the honest `--list`."""
    text = CHECK.read_text(encoding="utf-8")
    assert "make bootstrap" in text and "make lint" in text and "make quick" in text
    assert "run_all.sh --list" in text, "the runner question inside the container goes unasked"
    assert "COPY --chown=dev:dev" in text, (
        "the checkout is copied in, not bind-mounted: a host .venv must not be what passed"
    )


def test_makefile_exposes_the_check() -> None:
    make = MAKEFILE.read_text(encoding="utf-8")
    assert re.search(r"^[ \t]*bash scripts/ci/dev_container_check\.sh$", make, re.M), (
        "the Makefile needs a target whose recipe is the script, like every other target"
    )
    phony = re.search(r"^\.PHONY:(?:.*\\\n)*.*$", make, re.M).group(0)
    assert "devcontainer-check" in phony, "make would not treat it as a phony target"
    assert re.search(r"^devcontainer-check:.*## ", make, re.M), "make help would not list it"
    assert "devcontainer-check" in make, "help-ci"


# ---------------------------------------------------------------------------------------
# the build context: no host packages, in the literal sense
# ---------------------------------------------------------------------------------------


def test_the_build_context_excludes_the_host_environment() -> None:
    """.dockerignore is how "no host packages assumed" is true rather than hoped for.

    `.venv` is the one that matters: an image that ships a host-built environment proves nothing.
    """
    assert DOCKERIGNORE.is_file(), (
        "no .dockerignore: the build context would include .venv (400 MB)"
    )
    rules = [
        line.strip()
        for line in DOCKERIGNORE.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    for rule in (".venv/", "node_modules/", "__pycache__/", ".ci/*"):
        assert rule in rules, f".dockerignore does not exclude {rule}"
    assert "! .ci/audit-ignore.toml" in " ".join(rules) or "!.ci/audit-ignore.toml" in rules, (
        "the audit's exception list is committed and has to survive the ignore"
    )
    assert RUN_ALL.is_file()  # the thing that has to keep working inside the image


# ---------------------------------------------------------------------------------------
# the documents that promise it
# ---------------------------------------------------------------------------------------


def test_docs_ci_md_carries_the_container_path() -> None:
    doc = CI_DOC.read_text(encoding="utf-8")
    for needle in (
        "deploy/container/Containerfile.dev",
        "devcontainer.json",
        "make devcontainer-check",
        "/var/run/docker.sock",
        "/dev/snd",
        "self-hosted",
    ):
        assert needle in doc, f"docs/ci.md does not cover {needle!r}"
    assert "3.1" in doc and "dev container" in doc.lower()


def test_docs_deployment_md_carries_the_container_path() -> None:
    doc = DEPLOY_DOC.read_text(encoding="utf-8")
    for needle in (
        "deploy/container/Containerfile.dev",
        ".devcontainer/devcontainer.json",
        "scripts/ci/dev_container_check.sh",
        "make devcontainer-check",
        "7.1",
    ):
        assert needle in doc, f"docs/deployment.md does not cover {needle!r}"
    # every repo path the new section cites exists (the same rule the rest of the page is held to)
    for name in sorted(set(re.findall(r"(?<![\w/.-])(?:deploy|scripts)/[\w./-]+", doc))):
        candidate = REPO / name.rstrip(".,:")
        assert candidate.exists() or candidate.with_suffix("").exists(), (
            f"cites {name}, which does not exist"
        )


def test_readme_offers_the_container_for_a_box_without_uv_or_portaudio() -> None:
    """The ticket's last sentence, made checkable: a reader who cannot install the two is pointed
    at the image, and told why it is the same as CI."""
    readme = README.read_text(encoding="utf-8")
    assert "deploy/container/Containerfile.dev" in readme
    assert "cannot install" in readme, "the README does not name the case it is for"
    assert "make devcontainer-check" in readme
    assert "Containerfile.dev" in readme and "devcontainer.json" in readme


def test_the_run_all_report_names_a_missing_engine() -> None:
    """`make ci` in a container with no socket has to say that, not fail obscurely later."""
    source = (REPO / "scripts" / "ci" / "run_workflows.py").read_text(encoding="utf-8")
    assert "docker_daemon" in source and "act_caveat" in source
    assert "notes()" in source, "the runner line prints no caveat"
