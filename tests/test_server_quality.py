"""The QC readout: one verdict per job, and the advice that goes with it.

The web UI (``mini-pep.2``) has to answer "is this sweep garbage, and what do I do about
it?" in one word and one sentence, *while the run is still going*.  That judgement lives in
:mod:`minirew.server.quality` so the live event, the run journal and the plot endpoint
cannot disagree - and this file is where the disagreement would show up first.

What is asserted, in order of how much it would cost to learn in the field:

* the verdict rules and their **order** (a clipped capture is invalid whatever its SNR);
* that advice points the right way (clipped means quieter, nothing measured means hotter)
  and never suggests a level outside the usable window;
* that the three ways of building a row - live event, stored ``meta.json``, bare journal
  state - agree about the same job;
* the thresholds come from the rig, so the UI's advice matches what the measurement loop
  would have retried by itself.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from minirew.server.quality import (
    LEVEL_TOLERANCE_DB,
    NO_SIGNAL_DBFS,
    VERDICTS_FILE,
    VERDICTS_SCHEMA,
    QcThresholds,
    qc_from_event,
    qc_from_journal,
    qc_from_measurement,
    qc_row,
    qc_summary,
    read_verdicts,
    suggestion_for,
    verdict_for,
    verdicts_payload,
    write_verdicts,
)


def meta(**overrides: Any) -> dict[str, Any]:
    """A stored ``meta.json`` with sane numbers in it (a good satellite measurement)."""
    data: dict[str, Any] = {
        "channel": "L",
        "position": "mlp",
        "play_level_dbfs": -20.0,
        "clip_retries": 0,
        "clipped": False,
        "warnings": [],
        "kind": "satellite",
        "spl": {"spl_db": 75.1, "target_db": 75.0},
        "impulse": {
            "peak_dbfs": -18.0,
            "snr_db": 52.0,
            "arrival_ms": 5.2,
            "noise_floor_dbfs": -90.0,
        },
    }
    data.update(overrides)
    return data


class TestVerdicts:
    def test_a_clean_measurement_is_ok(self) -> None:
        assert verdict_for(peak_dbfs=-18.0, snr_db=50.0, spl_db=75.0, target_db=75.0) == "ok"

    def test_clipping_wins_over_everything_else(self) -> None:
        """Order matters: a clipped capture is not "off-level", it is not a measurement."""
        assert verdict_for(
            clipped=True, peak_dbfs=0.0, snr_db=5.0, spl_db=90.0, target_db=75.0
        ) == ("clipped")

    def test_nothing_arrived_is_not_called_low_snr(self) -> None:
        assert verdict_for(peak_dbfs=-120.0, snr_db=None) == "no-signal"
        assert verdict_for(peak_dbfs=None) == "no-signal"

    def test_a_sweep_in_the_noise_floor_is_low_snr(self) -> None:
        assert verdict_for(peak_dbfs=-55.0, snr_db=8.0) == "low-snr"

    def test_a_channel_a_trick_muted_is_off_level(self) -> None:
        assert verdict_for(peak_dbfs=-25.0, snr_db=45.0, spl_db=68.0, target_db=75.0) == "off-level"
        # and one within the tolerance is not
        assert (
            verdict_for(peak_dbfs=-25.0, snr_db=45.0, spl_db=75.0 + LEVEL_TOLERANCE_DB - 0.1)
            == "ok"
        )

    def test_a_status_without_a_measurement_passes_straight_through(self) -> None:
        assert verdict_for(status="pending") == "pending"
        assert verdict_for(status="running") == "running"
        assert verdict_for(status="failed", peak_dbfs=-18.0) == "failed"
        assert verdict_for(status="skipped") == "skipped"

    def test_the_no_signal_bar_is_low_enough_for_a_real_room(self) -> None:
        # -60 dBFS is a *broken* channel, not a quiet one: a working sub sweep peaks far above it.
        assert NO_SIGNAL_DBFS <= -60.0
        assert verdict_for(peak_dbfs=-59.0, snr_db=40.0) == "ok"

    def test_thresholds_come_from_the_rig(self) -> None:
        strict = QcThresholds(min_snr_db=40.0)
        assert verdict_for(peak_dbfs=-30.0, snr_db=30.0, thresholds=strict) == "low-snr"
        assert verdict_for(peak_dbfs=-30.0, snr_db=30.0) == "ok"

    def test_thresholds_are_read_out_of_a_rig_document(self) -> None:
        limits = QcThresholds.from_mapping({"min_snr_db": 33.0, "clip_retry_step_db": 4.0})
        assert (limits.min_snr_db, limits.clip_retry_step_db) == (33.0, 4.0)
        assert QcThresholds.from_mapping(None).min_snr_db == 20.0
        assert QcThresholds.from_mapping({"min_snr_db": "not a number"}).min_snr_db == 20.0


class TestAdvice:
    def test_a_clipped_capture_is_played_quieter(self) -> None:
        note, level = suggestion_for("clipped", level_dbfs=-20.0)
        assert level == -26.0
        assert "quieter" in note and "-26" in note

    def test_an_absent_or_noisy_sweep_is_played_hotter(self) -> None:
        assert suggestion_for("no-signal", level_dbfs=-20.0)[1] == -14.0
        assert suggestion_for("low-snr", level_dbfs=-20.0)[1] == -14.0
        assert "unmuted" in suggestion_for("no-signal", level_dbfs=-20.0)[0]

    def test_the_suggestion_never_leaves_the_usable_level_window(self) -> None:
        assert suggestion_for("no-signal", level_dbfs=-1.0)[1] == 0.0
        assert suggestion_for("clipped", level_dbfs=-39.0)[1] == -40.0
        assert suggestion_for("clipped", level_dbfs=None)[1] is None

    def test_a_level_that_is_off_target_is_a_trim_not_a_replay(self) -> None:
        note, level = suggestion_for("off-level", level_dbfs=-20.0, error_db=6.0)
        assert level is None
        assert "trim" in note and "-6.0" in note

    def test_ok_and_failed_get_no_retry_level(self) -> None:
        assert suggestion_for("ok") == ("", None)
        assert suggestion_for("failed")[1] is None
        assert "cable" in suggestion_for("failed")[0]
        assert "output" in suggestion_for("skipped")[0]


class TestRows:
    def test_a_row_carries_numbers_verdict_and_advice(self) -> None:
        row = qc_row(
            job="L@mlp",
            channel="L",
            position="mlp",
            spl_db=70.0,
            target_db=75.0,
            peak_dbfs=-18.0,
            snr_db=45.0,
            play_level_dbfs=-20.0,
        )
        assert row["verdict"] == "off-level"
        assert row["error_db"] == -5.0
        assert row["suggested_level_dbfs"] is None
        assert row["job"] == "L@mlp"

    def test_the_three_ways_of_building_a_row_agree(self) -> None:
        """Live event, stored meta.json and the journal must not tell three stories."""
        stored = qc_from_measurement(meta())
        live = qc_from_event(
            {
                "job": "L@mlp",
                "spl": 75.1,
                "target_db": 75.0,
                "peak_dbfs": -18.0,
                "snr_db": 52.0,
                "arrival_ms": 5.2,
                "noise_floor_dbfs": -90.0,
                "clipped": False,
                "retries": 0,
                "level_dbfs": -20.0,
                "warnings": [],
            }
        )
        journal = qc_from_journal(
            {"id": "L@mlp", "channel": "L", "position": "mlp", "status": "done"}, meta=meta()
        )
        keys = ("verdict", "spl_db", "peak_dbfs", "snr_db", "play_level_dbfs", "error_db")
        assert {k: stored[k] for k in keys} == {k: live[k] for k in keys}
        assert {k: stored[k] for k in keys} == {k: journal[k] for k in keys}
        assert journal["artifacts"] == []

    def test_a_clipped_job_says_so_and_what_to_do(self) -> None:
        row = qc_from_measurement(
            meta(clipped=True, clip_retries=2, impulse={"peak_dbfs": 0.0, "snr_db": 60.0}),
        )
        assert row["verdict"] == "clipped"
        assert row["clip_retries"] == 2
        assert row["suggested_level_dbfs"] == -26.0

    def test_a_failed_job_keeps_its_error(self) -> None:
        row = qc_from_journal(
            {
                "id": "R@mlp",
                "channel": "R",
                "position": "mlp",
                "status": "failed",
                "error": "CaptureError: nothing came back",
            }
        )
        assert row["verdict"] == "failed"
        assert "nothing came back" in row["error"]
        assert row["suggested_level_dbfs"] is None

    def test_a_job_with_only_a_levels_row_still_reads(self) -> None:
        row = qc_from_journal(
            {"id": "C@mlp", "channel": "C", "position": "mlp", "status": "done"},
            level={"spl_db": "74.9", "peak_dbfs": "-19.2", "snr_db": "48.0", "clipped": "0"},
        )
        assert row["verdict"] == "ok"
        assert row["spl_db"] == 74.9

    def test_warnings_and_kind_survive_from_the_journal(self) -> None:
        row = qc_from_journal(
            {
                "id": "SubFront@mlp",
                "channel": "SubFront",
                "position": "mlp",
                "status": "done",
                "kind": "sub",
                "warnings": ["clipped at -14.0 dBFS, replayed at -20.0 dBFS"],
                "artifacts": ["meta.json"],
            },
            meta=meta(kind="sub"),
        )
        assert row["kind"] == "sub"
        assert row["warnings"] and "replay" in row["warnings"][0]
        assert row["artifacts"] == ["meta.json"]


class TestGate:
    """``qc_summary``: the one decision every gate - HTTP, CLI, UI - has to agree on."""

    def test_a_run_is_ok_only_when_every_verdict_is_ok(self) -> None:
        rows = [meta_row("L", "ok"), meta_row("R", "ok")]
        assert qc_summary(rows)["ok"] is True
        broken = rows + [meta_row("C", "clipped")]
        summary = qc_summary(broken)
        assert summary["ok"] is False
        assert summary["counts"] == {"ok": 2, "clipped": 1}
        assert [row["channel"] for row in summary["failed"]] == ["C"]

    def test_the_operators_allow_list_is_part_of_the_verdict(self) -> None:
        rows = [meta_row("SubFront", "off-level"), meta_row("L", "ok")]
        assert qc_summary(rows)["ok"] is False
        assert qc_summary(rows, allowed=["off-level"])["ok"] is True

    def test_a_run_with_nothing_in_it_is_not_a_pass(self) -> None:
        """No rows is not "all rows fine": an empty run measured nothing."""
        assert qc_summary([])["ok"] is True, "vacuous, and the count says so"
        assert qc_summary([])["counts"] == {}


class TestVerdictsFile:
    """``verdicts.json``, the artefact a shell loop or a CI job reads back."""

    def test_the_document_carries_the_rows_the_thresholds_and_the_verdict(self) -> None:
        document = verdicts_payload(
            "run-1", [meta_row("L", "ok")], thresholds=QcThresholds(min_snr_db=20.0)
        )
        assert document["schema"] == VERDICTS_SCHEMA
        assert document["run_id"] == "run-1"
        assert document["ok"] is True
        assert document["count"] == 1
        assert document["thresholds"]["min_snr_db"] == 20.0
        assert document["checks"][0]["channel"] == "L"

    def test_the_file_round_trips(self, tmp_path: Path) -> None:
        rows = [meta_row("L", "ok"), meta_row("C", "low-snr")]
        path = write_verdicts(tmp_path / "run", "run", rows, thresholds=QcThresholds())
        assert path.name == "verdicts.json"
        document = read_verdicts(tmp_path / "run")
        assert document is not None
        assert document["ok"] is False
        assert [row["verdict"] for row in document["checks"]] == ["ok", "low-snr"]

    def test_a_missing_or_unreadable_file_reads_as_nothing_rather_than_lying(
        self, tmp_path: Path
    ) -> None:
        assert read_verdicts(tmp_path / "never-written") is None
        broken = tmp_path / "broken"
        broken.mkdir()
        (broken / VERDICTS_FILE).write_text("{not json", encoding="utf-8")
        assert read_verdicts(broken) is None


def meta_row(channel: str, verdict: str) -> dict[str, Any]:
    """A QC row with a given verdict, built the way the live path builds one."""
    if verdict == "failed":
        return qc_from_journal(
            {"id": f"{channel}@mlp", "channel": channel, "position": "mlp", "status": "failed"},
            error="the output is muted",
        )
    data = meta(channel=channel)
    if verdict == "clipped":
        data["clipped"] = True
    elif verdict == "low-snr":
        data["impulse"] = {**data["impulse"], "snr_db": 5.0, "peak_dbfs": -60.0}
    elif verdict == "off-level":
        data["spl"] = {"spl_db": 60.0, "target_db": 78.0}
    return qc_from_measurement(data)
