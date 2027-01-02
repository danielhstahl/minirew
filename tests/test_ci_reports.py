"""The pull-request report blocks: diff coverage and the benchmark trend (mini-hv3.9).

Two red Xes used to be the whole story: the coverage job said "under 85 %" and the benchmark job
said "over 20 %", and every number that mattered - what does *this patch* cover, which case got
slower and is it getting slower every run - lived in an artifact or scrolled past in a log.
These tests pin the two scripts that put those numbers where a reviewer reads them:

* ``scripts/ci/coverage_report.py`` - the package total against the floor (reported, not
  enforced: ``scripts/ci/test.sh`` owns that gate and a second copy of it would be a second
  place for it to drift), the top uncovered files, and **diff coverage** for the changed source
  files, with ``--fail-under-diff`` as the only gate it can apply and nothing opted into it yet;
* ``scripts/ci/bench_report.py`` - the band between 10 % and the 20 % gate as a WARNING on a
  green job, the per-case history in ``benchmarks/history.json``, and the gate left exactly where
  it was: in ``scripts/benchmark/compare.py``.

Everything here runs from committed fixtures (``tests/ci_fixtures/coverage`` and
``tests/ci_fixtures/bench``) and a throwaway ``git`` repo in ``tmp_path``. No network, no
GitHub: the PR-comment half is exercised against a stub ``gh`` that records its calls, because a
guard test that needed a real pull request would be a guard test that never runs. Same bargain as
the audit tests: the interesting states are planted, not hoped for.

Also pinned here, because it is the whole point of the ticket: **reporting is never a failure**.
Below the floor, over the gate, no token, no base ref, a corrupt history - the block is produced
and the exit code stays 0. The only non-zero exits in these two scripts are a ``--fail-under-diff``
the branch opted into, and inputs that cannot be read at all.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "scripts/ci"
COVERAGE_SCRIPT = SCRIPTS / "coverage_report.py"
COVERAGE_SH = SCRIPTS / "coverage_report.sh"
BENCH_SCRIPT = SCRIPTS / "bench_report.py"
BENCH_SH = SCRIPTS / "bench_report.sh"
PR_COMMENT = SCRIPTS / "pr_comment.py"
BENCH_HISTORY = REPO / "benchmarks" / "history.json"

FIXTURES = REPO / "tests/ci_fixtures"
COV_FIXTURE = FIXTURES / "coverage" / "coverage.xml"
BENCH_FIXTURES = FIXTURES / "bench"
BENCH_BASELINE = BENCH_FIXTURES / "baseline.json"
BENCH_WARNING = BENCH_FIXTURES / "run-warning.json"
BENCH_REGRESSED = BENCH_FIXTURES / "run-regressed.json"
BENCH_HISTORY_FIXTURE = BENCH_FIXTURES / "history.json"

#: The fixture's own numbers, so a test fails when the fixture changes rather than silently.
FIXTURE_LINES = 90
FIXTURE_COVERED = 73
FIXTURE_FLOOR = 85


def _load(name: str, path: Path) -> ModuleType:
    """Import a script under ``scripts/ci`` (scripts/ is not a package)."""
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


coverage_report = _load("minirew_coverage_report", COVERAGE_SCRIPT)
bench_report = _load("minirew_bench_report", BENCH_SCRIPT)
pr_comment = _load("minirew_pr_comment", PR_COMMENT)
compare_mod = _load("minirew_bench_compare_for_reports", REPO / "scripts/benchmark/compare.py")


@pytest.fixture(autouse=True)
def quiet_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """No inherited Actions environment, no inherited floor, no inherited PR.

    The scripts read a dozen variables from the environment to decide where their block goes;
    a test must not inherit any of that from the machine it runs on (or from the job that runs
    this suite).
    """
    for name in (
        "GITHUB_STEP_SUMMARY",
        "GITHUB_BASE_REF",
        "GITHUB_EVENT_PATH",
        "GITHUB_REPOSITORY",
        "GITHUB_SHA",
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "MINIREW_COV_BASE",
        "MINIREW_PR_NUMBER",
        "MINIREW_GH",
        "COV_FAIL_UNDER",
        "SOURCE_DATE_EPOCH",
    ):
        monkeypatch.delenv(name, raising=False)


# ---------------------------------------------------------------------------------------
# the coverage block: totals, floor, top uncovered
# ---------------------------------------------------------------------------------------


def test_the_committed_coverage_fixture_is_the_package_it_describes() -> None:
    """The fixture's own arithmetic, so a fixture edit cannot quietly move a verdict."""
    totals = coverage_report.parse_cobertura(COV_FIXTURE, REPO)
    assert totals.statements == FIXTURE_LINES
    assert totals.covered == FIXTURE_COVERED
    assert totals.rate == pytest.approx(FIXTURE_COVERED / FIXTURE_LINES, abs=1e-4)
    assert [f.path for f in totals.by_file] == [
        "src/minirew/alpha.py",
        "src/minirew/beta.py",
        "src/minirew/gamma.py",
        "src/minirew/util.py",
    ]


def test_the_block_states_the_total_and_the_floor_and_names_the_gaps(capsys) -> None:
    """The three sentences a reviewer came for, in one block."""
    assert (
        coverage_report.main(
            ["--coverage", str(COV_FIXTURE), "--no-diff", "--no-comment", "--no-summary"]
        )
        == 0
    )
    block = capsys.readouterr().out
    assert "## Coverage" in block
    assert "**81.1%** of the package is covered against an **85%** floor - FAIL" in block
    assert f"{FIXTURE_COVERED} of {FIXTURE_LINES} lines" in block
    # The top-uncovered table, worst first: util.py has 10 uncovered lines, gamma.py 5, alpha 2.
    order = [line for line in block.splitlines() if line.startswith("| `src/")]
    assert [line.split("|")[1].strip() for line in order[:3]] == [
        "`src/minirew/util.py`",
        "`src/minirew/gamma.py`",
        "`src/minirew/alpha.py`",
    ]
    assert "Patch gate: not enabled" in block


def test_the_floor_is_reported_here_and_enforced_in_test_sh(capsys, tmp_path: Path) -> None:
    """81 % is below the 85 % floor and this script still exits 0.

    ``scripts/ci/test.sh`` is the gate - it fails the job under the floor, and
    ``scripts/ci/check_coverage_floor.py`` refuses a floor below 85 without a written reason.
    A second gate here would only be a second place for the two to disagree, so the block says
    FAIL and leaves the verdict to the step that ran pytest.
    """
    assert (
        coverage_report.main(
            ["--coverage", str(COV_FIXTURE), "--no-diff", "--no-comment", "--no-summary"]
        )
        == 0
    )
    assert "FAIL" in capsys.readouterr().out
    # And it says PASS against a floor the fixture clears.
    assert (
        coverage_report.main(
            ["--coverage", str(COV_FIXTURE), "--fail-under", "60", "--no-diff", "--no-comment"]
        )
        == 0
    )
    assert "PASS" in capsys.readouterr().out


def test_the_headline_is_the_number_the_floor_gates(tmp_path: Path, capsys) -> None:
    """85 % is one number, and it is the one pytest compares against.

    This package runs coverage with ``branch = true``, so coverage.py's total counts a covered
    line and a fully-taken branch each as one - which is why the same run can print 94.0 % lines
    and a 91.9 % total. A block that showed the line rate would print PASS beside a gate that
    printed FAIL, and a number a reviewer has to discount is a number they stop reading.
    """
    xml = tmp_path / "branches.xml"
    xml.write_text(
        '<?xml version="1.0" ?>\n<coverage version="7.18.0" lines-valid="100" '
        'lines-covered="90" line-rate="0.9" branches-valid="50" branches-covered="25" '
        'branch-rate="0.5"><sources><source>src/minirew</source></sources><packages/></coverage>',
        encoding="utf-8",
    )
    totals = coverage_report.parse_cobertura(xml, tmp_path)
    assert totals.line_rate == pytest.approx(0.90)
    assert totals.rate == pytest.approx((90 + 25) / 150)

    assert (
        coverage_report.main(["--coverage", str(xml), "--no-diff", "--no-comment", "--no-summary"])
        == 0
    )
    block = capsys.readouterr().out
    assert "**76.7%** of the package is covered against an **85%** floor - FAIL" in block
    assert "90 of 100 lines (90.0%)" in block, block
    assert "25 of 50 branches (50.0%)" in block


def test_a_missing_or_unparseable_coverage_file_is_a_usage_error(capsys, tmp_path: Path) -> None:
    assert coverage_report.main(["--coverage", str(tmp_path / "nope.xml")]) == 2
    assert "no coverage report" in capsys.readouterr().err
    not_xml = tmp_path / "not-xml.xml"
    not_xml.write_text("this is not coverage.py output", encoding="utf-8")
    assert coverage_report.main(["--coverage", str(not_xml)]) == 2
    assert "not Cobertura XML" in capsys.readouterr().err


# ---------------------------------------------------------------------------------------
# diff coverage: what this patch covers
# ---------------------------------------------------------------------------------------


def cobertura(files: dict[str, dict[int, int]]) -> str:
    """A Cobertura report for ``{filename: {line: hits}}``, rooted at ``src/minirew``.

    The fixture in ``tests/ci_fixtures/coverage`` is the committed version of this; the
    generated one is for the git tests, where the numbers have to line up with line numbers a
    throwaway repo just produced.
    """
    valid = sum(len(lines) for lines in files.values())
    covered = sum(sum(1 for hits in lines.values() if hits) for lines in files.values())
    rate = (covered / valid) if valid else 0.0
    out = [
        '<?xml version="1.0" ?>',
        f'<coverage version="7.18.0" lines-valid="{valid}" lines-covered="{covered}" '
        f'line-rate="{rate:.4f}">',
        "\t<sources><source>src/minirew</source></sources>",
        '\t<packages><package name=".">',
        "\t\t<classes>",
    ]
    for filename, lines in files.items():
        out.append(f'\t\t\t<class name="{filename}" filename="{filename}"><lines>')
        for number, hits in sorted(lines.items()):
            out.append(f'<line number="{number}" hits="{hits}"/>')
        out.append("\t\t\t</lines></class>")
    out += ["\t\t</classes>", "\t\t</package>", "\t</packages>", "</coverage>"]
    return "\n".join(out) + "\n"


def _git(repo: Path, *args: str) -> str:
    run = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    )
    return run.stdout


@pytest.fixture
def patch_repo(tmp_path: Path) -> Path:
    """A two-commit repo whose second commit adds covered, uncovered and unmeasured lines.

    The coverage XML has to agree with the *patched* tree, so the files are written first and
    the report is generated from the numbers named here.
    """
    repo = tmp_path / "repo"
    (repo / "src/minirew").mkdir(parents=True)
    (repo / "tests").mkdir()
    _git(repo, "init", "-b", "main", "--quiet")
    _git(repo, "config", "user.email", "ci@example.invalid")
    _git(repo, "config", "user.name", "CI")
    _git(repo, "config", "commit.gpgsign", "false")

    alpha = repo / "src/minirew/alpha.py"
    alpha.write_text("".join(f"x{n} = {n}\n" for n in range(1, 11)), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "--quiet", "-m", "before the patch")
    _git(repo, "checkout", "-q", "-b", "feature")

    # The patch: 4 new lines in a measured file (2 of them never run), one brand-new file the
    # suite does not import, and a test file outside the measured tree.
    alpha.write_text(
        "".join(f"x{n} = {n}\n" for n in range(1, 15)),
        encoding="utf-8",
    )
    (repo / "src/minirew/newmodule.py").write_text(
        "".join(f"y{n} = {n}\n" for n in range(1, 6)), encoding="utf-8"
    )
    (repo / "tests/test_alpha.py").write_text(
        "def test_alpha():\n    assert True\n", encoding="utf-8"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "--quiet", "-m", "the patch: four new lines, two of them untested")
    return repo


def _patch_xml(repo: Path, tmp_path: Path) -> Path:
    """alpha.py lines 1-14 measured, 13 and 14 never executed; the new module not measured."""
    xml = tmp_path / "generated.xml"
    xml.write_text(
        cobertura({"alpha.py": {n: (0 if n in (13, 14) else 1) for n in range(1, 15)}}),
        encoding="utf-8",
    )
    return xml


def test_diff_coverage_counts_only_the_new_executable_lines(
    patch_repo: Path, tmp_path: Path
) -> None:
    """4 added lines, all executable, 2 never ran: diff coverage is 50 %, and it names them."""
    totals = coverage_report.parse_cobertura(_patch_xml(patch_repo, tmp_path), patch_repo)
    diff = coverage_report.diff_coverage(totals, "main", ["src/minirew"], patch_repo)
    assert diff.measurable == 4
    assert diff.covered == 2
    assert diff.rate == pytest.approx(0.5)
    assert [f.path for f in diff.files] == ["src/minirew/alpha.py"]
    assert diff.files[0].uncovered == (13, 14)
    # A changed source file nothing imports, and a test file outside the measured tree.
    assert diff.unmeasured == ["src/minirew/newmodule.py"]
    assert diff.skipped_paths == 1


def test_the_block_prints_diff_coverage_and_the_untested_lines(
    patch_repo: Path, tmp_path: Path, capsys
) -> None:
    code = coverage_report.main(
        [
            "--coverage",
            str(_patch_xml(patch_repo, tmp_path)),
            "--repo",
            str(patch_repo),
            "--base",
            "main",
            "--no-comment",
            "--no-summary",
        ]
    )
    assert code == 0
    block = capsys.readouterr().out
    assert "**Diff coverage: 50.0%** - 2 of 4 new executable lines covered" in block
    assert "`src/minirew/alpha.py`: 50.0% of 4 added line(s) - never ran: 13-14" in block
    assert "src/minirew/newmodule.py" in block  # named as unmeasured, not silently dropped
    assert "1 changed file(s) outside the measured source tree" in block


def test_the_patch_gate_is_opt_in_and_only_the_patch_gate(
    patch_repo: Path, tmp_path: Path, capsys
) -> None:
    """``--fail-under-diff`` is the one thing here that can fail a run; nothing is opted in today."""
    args = [
        "--coverage",
        str(_patch_xml(patch_repo, tmp_path)),
        "--repo",
        str(patch_repo),
        "--base",
        "main",
        "--no-comment",
        "--no-summary",
    ]
    assert coverage_report.main([*args, "--fail-under-diff", "50"]) == 0
    capsys.readouterr()
    assert coverage_report.main([*args, "--fail-under-diff", "80"]) == 1
    err = capsys.readouterr().err
    assert "diff coverage 50.0% is under the 80% patch gate" in err
    # Without the flag the same run is a report, not a verdict.
    assert coverage_report.main(args) == 0


def test_the_base_ref_is_the_pr_base_when_there_is_one(
    patch_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Actions says which ref a pull request is against; a local run falls back to ``HEAD^``."""
    monkeypatch.delenv("MINIREW_COV_BASE", raising=False)
    monkeypatch.setenv("GITHUB_BASE_REF", "main")
    assert coverage_report.resolve_base("", patch_repo) == (
        "main",
        "GITHUB_BASE_REF (the pull request base)",
    )
    monkeypatch.delenv("GITHUB_BASE_REF")
    assert coverage_report.resolve_base("", patch_repo)[0] == "HEAD^"
    monkeypatch.setenv("MINIREW_COV_BASE", "main")
    assert coverage_report.resolve_base("", patch_repo)[0] == "main"
    # A runner's checkout has the base as `origin/main`, not `main`: the same name Actions
    # prints in the PR header has to work against the ref the checkout actually made.
    _git(patch_repo, "update-ref", "refs/remotes/origin/main", "main")
    _git(patch_repo, "branch", "-D", "main")
    monkeypatch.delenv("MINIREW_COV_BASE")
    monkeypatch.setenv("GITHUB_BASE_REF", "main")
    assert coverage_report.resolve_base("", patch_repo) == (
        "origin/main",
        "GITHUB_BASE_REF (the pull request base)",
    )
    monkeypatch.setenv("GITHUB_BASE_REF", "does-not-exist-anywhere")
    assert coverage_report.resolve_base("", patch_repo)[0] == "HEAD^"
    monkeypatch.delenv("GITHUB_BASE_REF")

    # An explicit flag beats all of it - and an explicit ref this clone cannot see is reported
    # as missing, never quietly replaced by a different one.
    assert coverage_report.resolve_base("HEAD^", patch_repo)[0] == "HEAD^"
    assert coverage_report.resolve_base("no-such-ref", patch_repo) == (
        "",
        "--base no-such-ref does not resolve in this clone",
    )


def test_no_base_ref_degrades_to_a_report_that_says_so(
    patch_repo: Path, tmp_path: Path, capsys
) -> None:
    """A shallow clone that cannot see the base ref still gets the package numbers."""
    code = coverage_report.main(
        [
            "--coverage",
            str(_patch_xml(patch_repo, tmp_path)),
            "--repo",
            str(patch_repo),
            "--base",
            "origin/main",
            "--no-comment",
            "--no-summary",
        ]
    )
    assert code == 0
    block = capsys.readouterr().out
    assert "Diff coverage: unavailable" in block
    assert "--base origin/main does not resolve in this clone" in block
    assert "**81.1%**" not in block  # it is the patch repo's own total now
    assert "of the package is covered against an" in block


def test_json_verdict_carries_the_same_numbers(patch_repo: Path, tmp_path: Path) -> None:
    out = tmp_path / "verdict.json"
    assert (
        coverage_report.main(
            [
                "--coverage",
                str(_patch_xml(patch_repo, tmp_path)),
                "--repo",
                str(patch_repo),
                "--base",
                "main",
                "--no-comment",
                "--no-summary",
                "--json",
                str(out),
            ]
        )
        == 0
    )
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["schema"] == "minirew-coverage-report/1"
    assert payload["total_percent"] == pytest.approx(round(12 / 14 * 100, 2))
    assert payload["floor_ok"] is True
    assert payload["diff"]["percent"] == 50.0
    assert payload["diff"]["files"][0]["uncovered_lines"] == [13, 14]
    assert payload["diff"]["unmeasured"] == ["src/minirew/newmodule.py"]


# ---------------------------------------------------------------------------------------
# where the block goes: stdout, the step summary, the pull request
# ---------------------------------------------------------------------------------------


def test_the_same_text_goes_to_stdout_and_is_appended_to_the_step_summary(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One renderer, three destinations - and appending, because every step shares the file.

    The acceptance criterion is that ``make cov`` prints what the job put in the run summary, so
    the block must be byte-identical in both; and it must not overwrite what another step wrote
    there first (the benchmark step, or a previous matrix leg's own summary).
    """
    summary = tmp_path / "step-summary.md"
    summary.write_text("## Benchmarks - trend\n\nsomeone else was here first\n", encoding="utf-8")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    assert coverage_report.main(["--coverage", str(COV_FIXTURE), "--no-diff", "--no-comment"]) == 0
    printed = capsys.readouterr().out
    written = summary.read_text(encoding="utf-8")
    assert "## Coverage" in printed
    assert "someone else was here first" in written, "the step summary was overwritten"
    headline = [ln for ln in printed.splitlines() if ln.startswith("**81.1%**")]
    assert headline, printed
    assert headline[0] in written


def test_stdout_says_there_is_no_step_summary_to_write_to(
    capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    assert coverage_report.main(["--coverage", str(COV_FIXTURE), "--no-diff", "--no-comment"]) == 0
    assert "no $GITHUB_STEP_SUMMARY" in capsys.readouterr().out


def test_no_summary_leaves_the_step_summary_file_alone_even_under_actions(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`--no-summary` is an instruction, not a fallback: it must beat `$GITHUB_STEP_SUMMARY`.

    The flag exists so a local run or a replay can print without writing, and under Actions the
    variable is always set - so a flag that only applied when the variable was missing would be a
    flag that never applied where it would be used.
    """
    summary = tmp_path / "step-summary.md"
    summary.write_text("what another step wrote\n", encoding="utf-8")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    assert (
        coverage_report.main(
            ["--coverage", str(COV_FIXTURE), "--no-diff", "--no-comment", "--no-summary"]
        )
        == 0
    )
    assert (
        _bench(
            [
                "--report",
                str(BENCH_WARNING),
                "--baseline",
                str(BENCH_BASELINE),
                "--history",
                str(tmp_path / "h.json"),
                "--no-comment",
                "--no-summary",
                "--no-history",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "## Coverage" in out and "## Benchmarks - trend" in out
    assert summary.read_text(encoding="utf-8") == "what another step wrote\n"


def _gh_stub(tmp_path: Path, *, comments: str = "") -> Path:
    """A stand-in ``gh`` that records every call (args and stdin) and answers like the API.

    Listing calls (they carry ``--jq``) get back whatever ids the test planted; writes echo a
    comment object. Setting ``GH_STUB_FAIL`` makes every call fail, which is the
    fork-with-a-read-only-token case.
    """
    stub = tmp_path / "gh"
    body = """#!/usr/bin/env bash
{
  printf 'ARGS: %s\n' "$*"
  printf 'STDIN: %s\n' "$(cat)"
} >> "$GH_STUB_LOG"
if [[ -n "${GH_STUB_FAIL:-}" ]]; then
  echo "gh: HTTP 403 Resource locked / must have write" >&2
  exit 1
fi
case "$*" in
  *--jq*) cat "$GH_STUB_COMMENTS" ;;
  *PATCH*) echo '{"id": 55, "html_url": "https://github.example/pull/7#issuecomment-55"}' ;;
  *) echo '{"id": 99, "html_url": "https://github.example/pull/7#issuecomment-99"}' ;;
esac
"""
    stub.write_text(body, encoding="utf-8")
    stub.chmod(0o755)
    (tmp_path / "comments").write_text(comments, encoding="utf-8")
    (tmp_path / "calls.log").touch()
    return stub


def _gh_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stub: Path, comments: str) -> None:
    monkeypatch.setenv("MINIREW_GH", str(stub))
    monkeypatch.setenv("GH_STUB_LOG", str(tmp_path / "calls.log"))
    monkeypatch.setenv("GH_STUB_COMMENTS", str(tmp_path / "comments"))
    (tmp_path / "comments").write_text(comments, encoding="utf-8")
    monkeypatch.setenv("GH_TOKEN", "s-a-token-that-must-never-be-printed")
    monkeypatch.setenv("GITHUB_REPOSITORY", "minirew/minirew")
    monkeypatch.setenv("MINIREW_PR_NUMBER", "7")


def test_the_pr_comment_is_created_once_and_updated_after_that(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One comment per report per pull request, found by its marker - not forty comments."""
    stub = _gh_stub(tmp_path)
    _gh_env(monkeypatch, tmp_path, stub, comments="")
    assert (
        coverage_report.main(
            ["--coverage", str(COV_FIXTURE), "--no-diff", "--summary", str(tmp_path / "s.md")]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "pr comment: created: on minirew/minirew#7" in out
    calls = (tmp_path / "calls.log").read_text(encoding="utf-8")
    assert "repos/minirew/minirew/issues/7/comments --input" in calls
    assert "PATCH" not in calls
    assert coverage_report.MARKER in calls, "the body must carry the marker that finds it again"
    assert "s-a-token-that-must-never-be-printed" not in calls, "a token must never reach a log"

    # The second push finds its own comment by marker and edits it instead of stacking.
    (tmp_path / "calls.log").write_text("", encoding="utf-8")
    _gh_env(monkeypatch, tmp_path, stub, comments="55\n")
    assert (
        coverage_report.main(
            ["--coverage", str(COV_FIXTURE), "--no-diff", "--summary", str(tmp_path / "s.md")]
        )
        == 0
    )
    assert "pr comment: updated: #55" in capsys.readouterr().out
    calls = (tmp_path / "calls.log").read_text(encoding="utf-8")
    assert "-X PATCH repos/minirew/minirew/issues/comments/55" in calls


def test_no_token_or_no_gh_degrades_to_the_step_summary_only(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fork case, and the local case: a report that cannot comment still reports.

    Both stay 0 - a nice-to-have that is unavailable is a printed line, not a red job.
    """
    stub = _gh_stub(tmp_path)
    _gh_env(monkeypatch, tmp_path, stub, comments="")
    monkeypatch.delenv("GH_TOKEN")
    assert coverage_report.main(["--coverage", str(COV_FIXTURE), "--no-diff", "--no-summary"]) == 0
    line = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("pr comment:")][0]
    assert "skipped" in line and "no GITHUB_TOKEN" in line

    # A run that is not a pull request (a push, or a local make cov) says which it is.
    monkeypatch.setenv("GH_TOKEN", "t")
    monkeypatch.delenv("MINIREW_PR_NUMBER")
    assert pr_comment.pull_request_number({}) == ""

    # A write that the API refuses is still a green step.
    monkeypatch.setenv("MINIREW_PR_NUMBER", "7")
    monkeypatch.setenv("GH_STUB_FAIL", "1")
    assert coverage_report.main(["--coverage", str(COV_FIXTURE), "--no-diff", "--no-summary"]) == 0
    assert "skipped" in capsys.readouterr().out

    # No gh at all (a bare box, most local runs).
    monkeypatch.delenv("GH_STUB_FAIL")
    monkeypatch.setenv("MINIREW_GH", str(tmp_path / "definitely-not-gh"))
    outcome = pr_comment.publish("body", marker=coverage_report.MARKER, title="t")
    assert not outcome.posted and "is not installed" in outcome.detail


def test_the_comment_policy_flags_mean_what_they_say(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``--no-comment`` and ``force`` are the two ends of the same switch: never post, or post
    when the environment does not look like a pull request on its own.
    """
    stub = _gh_stub(tmp_path)
    _gh_env(monkeypatch, tmp_path, stub, comments="")
    outcome = pr_comment.publish("body", marker="m", title="t", forbid=True)
    assert not outcome.posted and "--no-comment" in outcome.detail
    assert not (tmp_path / "calls.log").read_text(encoding="utf-8"), "forbid must not call gh"

    # Forced, but there is nothing to force it onto: still a printed skip, never a guess.
    monkeypatch.delenv("MINIREW_PR_NUMBER")
    outcome = pr_comment.publish("body", marker="m", title="t", force=True)
    assert not outcome.posted and "which pull request" in outcome.detail

    # Forced with a PR number given by hand (the local `MINIREW_PR_NUMBER=123` case): it posts.
    monkeypatch.setenv("MINIREW_PR_NUMBER", "7")
    outcome = pr_comment.publish("body", marker="m", title="t", force=True)
    assert outcome.posted and outcome.action == "created", outcome


def test_the_pr_number_comes_from_the_event_the_way_actions_hands_it(
    tmp_path: Path,
) -> None:
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"number": 41, "pull_request": {"node_id": "x"}}), encoding="utf-8")
    assert pr_comment.pull_request_number({"GITHUB_EVENT_PATH": str(event)}) == "41"
    assert pr_comment.pull_request_number({"GITHUB_REF": "refs/pull/12/merge"}) == "12"
    assert pr_comment.pull_request_number({"GITHUB_REF": "refs/heads/master"}) == ""
    assert pr_comment.pull_request_number({"MINIREW_PR_NUMBER": "8", "GITHUB_REF": ""}) == "8"


# ---------------------------------------------------------------------------------------
# the benchmark trend block
# ---------------------------------------------------------------------------------------


def _bench(argv: list[str]) -> int:
    return bench_report.main(argv)


def test_a_12_percent_regression_is_a_warning_on_a_green_job(capsys, tmp_path: Path) -> None:
    """The acceptance criterion: 10-20 % slower reads as a warning, and the job stays green.

    The gate itself is compare.py's; this block's exit code is 0 whatever the table says.
    """
    code = _bench(
        [
            "--report",
            str(BENCH_WARNING),
            "--baseline",
            str(BENCH_BASELINE),
            "--history",
            str(tmp_path / "h.json"),
            "--no-comment",
            "--no-summary",
        ]
    )
    assert code == 0
    block = capsys.readouterr().out
    assert "WARNING" in block
    assert "`fixture_align` (+14.0%)" in block
    assert "Under the gate, so the job stays green" in block
    assert "**Worst regression:** `fixture_align` **+14.0%**" in block
    assert "**Worst improvement:** `fixture_write` **-10.0%**" in block
    assert "Within noise" in block


def test_over_the_gate_is_said_here_and_failed_by_compare_not_here(capsys, tmp_path: Path) -> None:
    """Two scripts, one gate: bench_report explains, compare.py decides."""
    code = _bench(
        [
            "--report",
            str(BENCH_REGRESSED),
            "--baseline",
            str(BENCH_BASELINE),
            "--history",
            str(tmp_path / "h.json"),
            "--no-comment",
            "--no-summary",
        ]
    )
    assert code == 0, "the trend block is never the thing that fails the benchmark job"
    block = capsys.readouterr().out
    assert "gate tripped" in block and "fixture_deconvolve" in block
    assert (
        compare_mod.main(
            [
                "--report",
                str(BENCH_REGRESSED),
                "--baseline",
                str(BENCH_BASELINE),
                "--no-summary",
            ]
        )
        == compare_mod.EXIT_REGRESSION
    )
    assert (
        compare_mod.main(
            ["--report", str(BENCH_WARNING), "--baseline", str(BENCH_BASELINE), "--no-summary"]
        )
        == compare_mod.EXIT_OK
    )


def test_the_trend_column_compares_with_the_previous_run_in_the_history(
    capsys, tmp_path: Path
) -> None:
    """``benchmarks/history.json`` is what turns "slower" into "slower again"."""
    report = tmp_path / "run.json"
    report.write_text(BENCH_WARNING.read_text(encoding="utf-8"), encoding="utf-8")
    history = tmp_path / "history.json"
    history.write_text(BENCH_HISTORY_FIXTURE.read_text(encoding="utf-8"), encoding="utf-8")
    assert (
        _bench(
            [
                "--report",
                str(report),
                "--baseline",
                str(BENCH_BASELINE),
                "--history",
                str(history),
                "--no-comment",
                "--no-summary",
                "--ts",
                "2026-12-31T02:00:00+00:00",
            ]
        )
        == 0
    )
    block = capsys.readouterr().out
    # fixture_align: 1,140,000 now against 1,010,000 in the last committed run.
    assert "+12.9%" in block, block
    assert "held 2 earlier run(s) and now holds 3" in block
    entries = json.loads(history.read_text(encoding="utf-8"))["entries"]
    assert [e["ts"] for e in entries][-1] == "2026-12-31T02:00:00+00:00"
    assert entries[-1]["cases"]["fixture_align"] == 1_140_000
    assert entries[-1]["cases"].get("fixture_reserved") is None, "a skipped case has no number"


def test_the_history_is_bounded_and_a_corrupt_one_is_only_a_lost_trend(
    capsys, tmp_path: Path
) -> None:
    history = tmp_path / "history.json"
    for stamp in (
        "2026-12-01T00:00:00+00:00",
        "2026-12-02T00:00:00+00:00",
        "2026-12-03T00:00:00+00:00",
    ):
        assert (
            _bench(
                [
                    "--report",
                    str(BENCH_WARNING),
                    "--baseline",
                    str(BENCH_BASELINE),
                    "--history",
                    str(history),
                    "--max-entries",
                    "2",
                    "--no-comment",
                    "--no-summary",
                    "--ts",
                    stamp,
                ]
            )
            == 0
        )
    entries = json.loads(history.read_text(encoding="utf-8"))["entries"]
    assert [e["ts"] for e in entries] == [
        "2026-12-02T00:00:00+00:00",
        "2026-12-03T00:00:00+00:00",
    ], "the history must keep the last N and drop the rest"

    history.write_text("{ not json", encoding="utf-8")
    assert (
        _bench(
            [
                "--report",
                str(BENCH_WARNING),
                "--baseline",
                str(BENCH_BASELINE),
                "--history",
                str(history),
                "--no-comment",
                "--no-summary",
            ]
        )
        == 0
    )
    assert "unreadable" in capsys.readouterr().out


def test_a_missing_report_is_the_one_hard_error(capsys, tmp_path: Path) -> None:
    assert _bench(["--report", str(tmp_path / "no.json"), "--baseline", str(BENCH_BASELINE)]) == 2
    assert "no benchmark report" in capsys.readouterr().err


def test_the_inputs_this_file_needs_are_tracked_files() -> None:
    """A fixture a fresh clone does not get is a test that only passes on this machine.

    ``coverage.xml`` is gitignored at the root, and a bare ignore pattern matches at any depth -
    so the committed Cobertura fixture needs an explicit un-ignore, exactly like the audit's
    exception file. This refuses the moment that line goes missing.
    """
    git = shutil.which("git")
    for path in (
        COV_FIXTURE,
        BENCH_BASELINE,
        BENCH_WARNING,
        BENCH_REGRESSED,
        BENCH_HISTORY_FIXTURE,
    ):
        assert path.is_file(), f"{path} is missing"
        if git is None:  # pragma: no cover - the suite needs git elsewhere too
            continue
        ignored = subprocess.run(
            [git, "check-ignore", "-q", str(path.relative_to(REPO))],
            cwd=str(REPO),
            capture_output=True,
            text=True,
            check=False,
        )
        assert ignored.returncode != 0, f"{path.relative_to(REPO)} is gitignored: un-ignore it"


def test_the_history_file_is_committed_so_a_trend_can_exist(tmp_path: Path) -> None:
    """A fresh clone has to have something to trend against.

    A run cannot read a previous run's workspace, so the trend is only real if the history is a
    committed file - the same bargain as ``benchmarks/baseline.json``, refreshed by ``make bench``
    and committed by a person who saw the diff.
    """
    assert BENCH_HISTORY.is_file(), f"{BENCH_HISTORY} is gone: nothing to trend against"
    payload = json.loads(BENCH_HISTORY.read_text(encoding="utf-8"))
    assert payload["schema"] == bench_report.HISTORY_SCHEMA
    assert isinstance(payload["entries"], list)
    assert 0 <= len(payload["entries"]) <= payload["max_entries"]
    ignored = {
        line.strip()
        for line in (REPO / ".gitignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    }
    assert "benchmarks/history.json" not in ignored, (
        "the history is gitignored, so it cannot be committed"
    )


def test_the_step_summary_gets_the_trend_block_appended(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    summary = tmp_path / "step-summary.md"
    summary.write_text("## Benchmarks\n\n| gate | 20 % |\n", encoding="utf-8")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    assert (
        _bench(
            [
                "--report",
                str(BENCH_WARNING),
                "--baseline",
                str(BENCH_BASELINE),
                "--history",
                str(tmp_path / "h.json"),
                "--no-comment",
            ]
        )
        == 0
    )
    written = summary.read_text(encoding="utf-8")
    assert written.startswith("## Benchmarks\n\n| gate | 20 % |"), written
    assert "## Benchmarks - trend" in written
    assert "## Benchmarks - trend" in capsys.readouterr().out


# ---------------------------------------------------------------------------------------
# the wiring: same scripts from the workflows, make, and act
# ---------------------------------------------------------------------------------------


def _bash(
    script: Path, *args: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    bash = shutil.which("bash")
    assert bash is not None
    return subprocess.run(
        [bash, str(script), *args],
        cwd=str(REPO),
        env={**os.environ, **(env or {})},
        capture_output=True,
        text=True,
        check=False,
    )


def test_a_report_step_never_fails_for_want_of_an_input(tmp_path: Path, capsys) -> None:
    """``--allow-missing`` is what the wrappers pass, and it is the whole `if: always()` story.

    The step runs even when the step above it died, so it will regularly find no `coverage.xml`
    and no `benchmarks/last.json`. Saying "SKIPPED, the step that writes this did not run" keeps
    the red X on the failure that is worth reading; a second red X on the same commit is noise.
    Without the flag the same missing file is still a usage error (exit 2), because then somebody
    named a file that is not there.
    """
    missing = tmp_path / "nothing.xml"
    assert (
        coverage_report.main([*("--coverage", str(missing)), "--allow-missing", "--no-comment"])
        == 0
    )
    out = capsys.readouterr().out
    assert "SKIPPED" in out and "no coverage report" in out
    assert coverage_report.main(["--coverage", str(missing), "--no-comment"]) == 2

    missing_run = tmp_path / "last.json"
    assert (
        bench_report.main(
            [
                "--report",
                str(missing_run),
                "--baseline",
                str(BENCH_BASELINE),
                "--allow-missing",
                "--no-comment",
            ]
        )
        == 0
    )
    assert "SKIPPED" in capsys.readouterr().out
    assert bench_report.main(["--report", str(missing_run), "--baseline", str(BENCH_BASELINE)]) == 2


def test_the_wrappers_pass_the_loud_skip(tmp_path: Path) -> None:
    """End to end through the CI entry points: no input, a printed skip, and a green step."""
    run = _bash(
        COVERAGE_SH,
        "--no-comment",
        "--no-summary",
        env={"COV_XML": str(tmp_path / "none.xml"), "COV_JSON": str(tmp_path / "v.json")},
    )
    assert run.returncode == 0, run.stdout + run.stderr
    assert "SKIPPED" in run.stdout


def test_the_shell_wrappers_are_thin_and_forward_their_flags(tmp_path: Path) -> None:
    """``scripts/ci/coverage_report.sh`` is the CI step, so it has to reach the same renderer."""
    run = _bash(
        COVERAGE_SH,
        "--no-comment",
        "--no-summary",
        "--no-diff",
        env={"COV_XML": str(COV_FIXTURE), "COV_JSON": str(tmp_path / "v.json")},
    )
    assert run.returncode == 0, run.stdout + run.stderr
    assert "## Coverage" in run.stdout
    assert "**81.1%**" in run.stdout
    run = _bash(
        BENCH_SH,
        "--no-comment",
        "--no-summary",
        "--no-history",
        env={
            "BENCH_REPORT": str(BENCH_WARNING),
            "BENCH_BASELINE": str(BENCH_BASELINE),
            "BENCH_HISTORY": str(tmp_path / "h.json"),
            "BENCH_JSON": str(tmp_path / "v.json"),
        },
    )
    assert run.returncode == 0, run.stdout + run.stderr
    assert "WARNING" in run.stdout
    assert not (tmp_path / "h.json").exists(), "--no-history must not write"
    bad = _bash(COVERAGE_SH, "--nope")
    assert bad.returncode == 2 and "usage" in bad.stderr
