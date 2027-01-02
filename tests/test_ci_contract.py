"""CI contract: the coverage floor, and the thin workflow that runs it (mini-me4.2).

These are deliberate guard tests.  They exist to fail:

* if the coverage floor in ``scripts/ci/test.sh`` (or the ``Makefile``) is lowered below
  :data:`GUARD_FLOOR` **without** a ``coverage-floor-justify: <reason>`` comment;
* if the floor stops being handed to ``pytest --cov-fail-under``, i.e. becomes decoration;
* if ``.github/workflows/ci.yml`` starts containing logic instead of calling
  ``scripts/ci/*.sh``, drops a trigger, installs Python ad hoc, or stops uploading the
  coverage report;
* if a workflow names a ``scripts/ci`` script that is missing, not executable or does not
  parse - the other half of "the workflow files only call them" (see
  :func:`test_workflow_scripts_exist_and_parse`);
* if the pins stop being pins (``mini-hv3.1``): ``.python-version`` missing, off the test
  matrix, or not what the non-matrix jobs install; ``[tool.uv] required-version`` dropped;
  the lock-drift step gone from the lint job; or ``scripts/ci/lock_check.sh`` no longer red
  on a stale ``uv.lock``.  Each of those is a fresh clone and a CI job back on a different
  interpreter or a different package set, which is the one thing a lock file exists to prevent.
* if the workflows stop being hardened (``mini-hv3.3``): a job without ``timeout-minutes`` (a
  hung job then burns a runner for the platform's 6 h default), a ``uses:`` line pointing at a
  branch or a floating major tag instead of a full commit SHA (a retagged upstream changes what
  runs with no diff here), a pin whose version is not written next to it, or a retry added to
  the YAML instead of to ``scripts/ci/uv_env.sh`` where the install actually happens.  The retry
  itself is tested by running it against a fake ``uv``, not by reading the script.
* if the pull-request reports stop being reports (``mini-hv3.9``): the coverage and benchmark
  jobs each carry one extra step that turns their numbers into a block on the pull request, and
  those steps are pinned in position, run even when the gate above them went red, and are the
  *only* thing holding ``pull-requests: write`` - which stays scoped to exactly those two jobs
  while everything else keeps ``contents: read``.
* if the dependency audit stops being a gate (``mini-hv3.4``): ``scripts/ci/audit.sh`` is run
  for real against planted reports, and it has to refuse a high advisory, refuse an exception
  whose expiry has passed or whose advisory has gone away (each with the reason on file printed),
  and refuse a stub reason.  ``.github/workflows/security.yml`` obeys the same thin-workflow
  contract as the others, and the two jobs it is *alongside* - the coverage job in ``ci.yml``
  and the benchmark job in ``benchmark.yml`` - are pinned step-for-step, so an "audit job"
  cannot quietly stand in for either.  The render check's jsdom has to come from a committed
  lock file and be installed with ``npm ci``, for the same reason ``uv.lock`` does: two
  identical commits must not get two different checks.

The rules themselves live in ``scripts/ci/check_coverage_floor.py`` so the test job can run
them as a step too; this module only asserts that the repository obeys them and that the
guard still bites.
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from types import ModuleType

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
ENTRY_POINT = REPO / "scripts/ci/test.sh"
WORKFLOW = REPO / ".github/workflows/ci.yml"
BENCH_WORKFLOW = REPO / ".github/workflows/benchmark.yml"
SECURITY_WORKFLOW = REPO / ".github/workflows/security.yml"
WORKFLOWS = sorted((REPO / ".github").glob("workflows/*.yml"))
# The pins (`mini-hv3.1`): one interpreter, one uv, and a lock that has to keep agreeing with
# the manifest it was resolved from.
PYTHON_VERSION_FILE = REPO / ".python-version"
PYPROJECT = REPO / "pyproject.toml"
LOCK_SCRIPT = REPO / "scripts/ci/lock_check.sh"
UV_ENV_SCRIPT = REPO / "scripts/ci/uv_env.sh"
GITIGNORE = REPO / ".gitignore"
README = REPO / "README.md"
QUICKSTART = REPO / "docs/quickstart.md"
CI_DOC = REPO / "docs/ci.md"
MAKEFILE = REPO / "Makefile"
# The dependency audit (`mini-hv3.4`): the gate, the verdict behind it, the exception file, and
# the planted reports that prove the gate bites.
AUDIT_SCRIPT = REPO / "scripts/ci/audit.sh"
AUDIT_VERDICT_SCRIPT = REPO / "scripts/ci/audit_report.py"
AUDIT_IGNORE_FILE = REPO / ".ci/audit-ignore.toml"
AUDIT_FIXTURES = REPO / "tests/ci_fixtures/audit"
# The render check's one Node dependency, pinned the same two-file way as the Python half.
JSDOM_MANIFEST = REPO / "package.json"
JSDOM_LOCK = REPO / "package-lock.json"
JSDOM_INSTALL_SCRIPT = REPO / "scripts/ci/jsdom_install.sh"
# The two workflows that gate a commit.  `.github/workflows/release.yml` is deliberately not
# in this list: a release is triggered by a tag, not by a commit, and demanding a
# `pull_request` trigger of the thing that publishes releases would be nonsense. Its own
# contract - tag triggers, explicit actions, and what it may and may not publish - is pinned
# in tests/test_release_flow.py.  `security.yml` is in the list: an advisory is a property of a
# commit's dependency set, so the audit belongs on every commit too (plus a weekly schedule, for
# the advisories published after the commit that pinned the version).
COMMIT_WORKFLOWS = [WORKFLOW, BENCH_WORKFLOW, SECURITY_WORKFLOW]

# The floor the ticket set in stone.  Lowering it needs a `coverage-floor-justify:` comment
# in the same file - that is the whole point of this module, so the value is asserted here
# rather than trusted from the script.
GUARD_FLOOR = 85

# The per-job wall-clock ceilings (`mini-hv3.3`), as the ticket set them: a little above the
# observed wall clock of that job, so a hang fails loudly instead of running to GitHub's own 6 h
# default.  Raising one because a leg genuinely got slower is legitimate - change it here and in
# the workflow together, so the number stays a decision rather than a default.
EXPECTED_TIMEOUTS: dict[str, dict[str, int]] = {
    "ci.yml": {"lint": 10, "test": 30, "deploy": 15},
    "benchmark.yml": {"benchmark": 30},
    "security.yml": {"audit": 10},
    "release.yml": {"release": 20, "pypi": 20},
}

# GitHub's own ceiling for one job.  Asking for more is silently capped, so a bigger number is a
# mistake pretending to be a safety net.
MAX_TIMEOUT_MINUTES = 360

#: A full commit SHA, which is the only ref a `uses:` line is allowed to name.  A branch or a
#: major tag is a pointer somebody else can move.
FULL_SHA = re.compile(r"[0-9a-f]{40}\Z")

#: One `uses: owner/repo@ref  # vX.Y.Z` line.  `owner` and `repo` are deliberately strict: a
#: reusable-workflow call (`uses: ./.github/workflows/x.yml`) has no action ref to pin, and the
#: `@`-less line is skipped by :func:`_action_pins` before this is ever tried.
_USES_LINE = re.compile(
    r"^\s*(?:-\s+)?uses:\s*"
    r"(?P<action>[A-Za-z0-9._-]+/[A-Za-z0-9._-]+)@(?P<ref>[^\s#]+)"
    r"\s*(?:#\s*(?P<comment>.*?))?\s*$"
)


def _load_guard() -> ModuleType:
    """Import scripts/ci/check_coverage_floor.py (scripts/ is not a package)."""
    name = "check_coverage_floor"
    spec = importlib.util.spec_from_file_location(name, REPO / "scripts/ci/check_coverage_floor.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # @dataclass resolves annotations through sys.modules[cls.__module__], so the module
    # has to be registered before it is executed.
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


guard = _load_guard()


def _workflow(path: Path = WORKFLOW) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _runs(workflow: dict) -> list[tuple[str, str]]:
    """Every `(job, run)` command string in the workflow."""
    out: list[tuple[str, str]] = []
    for job_id, job in workflow["jobs"].items():
        for step in job.get("steps", []):
            if "run" in step:
                out.append((str(job_id), str(step["run"]).strip()))
    return out


# ---------------------------------------------------------------------------------------
# the coverage floor
# ---------------------------------------------------------------------------------------


def test_guard_floor_constant_matches_the_ticket() -> None:
    assert guard.ABSOLUTE_FLOOR == GUARD_FLOOR


def test_every_declared_coverage_floor_is_at_least_85() -> None:
    """test.sh, the Makefile and the workflow must all ask for >= 85%."""
    floors = guard.discover_floors(REPO)
    assert floors, "no COV_FAIL_UNDER declared anywhere - the gate is gone"
    by_path = {f.path: f.value for f in floors}
    assert by_path["scripts/ci/test.sh"] >= GUARD_FLOOR, by_path
    assert all(value >= GUARD_FLOOR for value in by_path.values()), by_path


def test_coverage_floor_has_not_been_lowered_without_a_justification() -> None:
    """The deliberate guard: a silent drop below 85% breaks the build."""
    problems = guard.find_problems(REPO)
    assert problems == [], "coverage floor regressed:\n" + "\n".join(f"  {p}" for p in problems)


def test_entry_point_runs_the_whole_job() -> None:
    """`bash scripts/ci/test.sh` alone has to be the whole CI test job."""
    text = ENTRY_POINT.read_text(encoding="utf-8")
    for flag in (
        "ensure_venv",  # installs (with uv)
        "scripts/ci/check_coverage_floor.py",  # the floor guard
        "scripts/ci/lint.sh",  # ruff + mypy
        "--cov=src/minirew",
        "--cov-report=xml",
        "--cov-report=term-missing",
        "--cov-fail-under=",
        "scripts/hw_smoke.py",
    ):
        assert flag in text, f"scripts/ci/test.sh no longer does: {flag}"
    # The install itself lives in the helper every ci script shares, and it is uv.
    assert "uv sync --frozen" in (REPO / "scripts/ci/uv_env.sh").read_text(encoding="utf-8")


def test_entry_point_prints_one_parseable_coverage_line() -> None:
    """The job log ends with exactly one `COVERAGE: <pct>%` line that a machine can read."""
    lines = ENTRY_POINT.read_text(encoding="utf-8").splitlines()
    emitted = [ln for ln in lines if 'echo "COVERAGE: ' in ln]
    assert len(emitted) == 1, emitted
    assert guard.parse_coverage_line("COVERAGE: 85.3%") == pytest.approx(85.3)
    assert guard.parse_coverage_line("COVERAGE: 92%") == pytest.approx(92.0)
    assert guard.parse_coverage_line("coverage: 85.3%") is None
    assert guard.parse_coverage_line("TOTAL 4566 503 85.3%") is None


# ---------------------------------------------------------------------------------------
# the guard bites (it must not be a test that can only pass)
# ---------------------------------------------------------------------------------------


def _fake_repo(tmp_path: Path, floor: int, justify: str | None = None) -> Path:
    """A minimal tree the guard can inspect: an entry point declaring `floor`."""
    script = tmp_path / "scripts/ci/test.sh"
    script.parent.mkdir(parents=True, exist_ok=True)
    header = f"# coverage-floor-justify: {justify}\n" if justify else ""
    script.write_text(
        f"""{header}COV_FAIL_UNDER="${{COV_FAIL_UNDER:-{floor}}}"
pytest --cov=src/minirew --cov-fail-under="$COV_FAIL_UNDER"
""",
        encoding="utf-8",
    )
    return tmp_path


def test_guard_rejects_a_lowered_floor_silently(tmp_path: Path) -> None:
    problems = guard.find_problems(_fake_repo(tmp_path, 70))
    assert len(problems) == 1
    assert "coverage-floor-justify" in str(problems[0])


def test_guard_allows_a_lowered_floor_with_a_written_reason(tmp_path: Path) -> None:
    reason = "the DSP modules move to their own package in the next epic; tests follow"
    assert guard.find_problems(_fake_repo(tmp_path, 70, reason)) == []


def test_guard_rejects_a_stub_justification(tmp_path: Path) -> None:
    problems = guard.find_problems(_fake_repo(tmp_path, 70, "oops, will fix later"))
    assert len(problems) == 1
    assert "chars" in str(problems[0])


def test_prose_about_the_marker_is_not_a_justification(tmp_path: Path) -> None:
    """Documenting the marker must not quietly licence a lower floor."""
    repo = _fake_repo(tmp_path, 70)
    script = repo / "scripts/ci/test.sh"
    script.write_text(
        "# COV_FAIL_UNDER may not drop below 85 without a coverage-floor-justify: comment.\n"
        + script.read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    problems = [str(p) for p in guard.find_problems(repo)]
    assert any("no `coverage-floor-justify:` comment" in p for p in problems), problems
    assert guard.justify_reason("# see the coverage-floor-justify: docs for the rules") is None
    assert (
        guard.justify_reason("x = 1  # coverage-floor-justify: because the suite moved on") is None
    )
    assert (
        guard.justify_reason("# coverage-floor-justify: the suite moved on, ticket #741")
        == "the suite moved on, ticket #741"
    )


def test_guard_notices_the_gate_being_unwired(tmp_path: Path) -> None:
    repo = _fake_repo(tmp_path, GUARD_FLOOR)
    script = repo / "scripts/ci/test.sh"
    script.write_text(
        script.read_text(encoding="utf-8").replace("--cov-fail-under=", "--cov-report="),
        encoding="utf-8",
    )
    problems = [str(p) for p in guard.find_problems(repo)]
    assert any("cov-fail-under" in p for p in problems), problems


def test_guard_notices_the_floor_default_disappearing(tmp_path: Path) -> None:
    repo = _fake_repo(tmp_path, GUARD_FLOOR)
    script = repo / "scripts/ci/test.sh"
    script.write_text("pytest --cov=src/minirew --cov-fail-under=99\n", encoding="utf-8")
    problems = [str(p) for p in guard.find_problems(repo)]
    assert any("no COV_FAIL_UNDER default" in p for p in problems), problems


# ---------------------------------------------------------------------------------------
# the pins: one interpreter, one uv, and a lock that has to agree with its manifest
# ---------------------------------------------------------------------------------------


def pinned_python() -> str:
    """What `.python-version` names, read the way `python_pin` in uv_env.sh reads it."""
    for line in PYTHON_VERSION_FILE.read_text(encoding="utf-8").splitlines():
        line = line.split("#")[0].strip()
        if line:
            return line
    return ""


def _matrix_python_versions(workflow: dict) -> list[str]:
    """Every interpreter named by a `python-version` matrix in the workflow."""
    versions: list[str] = []
    for job in workflow["jobs"].values():
        matrix = (job.get("strategy") or {}).get("matrix") or {}
        versions.extend(str(v) for v in matrix.get("python-version", []))
    return versions


def _literal_setup_python_versions() -> dict[str, list[str]]:
    """`python-version` per workflow for the setup-python steps that name one outright.

    A matrix row (`${{ matrix.python-version }}`) is not literal and is not what the pin is
    supposed to agree with; those are the non-matrix jobs - lint, deploy, benchmark, release.
    """
    out: dict[str, list[str]] = {}
    for path in WORKFLOWS:
        found: list[str] = []
        for job in _workflow(path)["jobs"].values():
            for step in job.get("steps", []):
                if not str(step.get("uses", "")).startswith("actions/setup-python"):
                    continue
                value = str((step.get("with") or {}).get("python-version", ""))
                if "${{" not in value:
                    found.append(value)
        if found:
            out[path.name] = found
    return out


def _markdown_section(path: Path, heading: str) -> str:
    """One `## …` section of a markdown page, up to the next heading of the same level."""
    text = path.read_text(encoding="utf-8")
    assert heading in text, f"{path.name} has no {heading!r} heading"
    rest = text[text.index(heading) + len(heading) :]
    match = re.search(r"^#{1,2} ", rest, re.MULTILINE)
    return rest[: match.start()] if match else rest


def test_python_version_file_pins_exactly_one_interpreter() -> None:
    """A fresh clone must resolve what CI resolves, and `.python-version` is how it is told.

    Without it, `uv sync` on a bare clone picks whatever `python3` is on PATH - which is a
    different interpreter on every box, and the reason a green local run and a green job
    stopped meaning the same thing.
    """
    assert PYTHON_VERSION_FILE.is_file(), (
        ".python-version is gone: uv picks an interpreter off PATH again"
    )
    pin = pinned_python()
    assert re.fullmatch(r"\d+\.\d+", pin), f".python-version must be one X.Y version, got {pin!r}"
    requires = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]["requires-python"]
    major, minor = (int(part) for part in pin.split("."))
    floor = re.search(r"(\d+)\.(\d+)", requires)
    assert floor is not None, requires
    assert (major, int(floor.group(2))) >= (int(floor.group(1)), int(floor.group(2))), (
        f".python-version {pin} does not satisfy requires-python {requires}"
    )


def test_python_version_file_is_committed() -> None:
    """A pin in a gitignored file pins nothing."""
    ignore = {
        line.strip()
        for line in GITIGNORE.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    }
    assert ".python-version" not in ignore, ".python-version is gitignored - un-pin that"


def test_pinned_python_is_a_version_the_test_matrix_runs() -> None:
    """The acceptance rule: the pin is one of the interpreters the matrix tests."""
    matrix = _matrix_python_versions(_workflow())
    assert matrix, "the ci.yml test matrix has no python-version: the pin has nothing to match"
    assert pinned_python() in matrix, (
        f".python-version pins {pinned_python()}, which the test matrix {matrix} does not run"
    )


def test_pinned_python_is_what_the_non_matrix_jobs_install() -> None:
    """Every job outside the matrix must set up the pinned interpreter, in every workflow."""
    literal = _literal_setup_python_versions()
    assert literal, "no workflow installs a named interpreter any more"
    for name, versions in literal.items():
        assert set(versions) == {pinned_python()}, (
            f"{name} sets up {sorted(set(versions))}, but .python-version pins {pinned_python()}"
        )


def test_pyproject_declares_a_required_uv_version() -> None:
    """An ancient uv must say so out loud, not resolve the lock a second way.

    The floor is a floor, not a pin: `setup-uv` tracks uv itself, and a pinned equality would
    turn every upstream uv release into a red build here.
    """
    uv_table = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["tool"]["uv"]
    spec = str(uv_table.get("required-version", ""))
    assert spec, "[tool.uv] required-version is gone: any uv will do, including a wrong one"
    match = re.search(r">=\s*(\d+)\.(\d+)", spec)
    assert match is not None, f"required-version {spec!r} has no >= floor to check"
    assert (int(match.group(1)), int(match.group(2))) >= (0, 5), (
        f"required-version {spec!r}: PEP 735 dependency-groups, `uv lock --check` and the "
        f"uv.lock revision in this tree all postdate 0.5, so the floor must not be lower"
    )


def test_uv_env_forbids_silent_interpreter_downloads() -> None:
    """`UV_PYTHON_DOWNLOADS=never` lives in the shared helper, not only in the matrix."""
    bash = shutil.which("bash")
    assert bash

    def sourced(**extra_env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                bash,
                "-c",
                '. "$1"; printf "%s" "$UV_PYTHON_DOWNLOADS"',
                "sink",
                str(UV_ENV_SCRIPT),
            ],
            env={**os.environ, **extra_env},
            capture_output=True,
            text=True,
            check=False,
        )

    run = sourced()
    assert run.stdout == "never", run
    # An explicit override still wins, so one command can opt back in.
    opted = sourced(UV_PYTHON_DOWNLOADS="auto")
    assert opted.stdout == "auto", opted
    # The refusal has to be actionable: a box without the pinned interpreter is told the
    # command that fixes it, because uv itself only says the download is switched off.
    assert "uv python install" in UV_ENV_SCRIPT.read_text(encoding="utf-8")


def test_the_test_matrix_still_sets_both_env_vars_it_ever_did() -> None:
    """Moving the pin into uv_env.sh must not have dropped the per-job ones."""
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "UV_PYTHON_DOWNLOADS: never" in text
    assert "UV_PYTHON: ${{ matrix.python-version }}" in text


def test_ci_workflow_has_a_lock_drift_step() -> None:
    """`uv sync --frozen` installs uv.lock and never re-reads pyproject.toml.

    So a bump that skipped `uv lock` is not cosmetic: the test job stays green while measuring
    a package set nobody declared. The lint job's lock step is what refuses it, and - like
    every other step - it is one call into `scripts/ci`.
    """
    runs = _runs(_workflow())
    lock_runs = [(job, command) for job, command in runs if "lock_check" in command]
    assert lock_runs, f"no lock-drift step in ci.yml: {[c for _, c in runs]}"
    assert all(command == "bash scripts/ci/lock_check.sh" for _, command in lock_runs), lock_runs
    assert {job for job, _ in lock_runs} == {"lint"}, (
        "the drift gate belongs to the lint job: it is cheap, and it must run before anything "
        "installs from the lock"
    )

    text = LOCK_SCRIPT.read_text(encoding="utf-8")
    assert "uv lock --check" in text, (
        "the step no longer asks uv itself whether the lock is current"
    )
    for needle in ("uv.lock", "pyproject.toml", "uv lock"):
        assert needle in text, f"lock_check.sh no longer names {needle} in its message"
    assert "SKIPPED" in text, "the no-uv path has to print what it skipped, not stay silent"


def _sandbox_bin(tmp_path: Path, uv_body: str | None) -> dict[str, str]:
    """A PATH holding only what lock_check.sh shells out to, plus a stub `uv` when told to.

    The stub exists because the interesting answers - "stale" and "no interpreter here" -
    cannot be conjured from a real uv on demand, and because the real one would answer for
    *this* tree rather than for the tree under test.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for tool in ("dirname",):  # every scripts/ci/*.sh needs it for its ROOT= line
        located = shutil.which(tool)
        assert located is not None, f"this test needs `{tool}` on PATH"
        (bin_dir / tool).symlink_to(located)
    if uv_body is not None:
        stub = bin_dir / "uv"
        # The shebang is absolute because `env bash` would need a PATH, and this PATH is the
        # point of the test.
        bash = shutil.which("bash")
        assert bash is not None
        stub.write_text(f"#!{bash}\n" + uv_body, encoding="utf-8")
        stub.chmod(0o755)
    return {**os.environ, "PATH": str(bin_dir)}


def _run_lock_check(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    bash = shutil.which("bash")
    assert bash
    return subprocess.run(
        [bash, str(LOCK_SCRIPT)],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_lock_check_is_green_on_a_matching_tree() -> None:
    """The acceptance check, run for real: `uv lock --check` on this tree, by the real uv."""
    if shutil.which("uv") is None:
        pytest.skip("uv is not on PATH; the skip path is pinned by its own test")
    run = _run_lock_check(dict(os.environ))
    assert run.returncode == 0, (
        f"uv.lock is stale, or the gate is broken:\n{run.stdout}{run.stderr}"
    )
    assert "OK" in run.stdout


def test_lock_check_goes_red_when_the_lock_is_stale(tmp_path: Path) -> None:
    """The other half of the acceptance: a bump without a re-lock exits non-zero.

    A stub answers for uv here, because "stale" is not a state this tree is allowed to be in
    (the test above would then fail for the opposite reason).
    """
    args = tmp_path / "uv-args.txt"
    body = (
        'echo "$*" >"$STUB_UV_ARGS"\n'
        "echo 'The lockfile at `uv.lock` needs to be updated, but `--check` was provided.' >&2\n"
        "exit 1\n"
    )
    env = {**_sandbox_bin(tmp_path, body), "STUB_UV_ARGS": str(args)}
    run = _run_lock_check(env)
    assert run.returncode != 0, f"a stale lock must be red, got:\n{run.stdout}"
    assert args.read_text(encoding="utf-8").strip() == "lock --check", (
        "the gate must ask uv, not guess: " + args.read_text(encoding="utf-8")
    )
    message = run.stdout + run.stderr
    assert "uv lock" in message and "pyproject.toml" in message and "uv.lock" in message, message
    assert "commit" in message.lower(), f"the message must say to commit both files: {message}"


def test_lock_check_reports_the_skip_when_uv_is_absent(tmp_path: Path) -> None:
    """No uv is a reported skip, not a silent pass and not a red build."""
    run = _run_lock_check(_sandbox_bin(tmp_path, None))
    assert run.returncode == 0, run.stdout + run.stderr
    assert "SKIPPED" in run.stdout and "uv lock --check" in run.stdout, run.stdout


def test_lock_check_answers_the_drift_question_without_the_pinned_interpreter(
    tmp_path: Path,
) -> None:
    """A box with only a newer Python must still get a real verdict on the lock.

    `.python-version` pins 3.12 and downloads are off, so a plain `uv lock --check` there
    fails on interpreter discovery - which is not drift, and must not be reported as drift.
    """
    args = tmp_path / "uv-args.txt"
    body = (
        'echo "$*" >>"$STUB_UV_ARGS"\n'
        'if [[ "$*" == *--python* ]]; then echo "Resolved 52 packages"; exit 0; fi\n'
        "echo 'error: No interpreter found for Python 3.12 in managed installations' >&2\n"
        "exit 2\n"
    )
    env = {**_sandbox_bin(tmp_path, body), "STUB_UV_ARGS": str(args)}
    run = _run_lock_check(env)
    assert run.returncode == 0, f"a missing interpreter is not drift:\n{run.stdout}{run.stderr}"
    lines = args.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2 and "--python" in lines[1], lines


def test_the_pins_are_documented() -> None:
    """The pages a fresh clone follows have to name the interpreter it is about to get."""
    pin = pinned_python()
    assert pin in _markdown_section(README, "## Install"), f"README Install does not say {pin}"
    assert pin in _markdown_section(QUICKSTART, "## 1. Install"), (
        f"docs/quickstart.md §1 does not say {pin}"
    )
    doc = CI_DOC.read_text(encoding="utf-8")
    assert "scripts/ci/lock_check.sh" in doc, "docs/ci.md does not list the lock-drift step"
    assert ".python-version" in doc, "docs/ci.md does not mention the interpreter pin"


# ---------------------------------------------------------------------------------------
# workflow hygiene: per-job timeouts, SHA-pinned actions, and where the retry lives
# ---------------------------------------------------------------------------------------


def _action_pins(path: Path) -> list[tuple[int, str, str, str]]:
    """``(line number, action, ref, trailing comment)`` for every ``uses:`` line in a workflow.

    Read from the raw text, not from the parsed YAML, for two reasons: the trailing comment is
    not data YAML can see, and the parse silently normalises away the difference between
    ``@v4``, ``@v4.4.0`` and ``@11d5960…`` - which is the whole thing being policed here.
    """
    pins: list[tuple[int, str, str, str]] = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if "uses:" not in line or line.lstrip().startswith("#"):
            continue
        if "@" not in line.split("uses:", 1)[1].split("#", 1)[0]:
            continue  # a reusable-workflow call: no action ref to pin
        match = _USES_LINE.match(line)
        assert match is not None, f"{path.name}:{number}: unreadable `uses:` line: {line!r}"
        pins.append((number, match["action"], match["ref"], (match["comment"] or "").strip()))
    assert pins, f"{path.name}: no `uses:` lines at all?"
    return pins


def test_every_action_is_pinned_to_a_full_commit_sha() -> None:
    """No ``uses:`` line may name a branch or a floating major tag.

    ``actions/checkout@v4`` is a pointer upstream can move at any time, and the version that runs
    changes without a diff in this repository.  A commit SHA cannot move, so what was reviewed is
    what runs.
    """
    mutable = [
        f"{path.name}:{line}: {action}@{ref}"
        for path in WORKFLOWS
        for line, action, ref, _ in _action_pins(path)
        if not FULL_SHA.match(ref)
    ]
    assert mutable == [], (
        "these `uses:` lines point at a mutable ref, not a full 40-character commit SHA "
        "(docs/ci.md §4.2 is how to bump one):\n  " + "\n  ".join(mutable)
    )


def test_every_pin_says_which_version_it_is() -> None:
    """A bare SHA tells a reviewer nothing, so the release it is has to sit next to it.

    ``# v4.4.0`` is what makes a pin bump reviewable, and what makes ``git log -p`` on a workflow
    readable; a comment that is prose rather than a version does not count.
    """
    missing = [
        f"{path.name}:{line}: {action}@{ref[:12]}… comment={comment!r}"
        for path in WORKFLOWS
        for line, action, ref, comment in _action_pins(path)
        if not re.fullmatch(r"v?\d+(\.\d+)*", comment)
    ]
    assert missing == [], (
        "every pinned `uses:` line needs its version as a trailing comment "
        "(`uses: actions/checkout@<sha>  # v4.4.0`):\n  " + "\n  ".join(missing)
    )


def test_the_retry_is_in_the_script_and_not_in_the_yaml() -> None:
    """Retrying belongs to the step that can actually fail, which is the install inside the script.

    A YAML-level retry step re-runs the whole job for one dropped download, cannot tell a flake
    from a broken lock file, and only exists on a hosted runner - so local, ``act`` and CI would
    behave differently.  ``scripts/ci/uv_env.sh`` is where it lives; these words in a workflow
    file mean somebody moved it back.
    """
    for path in WORKFLOWS:
        text = path.read_text(encoding="utf-8")
        assert "retry" not in text.lower(), (
            f"{path.name} mentions a retry: the install retry lives in scripts/ci/uv_env.sh "
            "(UV_SYNC_ATTEMPTS), so local/act/CI behave identically"
        )
    script = UV_ENV_SCRIPT.read_text(encoding="utf-8")
    assert "UV_SYNC_ATTEMPTS" in script and "uv_retry" in script, (
        "scripts/ci/uv_env.sh no longer retries the install: an index flake is a red X again"
    )


def _uv_sandbox(tmp_path: Path, body: str, **extra_env: str) -> dict[str, str]:
    """A PATH holding only a stub ``uv``, for running the install decision for real.

    Same trick as :func:`_sandbox_bin`: the interesting states - "the first attempt failed, the
    second one did not" - cannot be conjured from a real uv on demand, and the real one would
    answer for this tree rather than for the retry logic.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    located = shutil.which("dirname")  # every scripts/ci/*.sh needs it for its ROOT= line
    assert located is not None
    if not (bin_dir / "dirname").exists():
        (bin_dir / "dirname").symlink_to(located)
    stub = bin_dir / "uv"
    bash = shutil.which("bash")
    assert bash is not None
    stub.write_text(f"#!{bash}\n" + body, encoding="utf-8")
    stub.chmod(0o755)
    return {**os.environ, "PATH": str(bin_dir), "UV_SYNC_RETRY_DELAY": "0", **extra_env}


def _ensure_venv(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """``ensure_venv 1`` (always install) with the stub on PATH, in this tree."""
    bash = shutil.which("bash")
    assert bash
    return subprocess.run(
        [bash, "-c", '. "$1"; ensure_venv 1', "sink", str(UV_ENV_SCRIPT)],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_a_flaky_install_retries_and_says_which_attempt_worked(tmp_path: Path) -> None:
    """The acceptance check: first ``uv sync`` fails, and the log says the second one ran.

    So "the install flaked" stops being a reason to re-run a job: the job re-runs the install by
    itself, and the attempt line in the log is the evidence it did.
    """
    calls = tmp_path / "uv-calls.log"
    body = (
        'echo "uv $*" >>"$STUB_UV_CALLS"\n'
        'if [[ "$1" == sync ]]; then\n'
        '  if [[ ! -e "$STUB_UV_MARK" ]]; then\n'
        '    : >"$STUB_UV_MARK"\n'
        '    echo "error: Failed to fetch: files.pythonhosted.org (connection reset by peer)" >&2\n'
        "    exit 1\n"
        "  fi\n"
        '  echo "Resolved 52 packages in 1.1s"\n'
        "  exit 0\n"
        "fi\n"
        "exit 0\n"
    )
    env = {
        **_uv_sandbox(tmp_path, body),
        "STUB_UV_CALLS": str(calls),
        "STUB_UV_MARK": str(tmp_path / "seen"),
    }
    run = _ensure_venv(env)
    output = run.stdout + run.stderr
    assert run.returncode == 0, output
    assert calls.read_text(encoding="utf-8").count("uv sync --frozen") == 2, (
        f"the install should have been tried twice:\n{output}"
    )
    assert "attempt 1 of 3" in output and "attempt 2 of 3" in output, output
    assert "OK on attempt 2" in output, output


def test_a_failure_that_is_not_a_flake_gives_up_after_the_declared_attempts(tmp_path: Path) -> None:
    """Three attempts, then red - a broken tree is a red X, just a slightly slower one."""
    calls = tmp_path / "uv-calls.log"
    body = (
        'echo "uv $*" >>"$STUB_UV_CALLS"\n'
        'echo "error: the build backend exited with a signal" >&2\n'
        "exit 1\n"
    )
    env = {**_uv_sandbox(tmp_path, body), "STUB_UV_CALLS": str(calls)}
    run = _ensure_venv(env)
    output = run.stdout + run.stderr
    assert run.returncode != 0, f"a permanently failing install must be red:\n{output}"
    assert calls.read_text(encoding="utf-8").count("uv sync --frozen") == 3, output
    assert "attempt 3 of 3" in output, output
    assert "not a flake" in output, output


def test_a_deterministic_refusal_is_not_retried(tmp_path: Path) -> None:
    """No interpreter at the pinned version, or a stale lock: retrying cannot fix either.

    Both are refusals this repo can name, and both already have a message that says what to do -
    so burning three attempts and a backoff on them is just a slower version of the same red X.
    """
    calls = tmp_path / "uv-calls.log"
    for message, needle in (
        ("No interpreter found for Python 3.12 in managed installations", "uv python install"),
        (
            "The lockfile at `uv.lock` needs to be updated, but `--check` was provided",
            "needs to be updated",
        ),
    ):
        calls.unlink(missing_ok=True)
        body = f'echo "uv $*" >>"$STUB_UV_CALLS"\necho "error: {message}" >&2\nexit 2\n'
        env = {**_uv_sandbox(tmp_path, body), "STUB_UV_CALLS": str(calls)}
        run = _ensure_venv(env)
        output = run.stdout + run.stderr
        assert run.returncode != 0, output
        assert calls.read_text(encoding="utf-8").count("uv sync --frozen") == 1, (
            f"{message!r} is not a flake, so it must not be retried:\n{output}"
        )
        assert "not a retryable failure" in output, output
        assert needle in output, output


def test_the_attempt_count_is_a_knob(tmp_path: Path) -> None:
    """``UV_SYNC_ATTEMPTS=1`` makes the install strict again, for one command."""
    calls = tmp_path / "uv-calls.log"
    body = 'echo "uv $*" >>"$STUB_UV_CALLS"\necho "error: no" >&2\nexit 1\n'
    env = {**_uv_sandbox(tmp_path, body, UV_SYNC_ATTEMPTS="1"), "STUB_UV_CALLS": str(calls)}
    run = _ensure_venv(env)
    assert run.returncode != 0, run.stdout + run.stderr
    assert calls.read_text(encoding="utf-8").count("uv sync --frozen") == 1, run.stdout
    assert "attempt 1 of 1" in run.stdout + run.stderr


def test_every_job_declares_a_timeout_minutes() -> None:
    """A job with no ``timeout-minutes`` inherits 6 h, which is not a limit anyone chose."""
    missing = [
        f"{path.name}: job {job_id!r} has no timeout-minutes"
        for path in WORKFLOWS
        for job_id in _workflow(path)["jobs"]
        if "timeout-minutes" not in _workflow(path)["jobs"][job_id]
    ]
    assert missing == [], (
        "every job must declare timeout-minutes, so a hang is a red X and not a burnt runner "
        "(docs/ci.md §4.3):\n  " + "\n  ".join(missing)
    )


def test_every_timeout_is_the_documented_number_and_a_sane_one() -> None:
    """The value has to be an integer, inside the platform's own ceiling, and the one we chose."""
    for path in WORKFLOWS:
        expected = EXPECTED_TIMEOUTS.get(path.name)
        assert expected is not None, (
            f"{path.name} is new: add its per-job timeout-minutes to EXPECTED_TIMEOUTS "
            "(and to the table in docs/ci.md §4.3)"
        )
        for job_id, job in _workflow(path)["jobs"].items():
            value = job.get("timeout-minutes")
            assert value is not None, (
                f"{path.name} job {job_id!r} has no timeout-minutes - see "
                ":func:`test_every_job_declares_a_timeout_minutes`"
            )
            assert isinstance(value, int) and not isinstance(value, bool), (
                f"{path.name} job {job_id!r}: timeout-minutes must be a plain integer, got {value!r}"
            )
            assert 1 <= value <= MAX_TIMEOUT_MINUTES, (
                f"{path.name} job {job_id!r}: timeout-minutes {value} is outside 1.."
                f"{MAX_TIMEOUT_MINUTES}; GitHub caps a job at 360 min anyway"
            )
            assert job_id in expected, (
                f"{path.name} job {job_id!r} is new: give it a timeout in the workflow, in "
                "EXPECTED_TIMEOUTS here, and in docs/ci.md §4.3"
            )
            assert value == expected[job_id], (
                f"{path.name} job {job_id!r}: timeout-minutes {value}, expected "
                f"{expected[job_id]} - raise it here too if the job really got slower"
            )


def test_the_timeouts_and_pins_are_written_down() -> None:
    """docs/ci.md must carry a row per job timeout and per action pin, SHA included.

    A number that exists only in a YAML header comment is a number nobody finds, and a pin table
    that has quietly fallen behind the workflows is worse than none.
    """
    doc = CI_DOC.read_text(encoding="utf-8")
    lines = doc.splitlines()

    for path in WORKFLOWS:
        for job_id, job in _workflow(path)["jobs"].items():
            value = str(job.get("timeout-minutes"))
            rows = [ln for ln in lines if f"`{job_id}`" in ln and value in ln]
            assert rows, f"docs/ci.md has no line naming job `{job_id}` and its timeout {value}"

    for path in WORKFLOWS:
        for _, action, ref, comment in _action_pins(path):
            rows = [ln for ln in lines if action in ln and comment in ln]
            assert rows, f"docs/ci.md does not list {action} {comment} in its pin table"
            assert ref in doc, f"docs/ci.md does not record the SHA {action}@{ref}"


# ---------------------------------------------------------------------------------------
# the workflow: triggers, explicit actions, artifacts, and no logic
# ---------------------------------------------------------------------------------------


def test_workflow_triggers_on_push_and_pull_request() -> None:
    """Both commit workflows - coverage and benchmarks - run on every commit."""
    assert WORKFLOWS, "no workflows at all"
    for path in COMMIT_WORKFLOWS:
        triggers = _workflow(path).get("on") or _workflow(path).get(
            True
        )  # YAML 1.1 reads `on` as True
        assert "push" in triggers and "pull_request" in triggers, (path, triggers)
        # ... on every branch, not only the default one: that is what "after every commit" means.
        assert triggers["push"], (
            f"{path.name}: a bare `push:` with no branches filter still works, but keep it explicit"
        )
    # A workflow that triggers on nothing is dead weight, whatever it is for (release.yml is
    # triggered by a tag: see tests/test_release_flow.py for its triggers).
    for path in WORKFLOWS:
        assert _workflow(path).get("on") or _workflow(path).get(True), f"{path.name}: no triggers"


def test_workflow_uses_explicit_pinned_actions_for_checkout_and_python() -> None:
    """The toolchain comes from named actions, and each one is pinned by commit (see §4.2 rules).

    What this half pins is *which action* installs the interpreter and the checkout - no ad-hoc
    apt/deadsnakes - and that the ref is a commit, not a moving tag; the SHA format itself is
    :func:`test_every_action_is_pinned_to_a_full_commit_sha`.
    """
    for path in WORKFLOWS:
        uses = [
            str(step.get("uses", ""))
            for job in _workflow(path)["jobs"].values()
            for step in job.get("steps", [])
        ]
        assert any(u.startswith("actions/checkout@") for u in uses), (path, uses)
        assert any(u.startswith("actions/setup-python@") for u in uses), (path, uses)
        assert all("@" in u for u in uses if u), (path, uses)
        assert all(FULL_SHA.match(ref) for _, _, ref, _ in _action_pins(path)), (
            f"{path.name}: an action is pinned to something that is not a commit SHA"
        )
    for path in WORKFLOWS:
        text = path.read_text(encoding="utf-8")
        for ad_hoc in ("apt-get", "add-apt-repository", "deadsnakes"):
            assert ad_hoc not in text, f"{path.name} installs its own toolchain with {ad_hoc}"


def test_workflow_calls_scripts_instead_of_containing_logic() -> None:
    """Every `run:` step is one call into scripts/ci - nothing else."""
    for path in WORKFLOWS:
        runs = _runs(_workflow(path))
        assert runs, f"{path.name}: no run steps at all?"
        for job_id, command in runs:
            assert not command.startswith("#"), command
            assert re.fullmatch(r"bash scripts/ci/[a-z_]+\.sh( --[-a-z]+)*", command), (
                f"{path.name} {job_id}: workflow step must be a single scripts/ci call, found {command!r}"
            )


def test_workflow_scripts_exist_and_parse() -> None:
    """Every script a workflow calls is there, executable, and parses.

    :func:`test_workflow_calls_scripts_instead_of_containing_logic` pins the *shape* of a
    ``run:`` step; this pins what it points at.  Without it, renaming or deleting one script
    under ``scripts/ci`` leaves every workflow looking valid - ``run_all.sh --list`` and
    ``act --dryrun`` both resolve jobs without executing steps, so the break only surfaces
    mid-job on whoever's runner got that far.  The whole epic rule is that the workflow files
    are thin pointers into ``scripts/``; a pointer to nothing is the failure mode.
    """
    named: set[str] = set()
    for path in WORKFLOWS:
        for _, command in _runs(_workflow(path)):
            verb, _, target = command.partition(" ")
            assert verb == "bash", (
                f"{path.name}: step does not start with `bash <script>: {command!r}"
            )
            named.add(target.split(" ")[0])
    assert named, "no run steps in any workflow?"
    assert all(n.startswith("scripts/ci/") for n in named), named

    for rel in sorted(named):
        script = REPO / rel
        assert script.is_file(), f"a workflow calls {rel}, which does not exist"
        assert script.stat().st_mode & 0o111, f"{rel} is not executable"
        assert script.read_text(encoding="utf-8").startswith("#!/"), f"{rel} has no shebang"
        parsed = subprocess.run(
            ["bash", "-n", str(script)], capture_output=True, text=True, check=False
        )
        assert parsed.returncode == 0, f"{rel} does not parse: {parsed.stderr.strip()}"


def test_ci_workflow_checks_the_optimiser_end_to_end() -> None:
    """The plan check is a CI step, not only a test (``mini-lu3.6``).

    ``tests/test_report_cli.py`` calls ``minirew.cli.main`` in-process; the step runs the
    console script over the fake backend and finishes with ``minirew report --check``, so CI
    proves all four artefacts exist and validate on every push, without hardware.

    It also plans the vendored REW exports (``mini-lu3.9``), so the same proof runs against a
    real measured room and not only the synthetic one the fake backend plays.
    """
    runs = [command for _, command in _runs(_workflow())]
    assert "bash scripts/ci/optimize_check.sh" in runs, runs
    script = REPO / "scripts" / "ci" / "optimize_check.sh"
    assert script.is_file(), "the workflow names a script that does not exist"
    text = script.read_text(encoding="utf-8")
    for step in ("measure", "optimize", "report --check"):
        assert step in text, f"optimize_check.sh no longer runs: {step}"
    assert "--from-rew" in text, "the check no longer plans the vendored REW exports"
    assert "fake" in text, "the check must not need audio hardware"


def test_ci_workflow_checks_the_headless_cli() -> None:
    """The remote CLI is a CI step, not only a test (``mini-pep.6``).

    ``tests/test_cli_remote.py`` proves the contract in-process against a real socket; this
    step runs the **installed console script** against a **separate server process** and
    branches on exit codes, which is what an operator's shell script does.  Neither needs a
    sound card, so neither can be skipped by a runner without one.
    """
    runs = [command for _, command in _runs(_workflow())]
    assert any("scripts/ci/headless_check.sh" in command for command in runs), runs
    wrapper = REPO / "scripts" / "ci" / "headless_check.sh"
    smoke = REPO / "scripts" / "ci" / "headless_cli_smoke.py"
    assert wrapper.is_file() and smoke.is_file(), "the workflow names a script that does not exist"
    text = smoke.read_text(encoding="utf-8")
    for step in ("measure", "quality-checks", "fetch", "optimize", "verify", "audio probe"):
        assert step in text, f"headless_cli_smoke.py no longer checks: {step}"
    for refusal in ("cannot reach", "session_not_running"):
        assert refusal in text, f"the smoke no longer pins the refusal: {refusal}"
    assert "fake" in text, "the check must not need audio hardware"
    assert (REPO / "docs" / "cli.md").is_file(), "the remote CLI is undocumented"


def test_ci_workflow_is_the_coverage_job() -> None:
    workflow = _workflow()
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "scripts/ci/test.sh" in text
    assert any("coverage" in str(job.get("name", "")).lower() for job in workflow["jobs"].values())


def test_benchmark_workflow_is_the_benchmark_job() -> None:
    """The benchmark job lives in its own workflow and is one call into scripts/ci."""
    assert BENCH_WORKFLOW.is_file(), "missing .github/workflows/benchmark.yml"
    workflow = _workflow(BENCH_WORKFLOW)
    jobs = workflow["jobs"]
    bench_jobs = [j for j in jobs.values() if "benchmark" in str(j.get("name", "")).lower()]
    assert bench_jobs, f"no benchmark-named job in {BENCH_WORKFLOW.name}"
    runs = [command for _, command in _runs(workflow)]
    assert "bash scripts/ci/bench.sh --compare" in runs, runs
    # It gates on the committed baseline and hands the raw numbers to an artifact.
    text = BENCH_WORKFLOW.read_text(encoding="utf-8")
    assert "benchmarks/baseline.json" in text, "the workflow must name the committed baseline"
    artifacts = [
        step
        for step in (s for job in jobs.values() for s in job.get("steps", []))
        if str(step.get("uses", "")).startswith("actions/upload-artifact")
    ]
    assert artifacts, "the benchmark report must be uploaded as an artifact"
    assert any(
        "benchmarks/last.json" in str(a.get("with", {}).get("path", "")) for a in artifacts
    ), artifacts


def test_workflow_uploads_coverage_and_gates_codecov() -> None:
    """`coverage.xml` is the record; a Codecov upload is allowed only if it is credentialed.

    Codecov was dropped from this repo's CI (the token was never set on a fork, so the step was a
    permanent skip - a step that can never run is not a gate). What the guard keeps is the part that
    was load-bearing: the XML has to be uploaded as an artifact, and if a Codecov step ever comes
    back it must be conditional on `secrets.CODECOV_TOKEN`, because an uncredentialed upload from a
    fork is noise at best and a leak of build metadata at worst.
    """
    steps = [step for job in _workflow()["jobs"].values() for step in job.get("steps", [])]
    artifact = [s for s in steps if str(s.get("uses", "")).startswith("actions/upload-artifact")]
    assert artifact, "coverage.xml must be uploaded as a build artifact"
    assert any("coverage.xml" in str(s.get("with", {}).get("path", "")) for s in artifact)

    codecov = [s for s in steps if "codecov" in str(s.get("uses", ""))]
    for step in codecov:
        assert "secrets.CODECOV_TOKEN" in str(step.get("with", {}))
        assert "secrets.CODECOV_TOKEN" in str(step.get("if", "")), "Codecov must be conditional"

    # The floor is the script's business; an env override here would hide it from the guard.
    workflow = _workflow()
    envs = [workflow.get("env") or {}] + [job.get("env") or {} for job in workflow["jobs"].values()]
    assert all("COV_FAIL_UNDER" not in env for env in envs), envs


# ---------------------------------------------------------------------------------------
# the dependency audit (`mini-hv3.4`): its own workflow, a gate that bites, exceptions that expire
# ---------------------------------------------------------------------------------------

#: The `run:` steps of the two jobs the audit job joins, in order and complete.  Pinned exactly,
#: because "an audit job alongside the coverage and benchmark jobs" is only worth asserting if
#: "alongside" cannot quietly become "instead of" - which is what would happen if the audit
#: workflow grew a coverage step and the old job were deleted as a duplicate.
#:
#: The two report steps (`mini-hv3.9`) are pinned here too, in position: each is the step that
#: turns that job's own numbers into something a reviewer can read on the pull request, so
#: "the report step" cannot quietly become the only step, nor be dropped as redundant with the
#: gate it reports on.
COVERAGE_JOB_RUNS = [
    "bash scripts/ci/test.sh --no-lint",
    "bash scripts/ci/coverage_report.sh",
    "bash scripts/ci/optimize_check.sh",
    "bash scripts/ci/jsdom_install.sh",
    "bash scripts/ci/web_check.sh",
    "bash scripts/ci/headless_check.sh",
    "bash scripts/ci/quickstart_check.sh",
]
BENCHMARK_JOB_RUNS = [
    "bash scripts/ci/bench.sh --compare",
    "bash scripts/ci/bench_report.sh",
]

#: The planted reports under tests/ci_fixtures/audit/.  The ids in them are fake (GHSA-0000-...)
#: so a fixture can never be mistaken for a live advisory.
AUDIT_CLEAN = AUDIT_FIXTURES / "clean.json"
AUDIT_HIGH = AUDIT_FIXTURES / "advisory-high.json"
AUDIT_NO_SEVERITY = AUDIT_FIXTURES / "advisory-no-severity.json"
AUDIT_HIGH_ID = "GHSA-0000-0000-0001"


def _bash(
    script: Path,
    *args: str,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a scripts/ci entry point for real, in this tree."""
    bash = shutil.which("bash")
    assert bash is not None
    return subprocess.run(
        [bash, str(script), *args],
        cwd=str(cwd or REPO),
        env=dict(env or os.environ),
        capture_output=True,
        text=True,
        check=False,
    )


def _audit(
    *args: str, tmp_path: Path, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """`scripts/ci/audit.sh` with its artefacts redirected into `tmp_path`.

    Every audit test replays a planted report (`--report`) with `--severity off`, so the answer
    is about the verdict logic and not about what osv.dev happened to say about the world today.
    """
    return _bash(
        AUDIT_SCRIPT,
        "--severity",
        "off",
        "--raw",
        str(tmp_path / "audit-raw.json"),
        "--json",
        str(tmp_path / "audit-report.json"),
        *args,
        env=env,
    )


def _ignore_file(tmp_path: Path, body: str) -> Path:
    """An exception file, written fresh: expiry dates have to be relative to today."""
    path = tmp_path / "audit-ignore.toml"
    path.write_text(body, encoding="utf-8")
    return path


def _verdict(tmp_path: Path) -> dict:
    return json.loads((tmp_path / "audit-report.json").read_text(encoding="utf-8"))


def _days(days: int) -> str:
    """An ISO date `days` from today, for the expiry dates the tests plant."""
    return (dt.date.today() + dt.timedelta(days=days)).isoformat()


# ---------------------------------------------------------------------------------------
# the dependency audit: a workflow of its own, next to the two that were already there
# ---------------------------------------------------------------------------------------


def _jobs(path: Path) -> dict:
    return _workflow(path)["jobs"]


def test_security_workflow_is_one_audit_job_and_nothing_else() -> None:
    """One job, named for the audit, holding the audit and no other job's work."""
    assert SECURITY_WORKFLOW.is_file(), (
        "missing .github/workflows/security.yml: the audit has no job to run in"
    )
    jobs = _jobs(SECURITY_WORKFLOW)
    assert list(jobs) == ["audit"], (
        f"security.yml was meant to carry exactly the audit job, it carries {sorted(jobs)}"
    )
    assert "audit" in str(jobs["audit"].get("name", "")).lower(), (
        "the job's name is what a reviewer reads next to the commit: say what it is"
    )
    runs = [command for _, command in _runs(_workflow(SECURITY_WORKFLOW))]
    assert runs == ["bash scripts/ci/audit.sh"], (
        f"the audit job is one call into scripts/ci, like every other job: {runs}"
    )


def test_security_workflow_runs_on_every_commit_and_on_a_weekly_schedule() -> None:
    """`push` + `pull_request` for the bump, `schedule` for the advisory published afterwards.

    The schedule is the half that cannot be covered by a commit trigger: an advisory against a
    version already in `uv.lock` arrives on a tree that has not moved, and without a scheduled
    re-audit the only way to notice is somebody running `make audit` by hand.
    """
    triggers = _workflow(SECURITY_WORKFLOW).get("on") or _workflow(SECURITY_WORKFLOW).get(True)
    assert {"push", "pull_request"} <= set(triggers), triggers
    assert triggers["push"], "keep the branch filter explicit: every branch, not only the default"
    schedule = triggers.get("schedule") or []
    crons = [str(row.get("cron", "")) for row in schedule]
    assert crons, "security.yml has no schedule: an advisory published after the commit is missed"
    weekly = [c for c in crons if len(c.split()) == 5 and c.split()[4] != "*"]
    assert weekly, (
        f"a cron must name a day of the week to be weekly (5 fields, 5th not '*'): {crons}"
    )


def test_security_job_has_not_replaced_the_coverage_or_benchmark_job() -> None:
    """The ticket's "alongside, not replacing", checked step for step.

    A new workflow is where a duplicated coverage step would go, followed by a well-intentioned
    deletion of the original; the coverage job's steps and the benchmark job's one step are
    therefore pinned in full, in order, in the files they have always lived in.
    """
    coverage_runs = [command for job, command in _runs(_workflow()) if job == "test"]
    assert coverage_runs == COVERAGE_JOB_RUNS, coverage_runs
    bench_runs = [command for _, command in _runs(_workflow(BENCH_WORKFLOW))]
    assert bench_runs == BENCHMARK_JOB_RUNS, bench_runs

    audit_runs = [command for _, command in _runs(_workflow(SECURITY_WORKFLOW))]
    forbidden = ("test.sh", "bench.sh", "lint.sh", "cov")
    assert all(not any(name in command for name in forbidden) for command in audit_runs), (
        f"the audit job is duplicating another job's work: {audit_runs}"
    )


def test_security_workflow_uploads_the_raw_report_and_the_verdict() -> None:
    """The artifact is what makes a verdict re-runnable after the run, so it has to be uploaded.

    `if: always()` because the run worth reading is the red one; the raw pip-audit output
    alongside the verdict because the verdict is an interpretation and sometimes you want the
    thing it interpreted.
    """
    steps = [step for job in _jobs(SECURITY_WORKFLOW).values() for step in job.get("steps", [])]
    uploads = [s for s in steps if str(s.get("uses", "")).startswith("actions/upload-artifact")]
    assert uploads, "the audit report must be uploaded as an artifact"
    paths = " ".join(str(s.get("with", {}).get("path", "")) for s in uploads)
    assert "audit-report.json" in paths, paths
    assert "audit-raw.json" in paths, paths
    assert any(str(s.get("if", "")) == "always()" for s in uploads), (
        "upload the report even when the audit failed: that is the run somebody will read"
    )


def test_audit_is_documented_as_a_make_target_and_a_documented_step() -> None:
    """`make audit` is the job, and docs/ci.md says so (the rule every job here obeys)."""
    make = MAKEFILE.read_text(encoding="utf-8")
    assert "bash scripts/ci/audit.sh" in make, "no Makefile target runs scripts/ci/audit.sh"
    assert re.search(r"^audit:.*\n\tbash scripts/ci/audit\.sh$", make, re.MULTILINE), (
        "the Makefile needs an `audit:` target whose recipe is the script, like every other target"
    )
    assert "make audit" in CI_DOC.read_text(encoding="utf-8"), (
        "docs/ci.md must name `make audit`, the way it names `make bench` and `make lock-check`"
    )


def test_exception_file_is_committed_and_carries_only_live_exceptions() -> None:
    """The committed exception file is reviewable and, right now, honest about being empty.

    `.ci/` is gitignored, so the exception file has to be deliberately un-ignored; an exception
    list nobody can `git log` is not one.  Every entry that is there must carry a reason and a
    date that has not passed - the same rules the script enforces at run time, checked here so a
    committed-but-expired file is a test failure and not a surprise in the middle of a release.
    """
    assert AUDIT_IGNORE_FILE.is_file(), (
        f"{AUDIT_IGNORE_FILE.relative_to(REPO)} is gone: the audit has no exception file to read"
    )
    ignore = {
        line.strip()
        for line in GITIGNORE.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    }
    assert f"!{AUDIT_IGNORE_FILE.relative_to(REPO)}" in ignore, (
        f"{AUDIT_IGNORE_FILE.relative_to(REPO)} is inside the ignored .ci/ directory: an "
        "exception file nobody can review is not an exception file"
    )

    parsed = tomllib.loads(AUDIT_IGNORE_FILE.read_text(encoding="utf-8"))
    today = dt.date.today()
    for index, entry in enumerate(parsed.get("exception") or [], start=1):
        reason = " ".join(str(entry.get("reason") or "").split())
        assert str(entry.get("id") or "").strip(), f"exception #{index}: no id"
        assert len(reason) >= 20, f"exception #{index}: stub reason {reason!r}"
        expires = entry.get("expires")
        assert isinstance(expires, dt.date), f"exception #{index}: no ISO `expires` date"
        assert expires >= today, (
            f"exception #{index} on {entry['id']} expired {expires}: delete it or give the "
            f"reason a new date - the audit refuses it either way: {reason!r}"
        )


# ---------------------------------------------------------------------------------------
# the audit bites: planted reports, run through the real script
# ---------------------------------------------------------------------------------------


def test_audit_passes_a_clean_report_and_writes_both_artefacts(tmp_path: Path) -> None:
    """The acceptance check: it runs, prints the table, writes the report artifact, exits 0."""
    run = _audit("--report", str(AUDIT_CLEAN), tmp_path=tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert "AUDIT: OK" in run.stdout, run.stdout
    assert "advisories" in run.stdout, "no per-advisory table in the job log"
    assert (tmp_path / "audit-raw.json").is_file(), "the raw report must be kept as an artifact"
    verdict = _verdict(tmp_path)
    assert verdict["ok"] is True, verdict
    assert verdict["counts"]["advisories"] == 0, verdict


def test_audit_refuses_a_high_advisory_with_no_exception(tmp_path: Path) -> None:
    """The other half of the acceptance: a planted high advisory makes it exit non-zero."""
    run = _audit("--report", str(AUDIT_HIGH), tmp_path=tmp_path)
    assert run.returncode != 0, f"a high advisory must be red:\n{run.stdout}"
    assert AUDIT_HIGH_ID in run.stdout, run.stdout
    assert "FAILING" in run.stdout and "high" in run.stdout, run.stdout
    assert _verdict(tmp_path)["counts"]["failing"] == 1, _verdict(tmp_path)


def test_audit_accepts_an_exception_with_a_reason_and_a_date(tmp_path: Path) -> None:
    ignore = _ignore_file(
        tmp_path,
        f'[[exception]]\nid = "{AUDIT_HIGH_ID}"\npackage = "example-dsp"\n'
        'reason = "the fixed version needs a major bump; tracker has the work"\n'
        f'expires = "{_days(30)}"\n',
    )
    run = _audit("--report", str(AUDIT_HIGH), "--ignore", str(ignore), tmp_path=tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert "AUDIT: OK" in run.stdout and "1 ignored" in run.stdout, run.stdout


def test_audit_refuses_an_expired_exception_and_prints_the_reason(tmp_path: Path) -> None:
    """The mute button cannot be left on: an expired exception is a failure, with its reason."""
    reason = "the upstream fix was a major bump we had not taken yet"
    ignore = _ignore_file(
        tmp_path,
        f'[[exception]]\nid = "{AUDIT_HIGH_ID}"\nreason = "{reason}"\nexpires = "{_days(-1)}"\n',
    )
    run = _audit("--report", str(AUDIT_HIGH), "--ignore", str(ignore), tmp_path=tmp_path)
    assert run.returncode != 0, f"an expired exception must be red:\n{run.stdout}"
    assert "EXPIRED" in run.stdout, run.stdout
    assert reason in run.stdout, f"the failure has to print the reason on file: {run.stdout}"


def test_audit_refuses_an_exception_that_matches_nothing(tmp_path: Path) -> None:
    """An exception watching nothing is dead weight that reads as cover - so it fails."""
    reason = "fixed upstream three releases ago; nobody came back to delete this line"
    ignore = _ignore_file(
        tmp_path,
        '[[exception]]\nid = "GHSA-0000-0000-7777"\n'
        f'reason = "{reason}"\nexpires = "{_days(60)}"\n',
    )
    run = _audit("--report", str(AUDIT_HIGH), "--ignore", str(ignore), tmp_path=tmp_path)
    assert run.returncode != 0, f"an unused exception must be red:\n{run.stdout}"
    assert "UNUSED" in run.stdout, run.stdout
    assert reason in run.stdout, run.stdout
    assert _verdict(tmp_path)["counts"]["unused_exceptions"] == 1, _verdict(tmp_path)


def test_audit_refuses_an_exception_without_a_real_reason(tmp_path: Path) -> None:
    """`reason = "will fix"` is the shrug the field exists to prevent."""
    ignore = _ignore_file(
        tmp_path,
        f'[[exception]]\nid = "{AUDIT_HIGH_ID}"\nreason = "will fix"\nexpires = "{_days(30)}"\n',
    )
    run = _audit("--report", str(AUDIT_HIGH), "--ignore", str(ignore), tmp_path=tmp_path)
    assert run.returncode != 0, f"a stub reason must be red:\n{run.stdout}"
    assert "reason" in run.stdout and "chars" in run.stdout, run.stdout
    # ... and a refused exception covers nothing: the advisory is still failing on its own.
    assert _verdict(tmp_path)["counts"]["failing"] == 1, _verdict(tmp_path)


def test_audit_refuses_an_advisory_whose_severity_could_not_be_read(tmp_path: Path) -> None:
    """ "No rating available" is not "not dangerous", so it is triaged like the worst case."""
    run = _audit("--report", str(AUDIT_NO_SEVERITY), tmp_path=tmp_path)
    assert run.returncode != 0, run.stdout
    assert "unknown" in run.stdout and "FAILING" in run.stdout, run.stdout


def test_audit_appends_its_table_to_the_github_step_summary(tmp_path: Path) -> None:
    """The step summary is the only version of the table most people will ever read."""
    summary = tmp_path / "step-summary.md"
    run = _audit(
        "--report",
        str(AUDIT_HIGH),
        tmp_path=tmp_path,
        env={**os.environ, "GITHUB_STEP_SUMMARY": str(summary)},
    )
    assert run.returncode != 0
    text = summary.read_text(encoding="utf-8")
    assert AUDIT_HIGH_ID in text and "FAIL" in text, text
    assert "|" in text, f"the step summary wants a markdown table:\n{text}"


def test_audit_reports_a_loud_skip_when_there_is_no_way_to_audit(tmp_path: Path) -> None:
    """A box with neither uv nor pip-audit gets a skip that names what it skipped.

    Same rule as `lock_check.sh` with no uv and `web_check.sh` with no node: the machine that
    cannot answer says so, and the job that can is the one that has to be red.  `--strict` is the
    opt-in for a job that has no excuse for not answering.

    No `--report` here: replaying a saved report needs neither tool, which is the point of it.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in (
        "bash",
        "sh",
        "dirname",
        "mktemp",
        "grep",
        "sed",
        "cat",
        "mkdir",
        "rm",
        "cp",
        "tr",
    ):
        located = shutil.which(tool)
        assert located is not None, f"this test needs `{tool}` on PATH"
        (bin_dir / tool).symlink_to(located)
    env = {**os.environ, "PATH": str(bin_dir)}

    skipped = _audit(tmp_path=tmp_path, env=env)
    assert skipped.returncode == 0, skipped.stdout + skipped.stderr
    assert "SKIPPED" in skipped.stdout, skipped.stdout
    assert "pip-audit" in skipped.stdout, "the skip has to name the tool that is missing"

    strict = _audit("--strict", tmp_path=tmp_path, env=env)
    assert strict.returncode != 0, f"--strict says a missing audit tool is red:\n{strict.stdout}"


def test_audit_on_the_locked_dependencies_is_green(tmp_path: Path) -> None:
    """`bash scripts/ci/audit.sh` on this tree: 0, with the table and the artifact.

    Run for real, against the real lock.  A box that cannot reach the registry gets the reported
    skip (which is exit 0 by design, and asserted as such), so this fails on a *finding* and not
    on a sandbox - the same bargain as `test_lock_check_is_green_on_a_matching_tree`.
    """
    if shutil.which("uv") is None and shutil.which("pip-audit") is None:
        pytest.skip("neither uv nor pip-audit is installed; the skip path has its own test")
    run = _bash(
        AUDIT_SCRIPT,
        "--raw",
        str(tmp_path / "audit-raw.json"),
        "--json",
        str(tmp_path / "audit-report.json"),
    )
    output = run.stdout + run.stderr
    assert run.returncode == 0, output
    assert "AUDIT: OK" in output or "SKIPPED" in output, output
    assert (tmp_path / "audit-report.json").is_file() or "SKIPPED" in output, output


# ---------------------------------------------------------------------------------------
# the render check's jsdom: a committed lock file, and npm ci
# ---------------------------------------------------------------------------------------


def jsdom_locked_version() -> str:
    """What package-lock.json resolves for jsdom - what `npm ci` will install."""
    lock = json.loads(JSDOM_LOCK.read_text(encoding="utf-8"))
    entry = (lock.get("packages") or {}).get("node_modules/jsdom")
    assert isinstance(entry, dict), "package-lock.json has no node_modules/jsdom entry"
    return str(entry.get("version", ""))


def test_jsdom_is_pinned_by_a_committed_manifest_and_lock() -> None:
    """The render check may not change behaviour between two identical commits.

    It used to be `npm install jsdom`, i.e. "today's latest", so the same SHA could render
    against two different libraries - the one part of the test job whose inputs nobody had
    written down.  Now it is a package.json naming one exact version and a lock file recording
    the whole tree, which is the same two-file bargain as pyproject.toml + uv.lock.
    """
    for path in (JSDOM_MANIFEST, JSDOM_LOCK):
        assert path.is_file(), f"{path.name} is gone: the render check is unpinned again"
        assert not _path_is_gitignored(path), f"{path.name} is gitignored - a pin nobody has"

    manifest = json.loads(JSDOM_MANIFEST.read_text(encoding="utf-8"))
    spec = str((manifest.get("dependencies") or {}).get("jsdom", ""))
    assert re.fullmatch(r"\d+\.\d+\.\d+", spec), (
        f"package.json must pin jsdom to one exact version, not {spec!r}"
    )
    assert manifest.get("private") is True, "this manifest is not a package: say so"

    lock = json.loads(JSDOM_LOCK.read_text(encoding="utf-8"))
    assert int(lock.get("lockfileVersion", 0)) >= 3, (
        f"lockfileVersion {lock.get('lockfileVersion')}"
    )
    assert jsdom_locked_version() == spec, (
        f"package.json wants jsdom {spec}, the lock file resolves {jsdom_locked_version()}: "
        "two files, one commit (npm install jsdom@<x> && npm install --package-lock-only)"
    )


def _path_is_gitignored(path: Path) -> bool:
    """Ask git itself - the ignore rules are its business, not a re-implementation here."""
    git = shutil.which("git")
    if git is None:
        return False
    return (
        subprocess.run(
            [git, "check-ignore", "-q", str(path.relative_to(REPO))],
            cwd=str(REPO),
            capture_output=True,
            text=True,
            check=False,
        ).returncode
        == 0
    )


def _code(script_text: str) -> str:
    """A shell script without its comments, so a rule can be about the code and not the prose."""
    return "\n".join(line for line in script_text.splitlines() if not line.lstrip().startswith("#"))


def test_jsdom_install_script_installs_the_lock_and_never_a_moving_name() -> None:
    """`npm ci` against those files, and still best effort - never a silent skip."""
    text = JSDOM_INSTALL_SCRIPT.read_text(encoding="utf-8")
    code = _code(text)
    assert "npm ci" in code, "the install is not `npm ci`: an unpinned resolve is back"
    for needle in ("package-lock.json", "package.json"):
        assert needle in code, f"jsdom_install.sh no longer names {needle} in its code"
    assert "JSDOM_VERSION" not in code, (
        "jsdom is pinned by package.json/package-lock.json now: a JSDOM_VERSION override is the "
        "moving name this ticket removed. Saying so in a comment is fine; assigning it is not."
    )
    assert ":-jsdom}" not in code, "`:-jsdom}` is 'whatever npm resolves today' again"
    assert "npm install --no-save" not in code, "the unpinned install is back"
    # Best effort, loudly: npm missing, install failing and the tree already correct all exit 0,
    # and each of those paths says which half of the console check is being skipped.  `exit 2` is
    # allowed for a bad command line: that is a person typing, not a runner without npm.
    assert "command -v npm" in code, "the no-npm path is gone"
    assert "skipped" in text.lower(), "a skipped render check has to say it was skipped"
    assert not re.search(r"\nexit [13-9]", code), (
        "jsdom_install.sh must never fail the job: no npm and no registry are both fine"
    )


def test_jsdom_install_is_a_no_op_once_the_locked_version_is_installed(tmp_path: Path) -> None:
    """Run twice: the second run must not touch the registry, and must not fail either way.

    With npm and a registry this installs exactly the locked version and the second run says so;
    with no registry the install half reports itself skipped and still exits 0, which is the half
    of the acceptance criterion that keeps a fork with no network green.
    """
    if shutil.which("npm") is None or shutil.which("node") is None:
        pytest.skip("no npm on this box - the render check skips, which is its own pass")
    prefix = tmp_path / "jsdom"
    env = {**os.environ, "JSDOM_PREFIX": str(prefix)}
    first = _bash(JSDOM_INSTALL_SCRIPT, env=env)
    assert first.returncode == 0, first.stdout + first.stderr
    installed = prefix / "node_modules" / "jsdom" / "package.json"
    if not installed.is_file():
        assert "skip" in first.stdout.lower(), (
            f"a failed install has to say the render check is being skipped: {first.stdout}"
        )
        return
    assert json.loads(installed.read_text(encoding="utf-8"))["version"] == jsdom_locked_version(), (
        "npm installed a jsdom that is not the locked one"
    )
    second = _bash(JSDOM_INSTALL_SCRIPT, env=env)
    assert second.returncode == 0, second.stdout + second.stderr
    assert "no-op" in second.stdout, f"the second run should install nothing: {second.stdout}"


def test_ci_workflow_caches_the_jsdom_tree_keyed_on_the_lock_file() -> None:
    """The cache key is the lock file, so the tree changes when - and only when - the pin does.

    Keyed on anything else (`package.json`, the commit SHA) and a cache can outlive the pin it
    was built for, which is the drift this whole half of the ticket is about.
    """
    steps = [step for job in _workflow()["jobs"].values() for step in job.get("steps", [])]
    caches = [s for s in steps if str(s.get("uses", "")).startswith("actions/cache")]
    assert caches, "ci.yml must cache the installed jsdom tree (the install is the job's network)"
    keys = [str((s.get("with") or {}).get("key", "")) for s in caches]
    keyed = [k for k in keys if "package-lock.json" in k and "hashFiles" in k]
    assert keyed, f"no cache key is keyed on package-lock.json: {keys}"
    paths = " ".join(str((s.get("with") or {}).get("path", "")) for s in caches)
    assert "jsdom" in paths, f"the cached path is not the jsdom tree: {paths}"


def test_web_check_still_passes_when_there_is_no_jsdom() -> None:
    """ "no npm on this runner" skips the render half; it does not redden the console check.

    Checked the way the check itself works: the render script exits 3 when there is no DOM, and
    `web_check.sh` treats 3 as a skip and everything else as a result.
    """
    if shutil.which("node") is None:
        pytest.skip("the render check needs node to report that it has no jsdom")
    render = REPO / "scripts/ci/web_render_check.js"
    missing_fixtures = REPO / ".ci" / "definitely-not-a-fixture-directory"
    run = subprocess.run(
        ["node", str(render), str(missing_fixtures)],
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
        env={**os.environ, "JSDOM_PATH": str(REPO / ".ci" / "no-jsdom-here")},
    )
    assert run.returncode == 3, (
        f"no jsdom must be exit 3 (skip), got {run.returncode}: {run.stdout}"
    )
    assert "SKIP" in run.stdout, run.stdout
    web_check = (REPO / "scripts/ci/web_check.sh").read_text(encoding="utf-8")
    assert '"$code" == 3' in web_check, "web_check.sh no longer treats exit 3 as a skip"


# ---------------------------------------------------------------------------------------
# the pull-request report blocks (`mini-hv3.9`): one thin step each, and the token scoped to it
# ---------------------------------------------------------------------------------------

#: The two scripts that put a block on the pull request, and the workflow each one belongs to.
REPORT_STEPS = {
    WORKFLOW: "bash scripts/ci/coverage_report.sh",
    BENCH_WORKFLOW: "bash scripts/ci/bench_report.sh",
}


def _steps(path: Path) -> list[dict]:
    return [step for job in _workflow(path)["jobs"].values() for step in job.get("steps", [])]


def test_each_report_block_is_one_step_in_the_job_it_reports_on() -> None:
    """The report is a step in the job that produced the numbers, called like every other step.

    Not a new job (it would need to re-run pytest or the benchmarks to have anything to say) and
    not logic in the YAML, which is the rule every step in these files obeys.
    """
    for path, command in REPORT_STEPS.items():
        runs = [command for _, command in _runs(_workflow(path))]
        assert command in runs, f"{path.name} does not run {command}: {runs}"
        assert runs.count(command) == 1, f"{path.name} runs {command} more than once: {runs}"


def test_a_report_step_runs_even_when_the_step_above_it_failed() -> None:
    """``if: always()`` is the difference between a report and a reward for passing.

    The run a reviewer needs the diff-coverage number on is the one the coverage floor turned
    red; the run worth the trend block is the one that just blew the 20 % gate.  A report that
    only runs on green is a report of the cases that needed no explaining.
    """
    for path, command in REPORT_STEPS.items():
        steps = _steps(path)
        match = [s for s in steps if str(s.get("run", "")).strip() == command]
        assert match, f"{path.name} has no step running {command}"
        assert str(match[0].get("if", "")) == "always()", (
            f"{path.name}: {command} must run with `if: always()`, got "
            f"{match[0].get('if')!r} - the red run is the one somebody reads"
        )


def test_pull_request_write_is_scoped_to_the_jobs_that_comment() -> None:
    """``pull-requests: write`` is scoped to a job, and only to the two that post a comment.

    The workflow-level default stays ``contents: read``.  A workflow-wide grant is the shape
    that turns one reporting step into every step in every job being able to talk back to the
    pull request, which is exactly the widening this ticket promised not to do.
    """
    for path in WORKFLOWS:
        workflow = _workflow(path)
        top = workflow.get("permissions") or {}
        assert "pull-requests" not in top or str(top["pull-requests"]) != "write", (
            f"{path.name}: pull-requests: write belongs on the job that needs it, not the workflow"
        )
        for job_id, job in workflow["jobs"].items():
            permissions = job.get("permissions") or {}
            if str(permissions.get("pull-requests", "")) != "write":
                continue
            runs = [str(s.get("run", "")).strip() for s in job.get("steps", [])]
            assert any(command in runs for command in REPORT_STEPS.values()), (
                f"{path.name} job {job_id}: pull-requests: write with no report step to use it - "
                "drop the grant or say what else needs it"
            )
            assert str(permissions.get("contents", "")) == "read", (
                f"{path.name} job {job_id}: a job that writes comments still reads contents only"
            )


def test_the_report_blocks_are_documented_and_reachable_from_make() -> None:
    """``make cov`` and ``make bench`` print what the jobs put in the run summary.

    Same rule as every other job in this file: the local target and the CI job are the same code,
    and docs/ci.md is where a newcomer finds out that the block exists at all.
    """
    make = MAKEFILE.read_text(encoding="utf-8")
    assert "bash scripts/ci/coverage_report.sh" in make, (
        "no Makefile target runs the coverage block"
    )
    assert "bash scripts/ci/bench_report.sh" in make, "no Makefile target runs the benchmark block"

    doc = CI_DOC.read_text(encoding="utf-8")
    for needle in (
        "scripts/ci/coverage_report.py",
        "scripts/ci/bench_report.py",
        "diff coverage",
        "benchmarks/history.json",
    ):
        assert needle in doc, f"docs/ci.md never mentions {needle}"


def test_the_reports_machine_readable_verdicts_travel_with_the_artifacts() -> None:
    """The block is the summary; the JSON is the record.  Both have to leave the runner."""
    coverage_steps = _steps(WORKFLOW)
    bench_steps = _steps(BENCH_WORKFLOW)

    def paths(steps: list[dict]) -> str:
        return " ".join(
            str((s.get("with") or {}).get("path", ""))
            for s in steps
            if str(s.get("uses", "")).startswith("actions/upload-artifact")
        )

    assert "coverage-report.json" in paths(coverage_steps), (
        "the coverage step's JSON verdict must be uploaded with coverage.xml"
    )
    bench_paths = paths(bench_steps)
    assert "benchmarks/history.json" in bench_paths, (
        "the history the trend block reads has to survive the run, or the trend is only local"
    )
