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
  :func:`test_workflow_scripts_exist_and_parse`).

The rules themselves live in ``scripts/ci/check_coverage_floor.py`` so the test job can run
them as a step too; this module only asserts that the repository obeys them and that the
guard still bites.
"""

from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
ENTRY_POINT = REPO / "scripts/ci/test.sh"
WORKFLOW = REPO / ".github/workflows/ci.yml"
BENCH_WORKFLOW = REPO / ".github/workflows/benchmark.yml"
WORKFLOWS = sorted((REPO / ".github").glob("workflows/*.yml"))
# The two workflows that gate a commit.  `.github/workflows/release.yml` is deliberately not
# in this list: a release is triggered by a tag, not by a commit, and demanding a
# `pull_request` trigger of the thing that publishes releases would be nonsense. Its own
# contract - tag triggers, explicit actions, and what it may and may not publish - is pinned
# in tests/test_release_flow.py.
COMMIT_WORKFLOWS = [WORKFLOW, BENCH_WORKFLOW]

# The floor the ticket set in stone.  Lowering it needs a `coverage-floor-justify:` comment
# in the same file - that is the whole point of this module, so the value is asserted here
# rather than trusted from the script.
GUARD_FLOOR = 85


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
    for path in WORKFLOWS:
        uses = [
            str(step.get("uses", ""))
            for job in _workflow(path)["jobs"].values()
            for step in job.get("steps", [])
        ]
        assert any(u.startswith("actions/checkout@v4") for u in uses), (path, uses)
        assert any(u.startswith("actions/setup-python@v5") for u in uses), (path, uses)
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
