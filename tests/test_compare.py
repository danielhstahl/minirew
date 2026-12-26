"""The diff maths: level, arrival and spectral deviation between two sessions or two plans.

`minirew history diff` and `GET /api/history/diff` are the same function, so the numbers on
the console are the numbers in the CLI. These tests build *one* real measurement with the fake
backend, then break the copy in the three ways a room breaks in real life - an output trim that
moved, a speaker that got nudged, a response that changed shape - and assert that each one
shows up in its own column and not in the other two. That separation is the whole design: a
blended "difference score" cannot tell you whether to look at the amp, the floor or the driver.

The plan half is the same argument for the artefact: which filters moved, which appeared, which
vanished, and how the totals moved.
"""

from __future__ import annotations

import copy
import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from minirew.compare import (
    compare_plans,
    compare_sessions,
    job_facts,
    plan_diff_table,
    read_curve,
    session_diff_table,
)
from minirew.rig import MicPosition, reference_positions, reference_rig
from minirew.session import Job, run_measurement


def small_rig_copy(**overrides):
    """A private copy of the short-sweep reference rig that a test may mutate."""

    rig = copy.deepcopy(reference_rig(positions=reference_positions()[:1]))
    rig.ir_length_s = 0.2
    rig.positions = [MicPosition("mlp", (2.8, 0.0, 1.1))]
    for channel in rig.channels:
        if channel.name not in {"L", "C"}:
            channel.enabled = False
    for key, value in overrides.items():
        setattr(rig, key, value)
    return rig


@pytest.fixture(scope="module")
def measured(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """One real two-channel run, measured once and reused: the diff tests only edit copies."""
    root = tmp_path_factory.mktemp("compare")
    report = run_measurement(
        small_rig_copy(),
        "fake",
        root=root,
        run_id="run-before",
        positions=["mlp"],
        channels=["L", "C"],
    )
    return report.root


def copy_run(root: Path, name: str) -> Path:
    """A second session directory that starts out identical to the first."""
    clone = root.parent / name
    shutil.copytree(root, clone)
    return clone


def job_dir(run: Path, channel: str, position: str = "mlp") -> Path:
    """A run's job directory - named the way the run store names it, not by hand."""
    return run / Job(channel, position).dirname


def edit_meta(run: Path, channel: str, mutate) -> None:
    """Change one job's `meta.json` the way a re-measurement would."""
    path = job_dir(run, channel) / "meta.json"
    meta = json.loads(path.read_text(encoding="utf-8"))
    mutate(meta)
    path.write_text(json.dumps(meta), encoding="utf-8")


def job_curve(run: Path, channel: str) -> Path:
    """The 1/6-octave curve file of one job (the band the diff uses by default)."""
    return job_dir(run, channel) / "fr_1-6.csv"


def write_curve(path: Path, freqs: Any, mags: Any) -> None:
    """Write a curve file the way the run store does: one point per line, `freq,db`."""
    path.write_text(
        "\n".join(f"{f:.6f},{m:.6f}" for f, m in zip(freqs, mags, strict=True)) + "\n",
        encoding="utf-8",
    )


def row_for(diff: dict[str, Any], job: str) -> dict[str, Any]:
    return next(row for row in diff["rows"] if row["job"] == job)


class TestTheFactsComeFromTheRun:
    """The diff reads the measurement's own numbers; it never re-analyses the audio."""

    def test_every_job_has_a_level_an_arrival_and_a_curve(self, measured: Path) -> None:
        facts = job_facts(measured)
        assert set(facts) == {"L@mlp", "C@mlp"}
        for fact in facts.values():
            assert fact["spl_db"] is not None, "the level column would be blank"
            assert fact["arrival_ms"] is not None, "the arrival column would be blank"
            assert fact["curve"] is not None and len(fact["curve"][0]) > 50
            # the distance is the arrival expressed in metres of path: what catches a nudge
            assert fact["distance_m"] == pytest.approx(
                fact["arrival_ms"] / 1000.0 * 343.0, rel=1e-3
            )

    def test_a_directory_that_is_not_a_run_is_empty_not_an_error(self, tmp_path: Path) -> None:
        assert job_facts(tmp_path) == {}


class TestIdenticalSessionsAreIdentical:
    def test_a_session_does_not_differ_from_itself(self, measured: Path) -> None:
        diff = compare_sessions(measured, measured)
        assert diff["kind"] == "session"
        assert diff["summary"]["verdict"] == "same"
        assert diff["only_in_left"] == [] and diff["only_in_right"] == []
        for row in diff["rows"]:
            assert row["verdict"] == "same"
            assert abs(row["level_delta_db"] or 0.0) < 1e-9
            assert abs(row["arrival_delta_ms"] or 0.0) < 1e-9
            assert abs(row["spectral_rms_diff_db"] or 0.0) < 1e-9


class TestAmovedOutputShowsUpInTheLevel:
    def test_a_trim_that_dropped_moves_only_the_level_column(self, measured: Path) -> None:
        later = copy_run(measured, "run-after-level")
        edit_meta(later, "L", lambda meta: meta["spl"].__setitem__("spl_db", 72.0))
        left = row_for(compare_sessions(measured, measured), "L@mlp")
        row = row_for(compare_sessions(measured, later), "L@mlp")
        assert row["level_delta_db"] == pytest.approx(72.0 - float(left["level_right_db"]))
        assert abs(row["arrival_delta_ms"] or 0.0) < 1e-9, "a trim is not a moved speaker"
        assert abs(row["spectral_rms_diff_db"] or 0.0) < 1e-9
        assert row["verdict"] in ("drift", "changed")
        assert "level" in "; ".join(row["reasons"])
        assert row["verdict_kind"] in ("warn", "bad")

    def test_a_small_trim_is_inside_the_tolerance(self, measured: Path) -> None:
        later = copy_run(measured, "run-after-small")
        edit_meta(
            later,
            "C",
            lambda meta: meta["spl"].__setitem__(
                "spl_db", float((meta.get("spl") or {}).get("spl_db") or 0.0) + 0.2
            ),
        )
        row = row_for(compare_sessions(measured, later, level_tolerance_db=1.0), "C@mlp")
        assert row["verdict"] == "same"
        assert row["level_delta_db"] == pytest.approx(0.2, abs=1e-6)


class TestAmovedSpeakerShowsUpInTheArrival:
    def test_a_nudge_of_25_cm_is_0p7_ms_and_says_so(self, measured: Path) -> None:
        later = copy_run(measured, "run-after-nudge")
        edit_meta(
            later,
            "L",
            lambda meta: (
                meta["impulse"].__setitem__(
                    "arrival_ms", float(meta["impulse"]["arrival_ms"]) + 0.72
                )
                or meta["impulse"].__setitem__(
                    "flight_samples", float(meta["impulse"]["flight_samples"]) + 0.72 * 48.0
                )
            ),
        )
        diff = compare_sessions(measured, later)
        row = row_for(diff, "L@mlp")
        assert row["arrival_delta_ms"] == pytest.approx(0.72, abs=1e-3)
        assert row["distance_delta_m"] == pytest.approx(0.72 * 343.0 / 1000.0, rel=1e-3)
        assert row["verdict"] in ("drift", "changed")
        reasons = "; ".join(row["reasons"])
        assert "arrival" in reasons and "cm" in reasons, "the reason must say what it means"
        assert abs(row["level_delta_db"] or 0.0) < 1e-9

    def test_a_nudge_under_a_third_of_a_metre_is_same(self, measured: Path) -> None:
        later = copy_run(measured, "run-after-tiny-nudge")
        edit_meta(
            later,
            "C",
            lambda meta: meta["impulse"].__setitem__(
                "arrival_ms", float(meta["impulse"]["arrival_ms"]) + 0.3
            ),
        )
        diff = compare_sessions(measured, later, delay_tolerance_ms=1.0)
        row = row_for(diff, "C@mlp")
        assert row["arrival_delta_ms"] == pytest.approx(0.3, abs=1e-3)
        assert row["verdict"] == "same"


class TestAchangedResponseShowsUpInTheSpectralDeviation:
    def test_a_curve_lifted_6_db_is_6_db_rms_and_names_the_peak(self, measured: Path) -> None:
        later = copy_run(measured, "run-after-curve")
        curve = job_curve(measured, "L")
        freqs, mags = read_curve(curve)
        write_curve(job_curve(later, "L"), freqs, mags + 6.0)
        row = row_for(compare_sessions(measured, later), "L@mlp")
        assert row["spectral_rms_diff_db"] == pytest.approx(6.0, abs=0.1)
        assert row["spectral_max_diff_db"] == pytest.approx(6.0, abs=0.1)
        assert row["spectral_max_diff_hz"] > 0.0
        assert row["verdict"] == "drift", "6 dB of response is a drift; see the break test below"
        assert "response" in "; ".join(row["reasons"])
        assert abs(row["level_delta_db"] or 0.0) < 1e-9, "a curve is not an SPL reading"

    def test_a_response_that_moved_10_db_is_a_break_not_a_drift(self, measured: Path) -> None:
        later = copy_run(measured, "run-after-big-curve")
        freqs, mags = read_curve(job_curve(measured, "L"))
        write_curve(job_curve(later, "L"), freqs, mags + 10.0)
        row = row_for(compare_sessions(measured, later), "L@mlp")
        assert row["verdict"] == "changed"
        assert row["verdict_kind"] == "bad"
        assert compare_sessions(measured, later)["summary"]["verdict"] == "changed"

    def test_the_band_is_the_overlap_of_the_two_curves(self, measured: Path) -> None:
        later = copy_run(measured, "run-after-truncated")
        freqs, mags = read_curve(job_curve(measured, "L"))
        full_top = float(freqs[-1])
        write_curve(job_curve(later, "L"), freqs[: len(freqs) // 2], mags[: len(freqs) // 2])
        row = row_for(compare_sessions(measured, later), "L@mlp")
        assert row["spectral_rms_diff_db"] == pytest.approx(0.0, abs=0.05), (
            "the comparison is taken where both curves have data"
        )
        assert float(job_facts(later)["L@mlp"]["band_hz"][1]) < full_top

    def test_a_job_with_no_curve_at_all_is_a_blank_cell_not_a_crash(self, measured: Path) -> None:
        later = copy_run(measured, "run-after-no-curve")
        directory = job_dir(later, "L")
        job_curve(later, "L").unlink()
        (directory / "fr.csv").unlink()  # the fallback: both curve files gone means no curve
        row = row_for(compare_sessions(measured, later), "L@mlp")
        assert row["spectral_rms_diff_db"] is None, "a blank cell, not a zero pretending to agree"
        assert row["verdict"] in ("same", "drift", "changed")


class TestDiffRowsCarryBothSides:
    """A number without its two sources is not evidence; a screenshot of it is worse."""

    def test_every_delta_arrives_with_the_two_values_it_came_from(self, measured: Path) -> None:
        row = row_for(compare_sessions(measured, measured), "L@mlp")
        for delta, left, right in (
            ("level_delta_db", "level_left_db", "level_right_db"),
            ("arrival_delta_ms", "arrival_left_ms", "arrival_right_ms"),
            ("snr_delta_db", "snr_left_db", "snr_right_db"),
            ("distance_delta_m", "distance_left_m", "distance_right_m"),
        ):
            assert row[left] is not None and row[right] is not None
            assert row[delta] == pytest.approx(float(row[right]) - float(row[left]), abs=1e-6)

    def test_a_job_measured_once_is_reported_as_only_on_one_side(self, measured: Path) -> None:
        later = copy_run(measured, "run-after-one-gone")
        shutil.rmtree(job_dir(later, "C"))
        diff = compare_sessions(measured, later)
        assert diff["only_in_left"] == ["C@mlp"]
        assert diff["summary"]["counts"]["missing"] == 1
        assert diff["summary"]["verdict"] == "missing", (
            "an output that stopped being measured is a finding, not a dropped row"
        )
        gone = row_for(diff, "C@mlp")
        assert gone["only_in"] == "left" and gone["level_delta_db"] is None
        assert "do not cover the same outputs" in " ".join(gone["reasons"])


class TestTheSessionTableIsReadable:
    def test_the_table_names_every_column_and_the_reasons(self, measured: Path) -> None:
        later = copy_run(measured, "run-for-table")
        edit_meta(later, "L", lambda meta: meta["spl"].__setitem__("spl_db", 60.0))
        table = session_diff_table(compare_sessions(measured, later))
        assert "level" in table and "arrival" in table and "response" in table
        assert "L@mlp" in table
        for line in table.splitlines():
            assert line.strip()

    def test_only_changed_leaves_the_quiet_rows_out(self, measured: Path) -> None:
        later = copy_run(measured, "run-for-table-2")
        edit_meta(later, "L", lambda meta: meta["spl"].__setitem__("spl_db", 60.0))
        full = session_diff_table(compare_sessions(measured, later))
        trimmed = session_diff_table(compare_sessions(measured, later), only_changed=True)
        assert "C@mlp" in full and "C@mlp" not in trimmed


# --------------------------------------------------------------------------- plans


def plan_document(channels: list[dict[str, Any]], filters: int = 0) -> dict[str, Any]:
    """A plan document with the shape `plan.json` has (only the fields the diff reads)."""
    return {
        "channels": channels,
        "totals": {
            "filters": sum(len(channel.get("peq") or []) for channel in channels),
            "total_cut_db": sum(
                abs(float(item.get("gain_db") or 0.0))
                for channel in channels
                for item in channel.get("peq") or []
            ),
            "worst_rms_after_db": max(
                (float((channel.get("metrics") or {}).get("rms_after_db") or 0.0))
                for channel in channels
            ),
        },
    }


def channel(
    name: str,
    *,
    peq: list[dict[str, float]],
    gain_db: float = 0.0,
    delay_ms: float = 4.0,
    rms_after_db: float = -3.0,
) -> dict[str, Any]:
    return {
        "channel": name,
        "output": name,
        "class": "satellite",
        "gain_db": gain_db,
        "delay_ms": delay_ms,
        "peq": peq,
        "metrics": {"rms_before_db": 0.0, "rms_after_db": rms_after_db},
    }


class TestPlanFiltersAreMatchedNotCounted:
    def test_a_filter_2_hz_away_is_the_same_filter_that_moved(self) -> None:
        before = plan_document([channel("L", peq=[{"freq_hz": 500.0, "gain_db": -6.0, "q": 4.0}])])
        after = plan_document([channel("L", peq=[{"freq_hz": 502.0, "gain_db": -6.0, "q": 4.0}])])
        diff = compare_plans(before, after)
        row = diff["rows"][0]
        assert row["filters_left"] == row["filters_right"] == 1
        assert [item["change"] for item in row["filters"]] == ["same"], (
            "a filter 2 Hz from another is one filter that shifted, not two filters"
        )
        assert row["filters"][0]["freq_delta_hz"] == pytest.approx(2.0)
        assert row["verdict"] == "same"

    def test_a_filter_that_reappeared_elsewhere_is_added_and_removed(self) -> None:
        before = plan_document([channel("L", peq=[{"freq_hz": 500.0, "gain_db": -6.0, "q": 4.0}])])
        after = plan_document([channel("L", peq=[{"freq_hz": 2500.0, "gain_db": -6.0, "q": 4.0}])])
        row = compare_plans(before, after)["rows"][0]
        assert sorted(item["change"] for item in row["filters"]) == ["added", "removed"]
        assert row["verdict"] == "changed", "a plan that gained and lost a slot is not a drift"

    def test_a_deepened_filter_is_a_moved_one_with_a_gain_delta(self) -> None:
        before = plan_document([channel("L", peq=[{"freq_hz": 500.0, "gain_db": -6.0, "q": 4.0}])])
        after = plan_document([channel("L", peq=[{"freq_hz": 500.0, "gain_db": -9.0, "q": 4.0}])])
        row = compare_plans(before, after)["rows"][0]
        assert row["filters"][0]["change"] == "changed"
        assert row["filters"][0]["gain_delta_db"] == pytest.approx(-3.0)
        assert row["filters"][0]["freq_delta_hz"] == pytest.approx(0.0)
        assert row["cut_right_db"] == pytest.approx(9.0)
        assert row["verdict"] == "drift", "one filter deepened a little is a drift, not a new plan"


class TestPlanTotalsAndVerdicts:
    def test_the_totals_move_with_the_plan(self) -> None:
        before = plan_document(
            [channel("L", peq=[{"freq_hz": 500.0, "gain_db": -6.0, "q": 4.0}], rms_after_db=-3.0)]
        )
        after = plan_document(
            [
                channel(
                    "L",
                    peq=[
                        {"freq_hz": 500.0, "gain_db": -6.0, "q": 4.0},
                        {"freq_hz": 1200.0, "gain_db": -3.0, "q": 2.0},
                    ],
                    rms_after_db=-5.0,
                )
            ]
        )
        totals = compare_plans(before, after)["totals"]
        assert totals["delta"]["filters"] == 1
        assert totals["delta"]["total_cut_db"] == pytest.approx(3.0)
        assert totals["delta"]["worst_rms_after_db"] == pytest.approx(-2.0)

    def test_a_channel_that_only_exists_on_one_side_is_missing(self) -> None:
        before = plan_document([channel("L", peq=[]), channel("C", peq=[])])
        after = plan_document([channel("L", peq=[])])
        rows = {row["channel"]: row for row in compare_plans(before, after)["rows"]}
        assert rows["L"]["verdict"] == "same"
        assert rows["C"]["verdict"] == "missing"
        assert rows["C"]["in_right"] is False

    def test_a_delay_that_moved_is_a_changed_channel(self) -> None:
        before = plan_document([channel("L", peq=[], delay_ms=4.0)])
        after = plan_document([channel("L", peq=[], delay_ms=5.5)])
        row = compare_plans(before, after)["rows"][0]
        assert row["delay_delta_ms"] == pytest.approx(1.5)
        assert row["verdict"] == "changed"

    def test_the_plan_table_names_the_channels_and_the_filters(self) -> None:
        before = plan_document([channel("L", peq=[{"freq_hz": 500.0, "gain_db": -6.0, "q": 4.0}])])
        after = plan_document([channel("L", peq=[])])
        table = plan_diff_table(compare_plans(before, after))
        assert "L" in table and "filters" in table

    def test_a_plan_path_or_document_both_work(self, tmp_path: Path) -> None:
        document = plan_document([channel("L", peq=[])])
        path = tmp_path / "plan.json"
        path.write_text(json.dumps(document), encoding="utf-8")
        assert compare_plans(path, document)["rows"][0]["verdict"] == "same"
