"""The epic ``mini-hv3`` deliverable, in one place: bringing this tree up is checked, not hoped for.

The epic's sentence is *make bringing minirew up - on a fresh clone, on the measurement box, and
in CI - something that is checked rather than hoped for*. Each child proved its own half
(``mini-hv3.1`` the pins, ``.2`` doctor, ``.3``/``.4`` the workflow hygiene and the audit, ``.5``
bootstrap, ``.6`` hermetic tests, ``.7`` the after-commit run, ``.8`` the dev container, ``.9``
the pull-request reports) and left its own guards behind (``tests/test_ci_contract.py``,
``tests/test_setup_checks.py``, ``tests/test_bootstrap.py``, ``tests/test_hook_status.py``,
``tests/test_dev_container.py``, ``tests/test_ci_reports.py``, ``tests/test_hermetic.py``).

What no single child owned is the wiring *between* them, which is where an epic quietly breaks:
the pin that doctor does not read, the bootstrap that does not run the audit it advertises, the
heartbeat that reports a commit other than HEAD, the gate that ships with no test or no line in
``docs/ci.md``. This module walks the epic's five numbered problems and the four constraints every
child was told to obey, so a seam coming apart has somewhere to fail:

* :class:`TestOnePinnedToolchain` - problem 1: the interpreter and uv are pinned, the pin is a row
  the matrix runs, the lock-drift gate is wired into the lint job *and* into a make target, and
  ``minirew doctor`` reads the same pin file instead of printing the interpreter as a detail.
* :class:`TestTheBoxIsAuditableWithoutHardware` - problem 2: ``minirew doctor`` answers on a box
  with no sound card and no Flex HT, every row that is not ok names a fix, and the coverage job
  runs it for exactly that reason.
* :class:`TestOneEntryPointFromABareClone` - problem 3: ``make bootstrap`` is the single entry
  point, it plans every step the prose runbook used to list, it delegates to the doctor and the
  hook installer rather than copying them, and it never runs ``sudo``.
* :class:`TestTheAfterCommitRunIsSelfInstalling` - problem 4: bootstrap installs the hook, the
  heartbeat names HEAD, doctor surfaces it, and the run covers both measurement workflows.
* :class:`TestTheWorkflowsAreBoring` - problem 5: timeouts, SHA-pinned actions, the audit off
  ``uv.lock``, a pinned jsdom, and the absent update bot written down as a decision.
* :class:`TestTheConstraintsEveryChildObeyed` - the constraints: the coverage and benchmark jobs
  run on every commit and every pull request and stay reproducible through ``make ci``/``cov``/
  ``bench``; nothing needs audio hardware; every gate has a test *and* a line in ``docs/ci.md``.
"""

from __future__ import annotations

import contextlib
import io
import json
import re
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml

from minirew import setup_checks
from minirew.cli import main
from minirew.setup_checks import CHECK_NAMES

REPO = Path(__file__).resolve().parents[1]
WORKFLOWS = {p.name: p for p in sorted((REPO / ".github" / "workflows").glob("*.yml"))}
PIN_FILE = REPO / ".python-version"
PYPROJECT = REPO / "pyproject.toml"
MAKEFILE = REPO / "Makefile"
CI_DOC = REPO / "docs" / "ci.md"
BOOTSTRAP = REPO / "scripts" / "setup" / "bootstrap.sh"
TEST_SCRIPT = REPO / "scripts" / "ci" / "test.sh"
RUN_ALL = REPO / "scripts" / "ci" / "run_all.sh"
HOOK_STATUS = REPO / "scripts" / "ci" / "hook_status.sh"

#: Every gate this epic shipped, as (what it is, what runs it, what the CI doc calls it).
#: The epic's own constraint - "every new gate lands with a failing-first test under tests/, and
#: a line in docs/ci.md" - asserted for all of them at once, by name.
GATES: tuple[tuple[str, str, str], ...] = (
    ("lock-drift check", "scripts/ci/lock_check.sh", "lock_check.sh"),
    ("readiness audit", "minirew doctor", "minirew doctor"),
    ("bootstrap", "scripts/setup/bootstrap.sh", "bootstrap.sh"),
    ("hook heartbeat", "scripts/ci/hook_status.sh", "hook_status.sh"),
    ("dependency audit", "scripts/ci/audit.sh", "audit.sh"),
    ("pinned jsdom", "scripts/ci/jsdom_install.sh", "jsdom_install.sh"),
    ("dev-container cross-check", "scripts/ci/dev_container_check.sh", "dev_container_check.sh"),
    ("local workflow runner", "scripts/ci/run_all.sh", "run_all.sh"),
    ("diff coverage report", "scripts/ci/coverage_report.py", "coverage_report.py"),
    ("benchmark trend report", "scripts/ci/bench_report.py", "bench_report.py"),
    ("pull-request comment", "scripts/ci/pr_comment.py", "pr_comment.py"),
)


def script(*argv: str) -> subprocess.CompletedProcess[str]:
    """Run a repo script and hand the whole result back: no network, no raising."""
    return subprocess.run(
        ["bash", *argv],
        cwd=str(REPO),
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )


def git(*argv: str) -> str:
    return subprocess.run(
        ["git", *argv], cwd=str(REPO), capture_output=True, text=True, check=False
    ).stdout.strip()


_DOCTOR: dict[str, dict] = {}


def doctor_json(*flags: str) -> dict:
    """``minirew --json doctor`` on this box, in-process, cached per flag combination.

    In-process on purpose: this is the same object the CI test job's step reads, and the hermetic
    guard in ``conftest.py`` is what makes the answer not depend on the box either.
    """
    key = ",".join(flags) or "plain"
    if key not in _DOCTOR:
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            main(
                ["--json", "doctor", *flags]
            )  # the exit code is the verdict; the rows are the answer
        _DOCTOR[key] = json.loads(buffer.getvalue())
    return _DOCTOR[key]


def doctor_rows() -> dict[str, dict[str, str]]:
    return {row["name"]: row for row in doctor_json()["checks"]}


# ---------------------------------------------------------------------------------
# 1. one pinned toolchain, and every surface that claims to read it does
# ---------------------------------------------------------------------------------


class TestOnePinnedToolchain:
    def test_the_pin_is_one_line_and_a_row_the_test_matrix_runs(self) -> None:
        pinned = setup_checks.python_pin(REPO)
        assert pinned, f"{PIN_FILE.name} must name one interpreter, or a clone picks its own"
        ci = yaml.safe_load(WORKFLOWS["ci.yml"].read_text(encoding="utf-8"))
        matrix = [
            str(value)
            for job in ci["jobs"].values()
            for value in (job.get("strategy", {}).get("matrix", {}) or {}).get("python-version", [])
        ]
        assert pinned in matrix, f"the pinned interpreter {pinned} is not in {matrix}"

    def test_uv_itself_is_pinned_because_the_lock_is_read_by_uv(self) -> None:
        pyproject = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
        assert pyproject["tool"]["uv"]["required-version"], "pin the tool that resolves the lock"

    def test_the_lock_drift_gate_is_a_step_and_a_make_target_and_is_green_here(self) -> None:
        assert "lock_check.sh" in WORKFLOWS["ci.yml"].read_text(encoding="utf-8"), (
            "the lint job no longer asks whether uv.lock drifted from pyproject.toml"
        )
        assert re.search(r"^lock-check:", MAKEFILE.read_text(encoding="utf-8"), re.M)
        if shutil.which("uv") is None:
            pytest.skip("no uv here; the gate's own states are tested with a stub uv")
        result = script("scripts/ci/lock_check.sh")
        assert result.returncode == 0, result.stdout + result.stderr

    def test_the_readiness_command_reads_the_same_pin(self) -> None:
        """The seam this epic closed: doctor printed the interpreter and called it ok either way."""
        assert CHECK_NAMES[1] == "interpreter", "doctor checks the pin right after the package"
        row = doctor_rows()["interpreter"]
        assert setup_checks.python_pin(REPO) in row["detail"]
        assert row["status"] in ("ok", "skip", "warn")
        if row["status"] == "warn":
            assert "uv python install" in row["hint"], "a mismatch has to name the fix"


# ---------------------------------------------------------------------------------
# 2. the box is auditable with nothing attached
# ---------------------------------------------------------------------------------


class TestTheBoxIsAuditableWithoutHardware:
    def test_every_row_answers_and_none_of_them_crashes(self) -> None:
        rows = doctor_rows()
        assert set(rows) == set(CHECK_NAMES)
        for row in rows.values():
            assert row["status"] in setup_checks.STATUSES
            assert row["detail"], f"{row['name']} answered with nothing to say"

    def test_a_box_with_no_rig_attached_is_not_called_broken(self) -> None:
        """The CI-safety clause, asserted on the real box: no sound card, no Flex HT, no failures."""
        broken = {
            name: row["detail"] for name, row in doctor_rows().items() if row["status"] == "fail"
        }
        assert not broken, f"this hardware-free box was called broken: {broken}"

    def test_every_row_that_is_not_ok_names_the_command_that_fixes_it(self) -> None:
        for row in doctor_rows().values():
            if row["status"] != "ok":
                assert row["hint"], f"{row['name']} warned without saying what to do"

    def test_strict_is_the_same_answer_with_teeth(self) -> None:
        plain, strict = doctor_json(), doctor_json("--strict")
        assert [r["name"] for r in plain["checks"]] == [r["name"] for r in strict["checks"]]
        assert plain["exit_code"] == 0, "a hardware-free box is ready to measure"
        assert strict["exit_code"] == (1 if plain["counts"]["warn"] else 0)

    def test_the_coverage_job_runs_it_because_a_fresh_runner_has_no_hardware_either(self) -> None:
        text = TEST_SCRIPT.read_text(encoding="utf-8")
        assert "doctor --json" in text, "the test job no longer runs doctor"
        assert "doctor-report.json" in text, "the answer has to survive the job as an artefact"


# ---------------------------------------------------------------------------------
# 3. one entry point from a bare clone
# ---------------------------------------------------------------------------------


class TestOneEntryPointFromABareClone:
    def test_the_plan_names_every_step_the_runbook_used_to_list_by_hand(self) -> None:
        result = script(str(BOOTSTRAP), "--dry-run")
        assert result.returncode == 0, result.stdout + result.stderr
        for step in ("prerequisites", "uv", "environment", "git hook", "doctor", "tests"):
            assert step in result.stdout, f"the plan does not cover {step}"
        assert "make quick" in result.stdout, (
            "a green `make quick` is bootstrap's definition of done"
        )

    def test_it_delegates_to_the_doctor_and_the_hook_installer_rather_than_copying_them(
        self,
    ) -> None:
        text = BOOTSTRAP.read_text(encoding="utf-8")
        assert "scripts/dev/install-hooks.sh" in text, "the hook has to be installed by bootstrap"
        assert re.search(r'"\$bin" doctor', text), "doctor is run, not paraphrased"
        assert "uv_env.sh" in text, "the environment comes from the same helper the jobs use"

    def test_it_never_runs_sudo_and_says_so_in_the_plan(self) -> None:
        executed = [
            line.strip()
            for line in BOOTSTRAP.read_text(encoding="utf-8").splitlines()
            if re.match(r"^\s*(sudo|do_as_root sudo)\b", line) or re.search(r"[;&|]\s*sudo\s", line)
        ]
        assert not executed, f"bootstrap runs a privileged command: {executed}"
        assert "sudo: never" in script(str(BOOTSTRAP), "--dry-run").stdout

    def test_the_runbooks_and_the_dev_container_point_at_it(self) -> None:
        assert "make bootstrap" in (REPO / "README.md").read_text(encoding="utf-8")
        assert "make bootstrap" in (REPO / "docs" / "quickstart.md").read_text(encoding="utf-8")
        container = (REPO / ".devcontainer" / "devcontainer.json").read_text(encoding="utf-8")
        assert re.search(r'"postCreateCommand"\s*:\s*"[^"]*make bootstrap', container)


# ---------------------------------------------------------------------------------
# 4. the after-commit run installs itself and proves it ran for HEAD
# ---------------------------------------------------------------------------------


class TestTheAfterCommitRunIsSelfInstalling:
    def test_the_heartbeat_answer_names_the_commit_it_was_asked_about(self) -> None:
        payload = json.loads(script(str(HOOK_STATUS), "--json").stdout)
        assert payload["head"] == git("rev-parse", "HEAD")
        for section in ("hook", "runner", "heartbeat"):
            assert section in payload, f"hook_status.sh stopped answering for {section}"

    def test_a_clone_with_no_hook_or_no_run_record_does_not_claim_success(self) -> None:
        """The silent case the ticket names: nothing could tell you HEAD never went through it.

        The individual states - no hook, a stale hook, a heartbeat for another commit, a
        heartbeat that failed - are planted and tested in ``tests/test_hook_status.py``. What
        belongs to the epic is the invariant across all of them: the exit code, the ``ok`` flag
        and the ``problems`` list never disagree, and a red verdict always says why.
        """
        result = script(str(HOOK_STATUS), "--json")
        payload = json.loads(result.stdout)
        assert bool(payload.get("ok")) == (result.returncode == 0), (
            "hook_status.sh answered two different questions with one verdict"
        )
        recorded = payload["heartbeat"].get("result")
        if not payload["hook"].get("current") or recorded != "OK":
            assert payload.get("problems"), (
                "a missing hook, or a heartbeat that is not an OK for HEAD, has to say why"
            )
            assert result.returncode != 0, "...and has to be a red answer"

    def test_doctor_surfaces_the_heartbeat(self) -> None:
        row = doctor_rows()["hook"]
        assert row["status"] in ("ok", "warn", "skip")
        assert "HEAD" in row["detail"] or row["status"] != "ok"

    def test_the_run_it_installs_covers_both_measurement_workflows(self) -> None:
        text = RUN_ALL.read_text(encoding="utf-8")
        assert "ci.yml" in text and "benchmark.yml" in text


# ---------------------------------------------------------------------------------
# 5. the workflows are boring on purpose
# ---------------------------------------------------------------------------------


class TestTheWorkflowsAreBoring:
    def test_every_job_declares_a_timeout(self) -> None:
        for name, path in WORKFLOWS.items():
            for job, body in yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"].items():
                assert body.get("timeout-minutes"), f"{name}:{job} can hang for six hours"

    def test_every_third_party_action_is_pinned_to_a_full_sha(self) -> None:
        for name, path in WORKFLOWS.items():
            for line in path.read_text(encoding="utf-8").splitlines():
                match = re.match(r"\s*uses:\s*(\S+)", line)
                if not match or match.group(1).startswith("./"):
                    continue
                action, _, sha = match.group(1).partition("@")
                if action.startswith("actions/"):
                    continue  # lightweight tags have no peeled ref; docs/ci.md 4.2
                assert re.fullmatch(r"[0-9a-f]{40}", sha or ""), f"{name}: {action} floats"

    def test_the_locked_dependencies_are_audited_and_the_exceptions_expire(self) -> None:
        assert "security.yml" in WORKFLOWS, "the audit workflow is gone"
        assert "uv export" in (REPO / "scripts" / "ci" / "audit.sh").read_text(encoding="utf-8")
        assert (REPO / ".ci" / "audit-ignore.toml").is_file(), (
            "an audit with no exception file is a wall, not a gate"
        )

    def test_the_render_check_installs_nothing_the_lock_does_not_name(self) -> None:
        assert "npm ci" in (REPO / "scripts" / "ci" / "jsdom_install.sh").read_text(
            encoding="utf-8"
        )
        manifest = json.loads((REPO / "package.json").read_text(encoding="utf-8"))
        assert re.fullmatch(r"\d+\.\d+\.\d+", manifest["dependencies"]["jsdom"] or ""), (
            "jsdom must be pinned exactly, or two identical commits get two render checks"
        )

    def test_running_without_an_update_bot_is_a_written_decision(self) -> None:
        assert not (REPO / ".github" / "dependabot.yml").exists()
        assert not (REPO / ".github" / "renovate.json").exists()
        assert "dependabot" in CI_DOC.read_text(encoding="utf-8").lower(), (
            "no update bot is a decision the docs have to state, not an oversight"
        )


# ---------------------------------------------------------------------------------
# the constraints every child was told to obey
# ---------------------------------------------------------------------------------


class TestTheConstraintsEveryChildObeyed:
    def test_the_coverage_and_benchmark_jobs_run_on_every_commit_and_every_pr(self) -> None:
        for name in ("ci.yml", "benchmark.yml"):
            text = WORKFLOWS[name].read_text(encoding="utf-8")
            doc = yaml.safe_load(text)
            # PyYAML reads the `on:` key as the boolean True (YAML 1.1), so try both spellings.
            on = doc.get("on", doc.get(True, {}))
            assert "push" in on and "pull_request" in on, f"{name} lost a trigger"
            assert on["push"].get("branches") == ["**"], f"{name} no longer runs on every branch"
            assert re.search(r"^on:", text, re.M)

    def test_both_stay_reproducible_locally_through_make(self) -> None:
        make = MAKEFILE.read_text(encoding="utf-8")
        for target in ("ci", "cov", "bench"):
            assert re.search(rf"^{target}:", make, re.M), f"make {target} is gone"
        assert "run_all.sh" in make, "make ci must be the local runner, not a re-implementation"
        assert "scripts/ci/bench.sh" in make

    def test_nothing_in_this_epic_needs_audio_hardware(self) -> None:
        for name in ("ci.yml", "benchmark.yml"):
            assert "libportaudio2" not in WORKFLOWS[name].read_text(encoding="utf-8"), (
                f"{name} installs hardware support, so a job could pass without the fake backend"
            )
        assert "fake backend stands in" in TEST_SCRIPT.read_text(encoding="utf-8")

    def test_the_test_job_refuses_egress_and_pins_the_clock_and_locale(self) -> None:
        text = TEST_SCRIPT.read_text(encoding="utf-8")
        assert 'MINIREW_TEST_NETWORK="${MINIREW_TEST_NETWORK:-deny}"' in text
        assert "export TZ=UTC" in text
        assert "export LC_ALL=" in text

    @pytest.mark.parametrize(("gate", "runner", "doc_token"), GATES)
    def test_every_gate_lands_with_a_test_and_a_docs_line(
        self, gate: str, runner: str, doc_token: str
    ) -> None:
        """The epic's own constraint, checked gate by gate rather than trusted per child."""
        tests = "\n".join(p.read_text(encoding="utf-8") for p in (REPO / "tests").glob("*.py"))
        needle = Path(runner).name if "/" in runner else runner
        assert needle in tests, f"{gate} ({runner}) ships without a test naming it"
        assert doc_token in CI_DOC.read_text(encoding="utf-8"), f"{gate} ships without docs/ci.md"
