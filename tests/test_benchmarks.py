"""The benchmark contract: harness, gate and committed baseline (mini-me4.3).

Benchmarks guard the DSP hot paths, and they only guard anything if the baseline is
committed and the gate bites.  These tests are the deliberate "it must fail" half of that:

* the case set is the one the ticket names, with stable ids (a rename is a re-baselining
  event, so it has to look like one in the diff);
* every report carries ns/op and MB/s per case, from fixed-seed synthetic workloads;
* the committed ``benchmarks/baseline.json`` exists and covers every case;
* ``compare.py`` fails with a diff table on a >20 % regression, and only there;
* re-baselining happens when told to, and the gate defaults to the ticket's 20 %.
"""

from __future__ import annotations

import copy
import importlib.util
import json
import re
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[1]
BENCH = REPO / "scripts/benchmark"
BASELINE = REPO / "benchmarks/baseline.json"
BENCH_SH = REPO / "scripts/ci/bench.sh"

#: The cases the ticket names.  Adding one is normal; renaming one is a re-baseline.
REQUIRED_CASES = {
    "sweep_generate_48k_256k",
    "fft_deconvolve_48k_256k",
    "ir_measure_48k_256k",
    "smooth_sixth_octave",
    "peq_optimiser_iteration",
    "flex_xml_parse_write_per_config",
    "flex_xml_plan_write",
}

#: Cases that are fast enough to run inside a unit test (still the real workloads).
CHEAP_CASES = ("sweep_generate_48k_256k",)


def _load(name: str, path: Path) -> ModuleType:
    """Import a script under ``scripts/benchmark`` (scripts/ is not a package)."""
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # A dataclass/class in the module resolves annotations through sys.modules.
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


bench = _load("minirew_run_benchmarks", BENCH / "run_benchmarks.py")
compare_mod = _load("minirew_benchmark_compare", BENCH / "compare.py")


@pytest.fixture(scope="module")
def report() -> dict[str, Any]:
    """One real (cheap) report for the whole module."""
    return bench.build_report(reps=2, only=list(CHEAP_CASES))


# ---------------------------------------------------------------------------------------
# the harness: case set, report shape, determinism
# ---------------------------------------------------------------------------------------


def test_case_ids_are_unique_and_stable() -> None:
    ids = [c.id for c in bench.CASES]
    assert len(ids) == len(set(ids)), f"duplicate case ids: {ids}"
    for case_id in ids:
        assert re.fullmatch(r"[a-z0-9][a-z0-9_.]*", case_id), case_id
    assert set(ids) >= REQUIRED_CASES, sorted(REQUIRED_CASES - set(ids))


def test_case_list_flag_names_every_case() -> None:
    assert {c.id for c in bench.select_cases()} == {c.id for c in bench.CASES}
    assert [c.id for c in bench.select_cases(["smoothing"])] == [
        "smooth_sixth_octave",
        "smooth_third_octave",
    ]
    with pytest.raises(KeyError):
        bench.select_cases(["no-such-case"])


def test_report_carries_ns_per_op_and_mb_per_s(report: dict[str, Any]) -> None:
    assert report["schema"] == bench.SCHEMA
    assert report["meta"]["seed"] == bench.SEED
    assert report["meta"]["n_samples"] == bench.N_SAMPLES
    for case_id, case in report["cases"].items():
        assert case["id"] == case_id
        assert case["label"] and case["op"]
        if case["status"] != "ok":
            assert case["reason"], f"{case_id} skipped without a reason"
            continue
        assert case["ns_per_op"] > 0
        assert case["ns_min"] <= case["ns_per_op"] <= case["ns_max"]
        assert case["bytes_per_op"] > 0
        assert case["mb_per_s"] and case["mb_per_s"] > 0


def test_the_256k_workload_is_exactly_48k_256k() -> None:
    capture, sweep, lead = bench.synthetic_room()
    assert capture.size == 262_144
    assert lead > 0
    assert capture.size > sweep.size
    # Deterministic: same seed, same samples - the baseline has to be comparable.
    again, _, _ = bench.synthetic_room()
    assert (capture == again).all()


def test_two_runs_of_the_same_cases_agree(report: dict[str, Any]) -> None:
    second = bench.build_report(reps=2, only=list(CHEAP_CASES))
    for case_id in report["cases"]:
        assert report["cases"][case_id]["detail"] == second["cases"][case_id]["detail"]
        assert report["cases"][case_id]["bytes_per_op"] == second["cases"][case_id]["bytes_per_op"]


def test_the_peq_case_measures_the_shipped_fitter() -> None:
    """mini-lu3.3 landed, so the reserved PEQ id measures a real fit instead of skipping.

    The detail is part of the contract: it names what the fit spent, so a change that gets
    faster by fitting *less* cannot pass unnoticed as a speed-up.
    """
    work = bench.Work()
    row = bench.run_case(bench.case_by_id("peq_optimiser_iteration"), work, reps=1)
    assert row["status"] == "ok", row
    assert row["ns_per_op"] > 0 and row["bytes_per_op"] > 0
    assert "filters" in row["detail"] and "cost evals" in row["detail"], row["detail"]
    assert re.search(r"\d+\.\d+->\d+\.\d+ dB RMS", row["detail"]), row["detail"]


def test_the_flex_ht_xml_cases_measure_the_shipped_codec() -> None:
    """mini-yyl.2/.4 landed, so their reserved ids stopped being reserved (not skipped)."""
    work = bench.Work()
    for case_id in ("flex_xml_parse_write_per_config", "flex_xml_plan_write"):
        row = bench.run_case(bench.case_by_id(case_id), work, reps=1)
        assert row["status"] == "ok", row
        assert row["ns_per_op"] > 0 and row["bytes_per_op"] > 0
    # the read/write case asserts its own byte-exactness; the plan case names its writes
    plan = bench.run_case(bench.case_by_id("flex_xml_plan_write"), work, reps=1)
    assert "elements written" in plan["detail"]


def test_table_lists_every_case_including_skipped_ones(report: dict[str, Any]) -> None:
    full = {"schema": bench.SCHEMA, "cases": {}}
    full["cases"].update(report["cases"])
    full["cases"]["peq_optimiser_iteration"] = {
        "id": "peq_optimiser_iteration",
        "label": "PEQ optimiser iteration",
        "status": "skipped",
        "reason": "not in the tree yet",
        "ns_per_op": None,
    }
    lines = bench.format_table(full)
    assert len(lines) == len(full["cases"]) + 1, lines
    assert "MB/s" in lines[0]
    assert any("SKIPPED" in line for line in lines)


# ---------------------------------------------------------------------------------------
# the baseline: committed, complete, at 20 %
# ---------------------------------------------------------------------------------------


def test_committed_baseline_exists_and_covers_every_case() -> None:
    assert BASELINE.is_file(), f"missing committed baseline: {BASELINE}"
    baseline = json.loads(BASELINE.read_text(encoding="utf-8"))
    cases = baseline["cases"]
    assert {c.id for c in bench.CASES} <= set(cases), sorted(
        c.id for c in bench.CASES if c.id not in cases
    )
    for case in bench.CASES:
        entry = cases[case.id]
        assert entry["status"] == ("skipped" if case.lands_with else "ok"), case.id
        if entry["status"] == "ok":
            assert entry["ns_per_op"] > 0
    assert compare_mod.baseline_tolerance(baseline) == pytest.approx(0.20)


def test_baseline_matches_the_harness_in_the_box() -> None:
    """Re-running the committed numbers is by definition within tolerance."""
    baseline = json.loads(BASELINE.read_text(encoding="utf-8"))
    rows = compare_mod.compare(baseline, baseline, 0.20)
    assert compare_mod.verdict_exit(rows) == compare_mod.EXIT_OK
    assert {r.verdict for r in rows} <= {"ok", "improved", "skipped"}


# ---------------------------------------------------------------------------------------
# the gate
# ---------------------------------------------------------------------------------------


def _report_with(case_id: str, factor: float) -> dict[str, Any]:
    """The committed baseline with one case's time multiplied - an injected regression."""
    baseline = json.loads(BASELINE.read_text(encoding="utf-8"))
    report = copy.deepcopy(baseline)
    report["cases"][case_id]["ns_per_op"] = int(
        round(report["cases"][case_id]["ns_per_op"] * factor)
    )
    return report


def test_a_20_percent_or_smaller_regression_passes() -> None:
    baseline = json.loads(BASELINE.read_text(encoding="utf-8"))
    for factor in (1.0, 1.10, 1.20):
        rows = compare_mod.compare(_report_with("ir_measure_48k_256k", factor), baseline, 0.20)
        assert compare_mod.verdict_exit(rows) == compare_mod.EXIT_OK, factor


def test_an_injected_regression_fails_with_a_diff_table() -> None:
    baseline = json.loads(BASELINE.read_text(encoding="utf-8"))
    report = _report_with("ir_measure_48k_256k", 2.5)
    rows = compare_mod.compare(report, baseline, 0.20)
    assert compare_mod.verdict_exit(rows) == compare_mod.EXIT_REGRESSION
    bad = [r for r in rows if r.verdict == compare_mod.REGRESSED]
    assert [r.case_id for r in bad] == ["ir_measure_48k_256k"]
    assert bad[0].change == pytest.approx(1.5, rel=1e-3)

    table = "\n".join(compare_mod.format_table(rows, banner=compare_mod.verdict_text(rows)))
    assert "ir_measure_48k_256k" in table
    assert "regressed" in table
    assert "+150.0 %" in table
    assert "BENCHMARK REGRESSION" in compare_mod.verdict_text(rows)


def test_a_speed_up_is_reported_but_never_fails() -> None:
    baseline = json.loads(BASELINE.read_text(encoding="utf-8"))
    rows = compare_mod.compare(_report_with("sweep_generate_48k_256k", 0.5), baseline, 0.20)
    assert compare_mod.verdict_exit(rows) == compare_mod.EXIT_OK
    assert any(r.verdict == "improved" for r in rows)


def test_a_case_the_baseline_does_not_know_is_drift() -> None:
    baseline = json.loads(BASELINE.read_text(encoding="utf-8"))
    added = copy.deepcopy(baseline)
    added["cases"]["brand_new_case"] = {
        "id": "brand_new_case",
        "label": "something new",
        "status": "ok",
        "ns_per_op": 1000,
        "mb_per_s": 12.0,
    }
    rows = compare_mod.compare(added, baseline, 0.20)
    assert compare_mod.verdict_exit(rows) == compare_mod.EXIT_DRIFT
    assert any(r.case_id == "brand_new_case" and r.verdict == "new" for r in rows)

    # A filtered report is a subset on purpose: --partial says so.  A genuinely new case is
    # still drift there - it needs a human to record it.
    subset = copy.deepcopy(baseline)
    subset["cases"] = {"ir_measure_48k_256k": subset["cases"]["ir_measure_48k_256k"]}
    assert compare_mod.verdict_exit(compare_mod.compare(subset, baseline, 0.20)) == 2
    assert compare_mod.verdict_exit(compare_mod.compare(subset, baseline, 0.20, partial=True)) == 0
    assert compare_mod.verdict_exit(compare_mod.compare(added, baseline, 0.20, partial=True)) == 2
    # A case that vanished from the harness is drift too.
    shrunk = copy.deepcopy(baseline)
    shrunk["cases"].pop("merge_4_positions")
    assert compare_mod.verdict_exit(compare_mod.compare(shrunk, baseline, 0.20)) == 2


def test_skipped_cases_never_fail_the_gate() -> None:
    """Every case is measured now, so the skip path is exercised with a report, not a hope."""
    baseline = json.loads(BASELINE.read_text(encoding="utf-8"))
    rows = compare_mod.compare(baseline, baseline, 0.20)
    assert not [r for r in rows if r.verdict == "skipped"], [
        r.case_id for r in rows if r.verdict == "skipped"
    ]
    for case_id in ("flex_xml_parse_write_per_config", "peq_optimiser_iteration"):
        assert baseline["cases"][case_id]["status"] == "ok"
        # a case that reports itself unavailable is reported, never compared
        report = copy.deepcopy(baseline)
        report["cases"][case_id] = {
            "id": case_id,
            "label": case_id,
            "status": "skipped",
            "reason": "the subject is not in the tree",
            "ns_per_op": None,
        }
        rows = compare_mod.compare(report, baseline, 0.20)
        assert compare_mod.verdict_exit(rows) == compare_mod.EXIT_OK, rows


def test_compare_main_exit_codes(tmp_path: Path) -> None:
    baseline = json.loads(BASELINE.read_text(encoding="utf-8"))
    good = tmp_path / "good.json"
    bad = tmp_path / "bad.json"
    good.write_text(json.dumps(baseline), encoding="utf-8")
    bad.write_text(json.dumps(_report_with("merge_4_positions", 4.0)), encoding="utf-8")
    base = tmp_path / "base.json"
    base.write_text(json.dumps(baseline), encoding="utf-8")

    assert (
        compare_mod.main(["--report", str(good), "--baseline", str(base), "--no-summary"])
        == compare_mod.EXIT_OK
    )
    assert (
        compare_mod.main(["--report", str(bad), "--baseline", str(base), "--no-summary"])
        == compare_mod.EXIT_REGRESSION
    )
    # A missing baseline and a missing report are usage errors, not silent passes.
    assert compare_mod.main(["--report", str(good), "--baseline", str(tmp_path / "no.json")]) == 2
    assert compare_mod.main(["--report", str(tmp_path / "nope.json"), "--no-summary"]) == 2


def test_summary_markdown_gets_one_row_per_case(tmp_path: Path) -> None:
    baseline = json.loads(BASELINE.read_text(encoding="utf-8"))
    summary = tmp_path / "step-summary.md"
    report = tmp_path / "report.json"
    report.write_text(json.dumps(baseline), encoding="utf-8")
    base = tmp_path / "base.json"
    base.write_text(json.dumps(baseline), encoding="utf-8")
    code = compare_mod.main(
        [
            "--report",
            str(report),
            "--baseline",
            str(base),
            "--summary",
            str(summary),
        ]
    )
    assert code == compare_mod.EXIT_OK
    text = summary.read_text(encoding="utf-8")
    assert text.startswith("## Benchmarks")
    body = [line for line in text.splitlines() if line.startswith("| ") and " --- " not in line]
    assert len(body) == len(baseline["cases"]) + 1, body  # + the header row
    assert "20 %" in text or "limit 20" in text


def test_step_summary_env_is_used_under_github_actions(tmp_path: Path, monkeypatch) -> None:
    """No workflow logic: compare.py appends to $GITHUB_STEP_SUMMARY by itself."""
    base = tmp_path / "base.json"
    base.write_text(json.dumps(json.loads(BASELINE.read_text(encoding="utf-8"))), encoding="utf-8")
    summary = tmp_path / "step.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    assert compare_mod.main(["--report", str(base), "--baseline", str(base)]) == 0
    assert "## Benchmarks" in summary.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------------------
# re-baselining, and how the job is wired
# ---------------------------------------------------------------------------------------


def test_update_rewrites_the_baseline(tmp_path: Path) -> None:
    target = tmp_path / "benchmarks/baseline.json"
    report = bench.build_report(reps=1, only=list(CHEAP_CASES))
    log = compare_mod.write_baseline(report, target, tolerance=0.20)
    assert target.is_file(), log
    written = json.loads(target.read_text(encoding="utf-8"))
    assert set(written["cases"]) == set(report["cases"])
    assert written["tolerance"] == pytest.approx(0.20)
    assert any("new" in line for line in log)
    # ... and the thing it just wrote compares clean against itself.
    rows = compare_mod.compare(report, written, 0.20)
    assert compare_mod.verdict_exit(rows) == compare_mod.EXIT_OK
    # A filtered run says so out loud instead of quietly shrinking the baseline forever.
    partial_log = compare_mod.write_baseline(report, target, tolerance=0.20, partial=True)
    assert any("filtered run" in line for line in partial_log)


def test_compare_main_update_round_trip(tmp_path: Path) -> None:
    report = tmp_path / "report.json"
    report.write_text(
        json.dumps(bench.build_report(reps=1, only=list(CHEAP_CASES))), encoding="utf-8"
    )
    target = tmp_path / "baseline.json"
    assert compare_mod.main(["--report", str(report), "--baseline", str(target), "--update"]) == 0
    assert target.is_file()


def test_ci_entry_point_wires_the_two_scripts_together() -> None:
    text = BENCH_SH.read_text(encoding="utf-8")
    for token in (
        "scripts/benchmark/run_benchmarks.py",
        "scripts/benchmark/compare.py",
        "benchmarks/last.json",
        "benchmarks/baseline.json",
        "--update",
    ):
        assert token in text, f"scripts/ci/bench.sh no longer does: {token}"
