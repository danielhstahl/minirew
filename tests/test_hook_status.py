"""The after-commit heartbeat: ``.ci/last-run.json`` and ``scripts/ci/hook_status.sh``.

``mini-hv3.7`` makes the after-commit act-mcp run self-installing and, more importantly,
answerable: *was this commit actually checked, on which runner, and with what result?*
The hook leaves a record behind (``scripts/ci/run_all.sh`` writes it, the hook itself writes
a witness when the runner died before it could), and ``scripts/ci/hook_status.sh`` reads
that record plus ``install-hooks.sh --status`` plus the runner ``run_all.sh --list``
resolves, and exits non-zero when any of them says the commit went by unchecked.

Everything here runs against a throwaway repository - the hook's own scripts copied in, two
small workflows named ``ci.yml`` and ``benchmark.yml``, a real ``git init`` and real commits
- because that is the only way to test a post-commit hook: it has to be fired by git.
Nothing here runs this repository's own workflows.

The scenarios, in order: the happy heartbeat; the honesty of the runner it records; a broken
record that must never change the run; then every way ``hook_status.sh`` is supposed to say
no - no hook, no record, a stale record, drift, a local run while act-mcp is answering, a
recorded red run, a run that crashed before recording.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
#: What the hook needs in order to run: the entry points, the logic, the installer.
SCRIPTS = (
    "scripts/ci/run_all.sh",
    "scripts/ci/run_workflows.py",
    "scripts/ci/uv_env.sh",
    "scripts/ci/hook_status.sh",
    "scripts/ci/hook_status.py",
    "scripts/dev/post-commit",
    "scripts/dev/install-hooks.sh",
)
#: Keys that would let the machine running the test leak into the box under test.
LEAKY_ENV = (
    "MINIREW_RUNNER",
    "MINIREW_HEARTBEAT",
    "MINIREW_RUN_BY",
    "ACT_MCP_BIN",
    "ACT_MCP_URL",
    "ACT_BIN",
    "CI_DIR",
    "CI_JOB_TIMEOUT",
    "PYTHONPATH",
    "MACT_HOOK",
    "MACT_HOOK_ASYNC",
    "MACT_WORKFLOW",
)


# ---------------------------------------------------------------------------------------
# a throwaway repository with the hook wired in
# ---------------------------------------------------------------------------------------


def workflow(name: str, jobs: dict[str, str]) -> str:
    """A workflow file: one job per ``{job id: the shell line its single step runs}``."""
    body = "".join(
        f"""  {job_id}:
    name: {job_id} job
    runs-on: ubuntu-latest
    steps:
      - run: |
          {command}
"""
        for job_id, command in jobs.items()
    )
    return f'name: {name}\non:\n  push:\n    branches: ["**"]\njobs:\n{body}'


def box_env(where: Path, **extra: str) -> dict[str, str]:
    """A test-clean environment: this interpreter, this (empty) HOME, no leaked knobs."""
    env = {k: v for k, v in os.environ.items() if k not in LEAKY_ENV}
    env.update(
        {
            "HOME": str(where),
            "PYTHON": sys.executable,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": str(where / "gitconfig"),
            "GIT_PAGER": "cat",
        }
    )
    env.update(extra)
    return env


def git(
    repo: Path, *args: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
        env=env or box_env(repo.parent),
    )


def bash(
    repo: Path, script: str, *args: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """Run one of the box's own scripts, the way the Makefile does."""
    return subprocess.run(
        ["bash", str(repo / script), *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
        env=env or box_env(repo.parent),
    )


def make_box(tmp_path: Path, *, install: bool = True) -> tuple[Path, dict[str, str]]:
    """A committed repo with the hook's scripts, the coverage + benchmark workflows, and git.

    ``install=False`` leaves the hook un-installed, which is the fresh-clone state
    ``hook_status.sh`` is supposed to refuse. The seed commit is made with the hook skipped,
    so every box starts as a clone that has never been checked.
    """
    repo = tmp_path / "box"
    env = box_env(tmp_path)
    for rel in SCRIPTS:
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((REPO / rel).read_bytes())
    (repo / ".github/workflows").mkdir(parents=True, exist_ok=True)
    (repo / ".github/workflows/ci.yml").write_text(
        workflow("CI", {"lint": "echo lint ok", "test": "echo test ok"}), encoding="utf-8"
    )
    (repo / ".github/workflows/benchmark.yml").write_text(
        workflow("Benchmark", {"benchmark": "echo bench ok"}), encoding="utf-8"
    )
    git(repo, "init", "-q", env=env)
    git(repo, "config", "user.email", "hook@example.com", env=env)
    git(repo, "config", "user.name", "Hook Test", env=env)
    git(repo, "add", "-A", env=env)
    git(repo, "commit", "-q", "-m", "seed", env=env)
    assert head(repo, env), "the seed commit did not land"
    if install:
        installed = bash(repo, "scripts/dev/install-hooks.sh", env=env)
        assert installed.returncode == 0, installed.stderr
    return repo, env


def heartbeat(repo: Path) -> dict[str, Any]:
    return json.loads((repo / ".ci/last-run.json").read_text(encoding="utf-8"))


def head(repo: Path, env: dict[str, str]) -> str:
    return git(repo, "rev-parse", "HEAD", env=env).stdout.strip()


def status(repo: Path, env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return bash(repo, "scripts/ci/hook_status.sh", *args, env=env)


def commit(
    repo: Path, env: dict[str, str], message: str = "change", **extra: str
) -> subprocess.CompletedProcess[str]:
    """A real ``git commit``, with the hook firing for real (``MACT_HOOK=0`` opts out)."""
    (repo / "a-file").write_text(f"{message}\n", encoding="utf-8")
    git(repo, "add", "-A", env=env)
    return git(repo, "commit", "-q", "-m", message, env={**env, **extra})


# ---------------------------------------------------------------------------------------
# the heartbeat itself
# ---------------------------------------------------------------------------------------


class TestHeartbeat:
    def test_a_real_commit_records_the_run_for_the_new_head(self, tmp_path: Path) -> None:
        """The ticket's first sentence: one commit, and a valid record for the new HEAD."""
        repo, env = make_box(tmp_path)
        result = commit(repo, env, "the checked commit")
        assert result.returncode == 0, result.stdout + result.stderr
        record = heartbeat(repo)
        assert record["commit"] == head(repo, env)
        assert record["recorded_by"] == "post-commit"
        assert record["result"] == "OK" and record["exit_code"] == 0
        assert record["runner"] == "local"  # this box has no act-mcp, and it says so
        assert record["jobs"], "the record has to carry the per-job results"
        assert {j["status"] for j in record["jobs"]} == {"pass"}
        assert record["started_at"] and record["finished_at"]
        assert record["duration_seconds"] >= 0.0
        assert record["counts"]["pass"] == len(record["jobs"])

    def test_the_hook_still_runs_the_coverage_and_the_benchmark_workflow(
        self, tmp_path: Path
    ) -> None:
        """The workflows the hook is for are still the workflows the hook ran."""
        repo, env = make_box(tmp_path)
        commit(repo, env)
        record = heartbeat(repo)
        assert set(record["workflows"]) == {"ci.yml", "benchmark.yml"}

    def test_a_forced_runner_is_recorded_as_the_runner_it_was(self, tmp_path: Path) -> None:
        """``MINIREW_RUNNER=local`` is recorded honestly, not smoothed over."""
        repo, env = make_box(tmp_path)
        commit(repo, env, "forced", MINIREW_RUNNER="local")
        record = heartbeat(repo)
        assert record["runner"] == "local"
        assert record["requested_runner"] == "local"
        assert "local" in status(repo, env).stdout

    def test_make_ci_records_too_and_says_who_ran_it(self, tmp_path: Path) -> None:
        """No hook needed: ``make ci`` is the same code path and leaves the same record."""
        repo, env = make_box(tmp_path, install=False)
        run = bash(repo, "scripts/ci/run_all.sh", env=env)
        assert run.returncode == 0, run.stdout + run.stderr
        record = heartbeat(repo)
        assert record["recorded_by"] == "run_all"
        assert record["commit"] == head(repo, env)

    def test_a_run_can_be_told_not_to_record(self, tmp_path: Path) -> None:
        repo, env = make_box(tmp_path, install=False)
        assert bash(repo, "scripts/ci/run_all.sh", "--no-record", env=env).returncode == 0
        assert not (repo / ".ci/last-run.json").exists()
        run = bash(repo, "scripts/ci/run_all.sh", env={**env, "MINIREW_HEARTBEAT": "0"})
        assert run.returncode == 0
        assert not (repo / ".ci/last-run.json").exists()

    def test_a_broken_record_never_swallows_the_run(self, tmp_path: Path) -> None:
        """The record is a side effect: a write that cannot happen may not change the run.

        ``.ci/last-run.json`` is made a directory, so the atomic replace fails. The run
        still prints its table, still exits 0, and says out loud that only the record failed.
        """
        repo, env = make_box(tmp_path, install=False)
        (repo / ".ci").mkdir(parents=True, exist_ok=True)
        (repo / ".ci/last-run.json").mkdir()
        run = bash(repo, "scripts/ci/run_all.sh", env=env)
        assert run.returncode == 0, run.stdout + run.stderr
        assert "run_all: OK" in run.stdout, "the verdict still printed"
        assert "could not write last-run.json" in run.stderr

    def test_the_record_is_valid_json_after_a_failing_run_too(self, tmp_path: Path) -> None:
        repo, env = make_box(tmp_path)
        (repo / ".github/workflows/benchmark.yml").write_text(
            workflow("Benchmark", {"benchmark": "echo no; exit 1"}), encoding="utf-8"
        )
        result = commit(repo, env, "red benchmark")
        assert result.returncode == 0, "a post-commit hook cannot fail a commit"
        record = heartbeat(repo)
        assert record["result"] == "FAILED"
        assert record["counts"]["fail"] == 1
        assert record["exit_code"] == 1


# ---------------------------------------------------------------------------------------
# hook_status.sh - "was this commit checked?"
# ---------------------------------------------------------------------------------------


class TestHookStatus:
    def test_green_tree_exits_zero_and_names_head_runner_and_jobs(self, tmp_path: Path) -> None:
        """The acceptance line: one commit, then ``hook_status.sh`` exits 0 and says what it knows."""
        repo, env = make_box(tmp_path)
        commit(repo, env)
        answer = status(repo, env)
        assert answer.returncode == 0, answer.stdout + answer.stderr
        short = head(repo, env)[:12]
        assert short in answer.stdout, "it has to name HEAD"
        assert "local" in answer.stdout, "it has to name the runner"
        assert "pass" in answer.stdout, "it has to name the job results"
        for line in ("hook", "runner", "heartbeat"):
            assert line in answer.stdout

    def test_no_hook_installed_exits_nonzero_with_the_fix(self, tmp_path: Path) -> None:
        repo, env = make_box(tmp_path, install=False)
        answer = status(repo, env)
        assert answer.returncode != 0
        assert "after-commit CI check not installed: make hooks" in answer.stdout

    def test_a_missing_record_is_a_failure_naming_head(self, tmp_path: Path) -> None:
        """A commit the hook skipped is a commit that was not checked - say so."""
        repo, env = make_box(tmp_path)
        commit(repo, env, "unchecked", MACT_HOOK="0")
        answer = status(repo, env)
        assert answer.returncode == 2
        assert head(repo, env)[:12] in answer.stdout
        assert "make hooks" in answer.stdout

    def test_a_stale_record_is_a_failure(self, tmp_path: Path) -> None:
        """Two commits old is not an answer about this one."""
        repo, env = make_box(tmp_path)
        first = head(repo, env)
        commit(repo, env, "checked")
        assert status(repo, env).returncode == 0
        git(repo, "reset", "--soft", first, env=env)  # HEAD moves, nothing re-runs
        answer = status(repo, env)
        assert answer.returncode == 2 and "not HEAD" in answer.stdout

    def test_the_record_after_the_next_commit_is_for_the_next_commit(self, tmp_path: Path) -> None:
        repo, env = make_box(tmp_path)
        commit(repo, env, "one")
        commit(repo, env, "two", MACT_HOOK="0")
        assert status(repo, env).returncode == 2
        commit(repo, env, "three")
        assert status(repo, env).returncode == 0

    def test_hook_drift_is_a_failure_and_reinstalling_clears_it(self, tmp_path: Path) -> None:
        """``make hooks-status`` fails on an installed hook that is older than its source."""
        repo, env = make_box(tmp_path)
        commit(repo, env)
        assert status(repo, env).returncode == 0
        source = repo / "scripts/dev/post-commit"
        source.write_text(source.read_text(encoding="utf-8") + "\n# drifted\n", encoding="utf-8")
        drifted = status(repo, env)
        assert drifted.returncode == 1 and "older than scripts/dev/post-commit" in drifted.stdout
        assert "make hooks" in drifted.stdout
        assert bash(repo, "scripts/dev/install-hooks.sh", env=env).returncode == 0
        assert status(repo, env).returncode == 0

    def test_the_installer_is_idempotent(self, tmp_path: Path) -> None:
        repo, env = make_box(tmp_path)
        for _ in range(3):
            assert bash(repo, "scripts/dev/install-hooks.sh", env=env).returncode == 0
        check = bash(repo, "scripts/dev/install-hooks.sh", "--status", env=env)
        assert check.returncode == 0 and "installed and current" in check.stdout

    def test_the_installer_answers_in_json_too(self, tmp_path: Path) -> None:
        repo, env = make_box(tmp_path)
        proc = bash(repo, "scripts/dev/install-hooks.sh", "--status", "--json", env=env)
        assert proc.returncode == 0
        data = json.loads(proc.stdout)
        assert data["installed"] and data["current"] and data["state"] == "current"
        assert data["source"] == "scripts/dev/post-commit"

    def test_act_mcp_answered_but_the_run_used_local_is_a_failure(self, tmp_path: Path) -> None:
        """The rule this repository exists for, checked after the fact instead of trusted."""
        repo, env = make_box(tmp_path)
        commit(repo, env)
        assert status(repo, env).returncode == 0
        fake = repo / "fake-mact"
        fake.write_text("#!/usr/bin/env bash\necho 'Job lint job succeeded'\n", encoding="utf-8")
        fake.chmod(0o755)
        answer = status(repo, {**env, "ACT_MCP_BIN": str(fake)})
        assert answer.returncode == 3
        assert "act-mcp runner is available" in answer.stdout

    def test_a_recorded_red_run_is_a_failure(self, tmp_path: Path) -> None:
        repo, env = make_box(tmp_path)
        (repo / ".github/workflows/ci.yml").write_text(
            workflow("CI", {"lint": "echo boom; exit 1"}), encoding="utf-8"
        )
        commit(repo, env, "broken")
        answer = status(repo, env)
        assert answer.returncode == 4 and "did not pass" in answer.stdout

    def test_a_run_that_crashed_before_recording_leaves_a_witness(self, tmp_path: Path) -> None:
        """The hook's own fallback: something ran, but it cannot claim what it checked."""
        repo, env = make_box(tmp_path)
        # Stand in for "run_all.sh exited before it could write the record" - a python that
        # will not start, a refusal at start-up. The witness must still name the commit.
        (repo / "scripts/ci/run_all.sh").write_text(
            "#!/usr/bin/env bash\necho 'run_all: I died on the way in' >&2\nexit 2\n",
            encoding="utf-8",
        )
        commit(repo, env, "the runner could not start")
        record = heartbeat(repo)
        assert record["recorded_by"] == "post-commit (fallback)"
        assert record["commit"] == head(repo, env)
        assert record["jobs"] == []
        answer = status(repo, env)
        assert answer.returncode == 2 and "no jobs" in answer.stdout

    def test_not_a_repository_is_its_own_answer(self, tmp_path: Path) -> None:
        repo, env = make_box(tmp_path)
        shutil.rmtree(repo / ".git")
        answer = subprocess.run(
            ["bash", str(repo / "scripts/ci/hook_status.sh"), "--json"],
            cwd=repo,
            capture_output=True,
            text=True,
            check=False,
            env=env,
        )
        assert answer.returncode == 5
        assert "not a git repository" in json.loads(answer.stdout)["problems"][0]

    def test_json_output_carries_the_same_three_answers(self, tmp_path: Path) -> None:
        repo, env = make_box(tmp_path)
        commit(repo, env)
        answer = status(repo, env, "--json")
        assert answer.returncode == 0
        data = json.loads(answer.stdout)
        assert data["head"] == head(repo, env)
        assert data["ok"] is True and data["exit_code"] == 0
        assert set(data["lines"]) == {"hook", "runner", "heartbeat"}
        assert data["hook"]["current"] is True
        assert data["runner"]["name"] == "local"
        assert data["heartbeat"]["recorded_by"] == "post-commit"
        assert data["problems"] == []

    def test_json_output_names_the_problems_and_the_fix(self, tmp_path: Path) -> None:
        repo, env = make_box(tmp_path, install=False)
        data = json.loads(status(repo, env, "--json").stdout)
        assert data["ok"] is False and data["exit_code"] == 1
        assert "after-commit CI check not installed: make hooks" in data["problems"]
        assert data["fix"] == "make hooks"


# ---------------------------------------------------------------------------------------
# the wrapper, the Makefile, the documentation
# ---------------------------------------------------------------------------------------


class TestRepoContract:
    def test_hook_status_sh_is_a_thin_wrapper(self) -> None:
        text = (REPO / "scripts/ci/hook_status.sh").read_text(encoding="utf-8")
        assert "hook_status.py" in text
        assert "--workspace" in text
        assert (REPO / "scripts/ci/hook_status.sh").stat().st_mode & 0o111
        assert (REPO / "scripts/ci/hook_status.py").stat().st_mode & 0o111

    def test_the_scripts_parse(self) -> None:
        for rel in ("scripts/ci/hook_status.sh", "scripts/dev/post-commit"):
            proc = subprocess.run(
                ["bash", "-n", str(REPO / rel)], capture_output=True, text=True, check=False
            )
            assert proc.returncode == 0, f"{rel}: {proc.stderr}"

    def test_makefile_exposes_both_status_targets(self) -> None:
        make = (REPO / "Makefile").read_text(encoding="utf-8")
        assert "hooks: ##" in make
        assert "hooks-status: ##" in make and "ci-status: ##" in make
        assert "bash scripts/ci/hook_status.sh" in make
        assert "hooks-status ci-status" in make, "both targets have to be .PHONY"

    def test_the_status_script_runs_in_this_repository(self, tmp_path: Path) -> None:
        """This repo is a box too - it has to answer the question without crashing."""
        proc = subprocess.run(
            ["bash", str(REPO / "scripts/ci/hook_status.sh"), "--json"],
            cwd=REPO,
            capture_output=True,
            text=True,
            check=False,
            env=box_env(tmp_path),
            timeout=120,
        )
        assert proc.returncode in (0, 1, 2, 3, 4), f"{proc.returncode}: {proc.stderr}"
        data = json.loads(proc.stdout)
        assert set(data["lines"]) == {"hook", "runner", "heartbeat"}
        assert data["head"], "this repository has commits"

    def test_docs_ci_md_documents_the_heartbeat_the_targets_and_the_skip(self) -> None:
        text = (REPO / "docs/ci.md").read_text(encoding="utf-8")
        for needed in (
            "last-run.json",
            "hook_status.sh",
            "make hooks-status",
            "make ci-status",
            "MACT_HOOK=0",
            "make hooks",
            "MINIREW_RUNNER",
        ):
            assert needed in text, f"docs/ci.md does not mention {needed}"

    def test_the_hook_tells_you_how_to_reinstall_itself(self) -> None:
        """Its own output ends with the one command, so a stranger to the clone is not stuck."""
        text = (REPO / "scripts/dev/post-commit").read_text(encoding="utf-8")
        assert "make hooks" in text
        assert "heartbeat" in text

    def test_the_heartbeat_is_gitignored(self) -> None:
        ignored = {line.strip() for line in (REPO / ".gitignore").read_text().splitlines()}
        assert ".ci/*" in ignored or ".ci/" in ignored


def test_the_runner_env_knob_is_read_by_the_runner() -> None:
    """``MINIREW_RUNNER`` is an official knob of ``run_all.sh``, not only of the hook."""
    spec = importlib.util.spec_from_file_location(
        "rw_for_knob", REPO / "scripts/ci/run_workflows.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["rw_for_knob"] = module
    spec.loader.exec_module(module)
    os.environ.pop("MINIREW_RUNNER", None)
    assert module.requested_runner("") == ""
    assert module.requested_runner("act") == "act"
    os.environ["MINIREW_RUNNER"] = "local"
    try:
        assert module.requested_runner("") == "local"
        assert module.requested_runner("act") == "act", "--runner still wins"
    finally:
        os.environ.pop("MINIREW_RUNNER", None)
        sys.modules.pop("rw_for_knob", None)
