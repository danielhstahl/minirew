"""Planning from real REW measurements (``mini-lu3.9``): ``plan_from_rew_dir`` and ``--from-rew``.

The ticket's acceptance line is two clauses, and this file is the second half of each:

* *"let minirew optimize --from-rew DIR treat a folder of REW exports as a session so the
  user can retune PEQ offline"* - every test here runs on ``tests/fixtures/rew``, six real
  exports of a real two-sub room, and never measures anything;
* *"an optimizer run over the real REW data improves its own RMS metric"* - the fits are
  graded on the metrics the fitter itself reports (``rms_before_db`` / ``rms_after_db``), on
  somebody's room rather than a synthetic one.

What an import cannot decide is asserted too, because that is the part a reader is entitled
to be told: a REW text export carries no SPL reading and no impulse response, so the plan
fits PEQ and stays silent on trims and delays.

Nothing here needs a sound card, a UMIK or a Flex HT - which is the point of the ticket: CI
can now grade the optimizer against a measured room.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from conftest import VENDOR_PRESET
from minirew.cli import main
from minirew.parsers.importers import import_rew_dir, read_rew_export
from minirew.report import (
    ARTIFACT_NAMES,
    OptimizerPlan,
    plan_from_rew_dir,
    validate_artifacts,
    write_artifacts,
)
from minirew.rig import Rig, reference_rig
from minirew.target import ChannelClass

REPO = Path(__file__).resolve().parents[1]
REW_FIXTURES = REPO / "tests" / "fixtures" / "rew"
MANIFEST_PATH = REPO / "tests" / "fixtures" / "expected.json"
STAMP = "2026-12-25T10:00:00+00:00"


@pytest.fixture(scope="session")
def rig() -> Rig:
    return reference_rig()


@pytest.fixture(scope="session")
def recorded() -> dict:
    """The manifest's own summary of the vendored exports (seat weights, recorded delay)."""
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    return manifest["expected"]["rew_exports"]


@pytest.fixture(scope="module")
def plan():
    """One plan of the vendored room, shared by the read-only tests (fits are not free)."""
    return plan_from_rew_dir(REW_FIXTURES, stamp=STAMP)


# =====================================================================================
# the plan
# =====================================================================================


class TestPlanFromRewDir:
    def test_the_folder_becomes_a_session_of_the_two_subs_it_measured(self, plan) -> None:
        assert plan.schema == "minirew-optimizer-plan/1"
        assert plan.channel_names == ("SubFront", "SubBack")
        assert all(entry.channel_class == "subwoofer" for entry in plan.channels)
        assert all(
            ChannelClass.parse(entry.channel_class) is ChannelClass.SUBWOOFER
            for entry in plan.channels
        )
        session = plan.session
        assert session["kind"] == "rew-import"
        assert session["backend"] == "rew-import"
        assert session["dir"] == str(REW_FIXTURES)
        assert session["run_id"] == "rew"
        assert sorted(session["positions"]) == ["left", "mlp", "right"]
        assert session["measurements"] == 6
        assert session["smoothing"] == "1/6"
        assert session["rew_versions"] == ["V5.31.1"]
        assert len(session["jobs"]) == 6 and "SubFront@mlp" in session["jobs"]

    def test_every_input_file_is_hashed_so_the_plan_can_be_checked_against_it(self, plan) -> None:
        inputs = {entry["path"]: entry for entry in plan.session["inputs"]}
        assert len(inputs) == 6
        assert all(
            len(entry["sha256"]) == 64 and entry["bytes"] > 1000 for entry in inputs.values()
        )
        assert plan.session["inputs_sha256"]
        assert plan.session["input_bytes"] == sum(entry["bytes"] for entry in inputs.values())

    def test_what_rew_said_about_each_file_travels_with_the_channel(self, plan) -> None:
        rows = plan.by_channel("SubFront").measurements
        assert len(rows) == 3
        front = next(row for row in rows if row["position"] == "mlp")
        assert front["rew_name"] == "SL MLP-SubFront Jun 13"
        assert front["rew_delay_ms"] == pytest.approx(-1.9966, abs=1e-4)
        assert front["rew_smoothing"] == "None"
        assert front["has_phase"] is True
        assert front["path"] == "SL MLP-SubFront Jun 13.txt"
        assert len(front["sha256"]) == 64
        # the SPL column is not an SPL reading at the rig's reference: nothing to solve trims from
        assert plan.by_channel("SubFront").spl == {}

    def test_an_import_fits_peq_and_says_nothing_about_trims_or_delays(self, plan) -> None:
        for entry in plan.channels:
            assert entry.gain_db is None, "a REW export carries no SPL reading"
            assert entry.delay_ms is None and entry.delay_samples is None
            assert entry.n_filters >= 1, "the room is not flat; the fit should have found work"
            assert any("REW export" in note for note in entry.notes)
        assert "no SPL reading" in " ".join(plan.by_channel("SubFront").notes)

    def test_the_fit_improves_its_own_rms_metric_on_the_measured_room(self, plan) -> None:
        """The acceptance criterion, stated as the fitter states it."""
        assert plan.channels, "no channels, no proof"
        improved = 0
        for entry in plan.channels:
            metrics = entry.metrics
            assert metrics, f"{entry.channel} was not fitted"
            before = float(metrics["rms_before_db"])
            after = float(metrics["rms_after_db"])
            assert after <= before, f"{entry.channel} got worse: {before} -> {after}"
            assert float(metrics["cost_after"]) <= float(metrics["cost_before"])
            assert after < before, f"{entry.channel} did not improve: {before} dB before and after"
            if before - after >= 0.2:
                improved += 1
        assert improved >= 1, "no channel improved by a tenth of a dB: the fit did nothing"
        totals = plan.compute_totals()
        assert totals["filters"] >= 1
        assert totals["worst_rms_after_db"] < 4.0

    def test_the_sub_pair_is_solved_from_the_imports_and_written_on_both_legs(self, plan) -> None:
        document = plan.multisub
        assert document is not None, "two imported sub measurements should consolidate"
        assert sorted(document["subs"]) == ["SubBack", "SubFront"]
        assert len(document["positions"]) == 3
        metrics = document["metrics"]
        assert metrics["objective_after_db2"] < metrics["objective_before_db2"]
        assert metrics["level_error_after_db"] < metrics["level_error_before_db"]
        assert plan.by_channel("SubFront").filters == plan.by_channel("SubBack").filters

    def test_the_pair_answer_is_near_the_delay_mso_recorded_for_this_room(
        self, plan, recorded
    ) -> None:
        """The import is good enough to pre-answer MSO: the recorded figure is within a few ms."""
        recorded_delay = float(recorded["recorded_sub_delay_ms"])
        solved = abs(float(plan.multisub["relative_delay_ms"]))
        assert abs(solved - recorded_delay) <= 4.0, (
            f"the pair solve answered {solved:.2f} ms, MSO recorded {recorded_delay} ms "
            "for the same two subs in the same room"
        )
        assert plan.multisub["relative_gain_db"] is not None

    def test_the_target_and_the_crossover_are_the_ones_the_rig_implies(self, plan) -> None:
        entry = plan.by_channel("SubFront")
        assert entry.target["class"] == "subwoofer"
        assert entry.target["smoothing"] == "1/6"
        assert entry.crossover["managed"] is True
        assert plan.target["smoothing"] == "1/6"

    def test_two_runs_are_the_same_plan(self) -> None:
        first = plan_from_rew_dir(REW_FIXTURES, stamp=STAMP)
        second = plan_from_rew_dir(REW_FIXTURES, stamp=STAMP)
        assert first.to_json_dict() == second.to_json_dict()

    def test_a_plan_survives_its_own_json(self, tmp_path: Path) -> None:
        plan = plan_from_rew_dir(REW_FIXTURES, stamp=STAMP)
        path = plan.write(tmp_path / "plan.json")
        again = OptimizerPlan.load(path)
        assert again.schema == plan.schema
        assert again.channel_names == plan.channel_names
        assert again.generated_at == plan.generated_at
        assert [entry.filters for entry in again.channels] == [
            entry.filters for entry in plan.channels
        ]

    def test_a_narrower_channel_list_makes_a_narrower_plan(self) -> None:
        plan = plan_from_rew_dir(REW_FIXTURES, channels=["SubBack"], stamp=STAMP)
        assert plan.channel_names == ("SubBack",)
        assert plan.multisub is None, "one sub is not a pair"
        assert plan.by_channel("SubBack").n_filters >= 0

    def test_seats_can_be_merged_without_rew_s_timing_note(self) -> None:
        aligned = plan_from_rew_dir(REW_FIXTURES, stamp=STAMP)
        flat = plan_from_rew_dir(REW_FIXTURES, stamp=STAMP, align="none")
        assert flat.channel_names == aligned.channel_names
        assert any(
            "timing note" in note for note in aligned.by_channel("SubFront").notes
        ) and not any("timing note" in note for note in flat.by_channel("SubFront").notes)
        # the aligned merge is the better-behaved one: coherent seats, so a calmer curve
        assert (
            float(aligned.by_channel("SubFront").metrics["rms_before_db"])
            <= float(flat.by_channel("SubFront").metrics["rms_before_db"]) + 1e-9
        )

    def test_a_folder_that_arrived_smoothed_is_not_smoothed_twice(self, tmp_path: Path) -> None:
        source = next(iter(import_rew_dir(REW_FIXTURES, channels=["SubFront"]).exports))
        text = source.export_text().replace("* Smoothing: None", "* Smoothing: 1/6 Octave")
        (tmp_path / source.path.name).write_text(text, encoding="utf-8")
        plan = plan_from_rew_dir(tmp_path, stamp=STAMP)
        note = " ".join(plan.by_channel("SubFront").notes)
        assert "imported already smoothed (1/6)" in note
        assert plan.session["smoothing"] == "none"

    def test_a_folder_that_is_not_a_folder_is_refused_by_name(self, tmp_path: Path) -> None:
        with pytest.raises(Exception, match="no REW folder"):
            plan_from_rew_dir(tmp_path / "nothing-here")


# =====================================================================================
# artefacts and the command line
# =====================================================================================


class TestArtifacts:
    def test_the_four_artefacts_land_and_the_directory_validates(self, tmp_path: Path) -> None:
        plan = plan_from_rew_dir(REW_FIXTURES, stamp=STAMP)
        out = tmp_path / "artifacts"
        artifacts = write_artifacts(plan, out, template=VENDOR_PRESET)
        assert artifacts.plan is not None and artifacts.plan.is_file()
        assert artifacts.markdown is not None and artifacts.markdown.is_file()
        assert artifacts.html is not None and artifacts.html.is_file()
        assert artifacts.xml is not None and artifacts.xml.is_file()
        assert set(artifacts.rew) == {"SubFront", "SubBack"}
        report = validate_artifacts(out)
        assert report.ok, report.text()
        assert report.exit_code == 0

    def test_the_rew_text_it_writes_back_is_the_plan_it_describes(self, tmp_path: Path) -> None:
        plan = plan_from_rew_dir(REW_FIXTURES, stamp=STAMP)
        write_artifacts(plan, tmp_path / "out", plots=False)
        text = (tmp_path / "out" / ARTIFACT_NAMES["rew_dir"] / "SubFront.rew.txt").read_text()
        assert "REW Filter Settings File" in text
        assert "Filter number, Freq Hz, Gain dB, Q" in text

    def test_the_report_says_where_the_measurements_came_from(self, tmp_path: Path) -> None:
        plan = plan_from_rew_dir(REW_FIXTURES, stamp=STAMP)
        write_artifacts(plan, tmp_path / "out", plots=False)
        markdown = (tmp_path / "out" / ARTIFACT_NAMES["markdown"]).read_text()
        assert "rew-import" in markdown
        for channel in plan.channel_names:
            assert channel in markdown


class TestExportBackToRew:
    """The other half of interop: a minirew measurement, handed back in REW's own format."""

    def test_merge_can_write_its_merged_curves_as_rew_exports(
        self, fixture_session: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        out = tmp_path / "rew-out"
        code = main(
            [
                "merge",
                "--root",
                str(fixture_session.parent),
                "--run-id",
                fixture_session.name,
                "--smoothing",
                "1/6",
                "--rew-out",
                str(out),
            ]
        )
        assert code == 0, capsys.readouterr().err
        written = sorted(out.glob("*.rew-measurement.txt"))
        assert written, "merge --rew-out wrote nothing"
        for path in written:
            # ... and what it wrote reads back as a REW measurement, phase and all.
            again = read_rew_export(path, channels=["L", "SubFront", "SubBack"])
            assert again.transfer.phase_deg is not None
            assert len(again.transfer) > 10
            assert again.export_text().encode("utf-8") == path.read_bytes(), (
                "minirew's own REW export must round-trip byte for byte, like REW's"
            )
        assert "REW exports" in capsys.readouterr().out


class TestCommandLine:
    def test_optimize_from_rew_writes_the_plan_and_exits_zero(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code = main(
            [
                "optimize",
                "--from-rew",
                str(REW_FIXTURES),
                "--out",
                str(tmp_path / "plan-out"),
                "--stamp",
                STAMP,
                "--no-plots",
            ]
        )
        out = capsys.readouterr().out
        assert code == 0, out
        assert "SubFront" in out and "SubBack" in out
        for name in ("plan.json", "report.md", "report.html"):
            assert (tmp_path / "plan-out" / name).is_file()
        assert "REW file(s)" in out

    def test_the_directory_it_writes_is_a_valid_plan(self, tmp_path: Path) -> None:
        assert (
            main(
                [
                    "optimize",
                    "--from-rew",
                    str(REW_FIXTURES),
                    "--out",
                    str(tmp_path / "p"),
                    "--stamp",
                    STAMP,
                ]
            )
            == 0
        )
        assert main(["report", "--check", str(tmp_path / "p")]) == 0

    def test_json_is_machine_readable_and_names_its_source(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code = main(
            [
                "--json",
                "optimize",
                "--from-rew",
                str(REW_FIXTURES),
                "--out",
                str(tmp_path / "json-out"),
                "--stamp",
                STAMP,
                "--no-plots",
            ]
        )
        assert code == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["schema"] == "minirew-optimizer-plan/1"
        assert sorted(payload["channels"]) == ["SubBack", "SubFront"]
        assert payload["totals"]["channels"] == 2
        assert any("REW export" in note for note in payload["notes"])

    def test_a_dry_run_writes_nothing(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        out = tmp_path / "never"
        code = main(["optimize", "--from-rew", str(REW_FIXTURES), "--out", str(out), "--dry-run"])
        assert code == 0
        assert not out.exists()
        assert "REW export" in capsys.readouterr().out

    @pytest.mark.parametrize(
        ("extra", "named"),
        (
            (["--session", "runs/some-run"], "--session"),
            (["--run-id", "some-run"], "--run-id"),
            (["--remote-session", "abc123"], "--session-id"),
            (["--remote", "http://measurement-box:8033"], "--remote"),
        ),
    )
    def test_a_second_source_is_a_refusal_rather_than_a_silent_precedence(
        self, extra: list[str], named: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A plan has one source; a stale `--session` under `--from-rew` would not be honest."""
        code = main(["optimize", "--from-rew", str(REW_FIXTURES), *extra])
        assert code == 2
        error = capsys.readouterr().err
        assert "cannot be combined with" in error and named in error

    def test_a_bad_folder_is_one_line_on_stderr_and_exit_two(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code = main(["optimize", "--from-rew", str(tmp_path / "nowhere")])
        captured = capsys.readouterr()
        assert code == 2
        assert "no REW folder" in captured.err
        assert "\n" not in captured.err.strip(), "a refusal is one line, not a traceback"

    def test_the_rig_used_for_the_names_can_be_a_file(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rig_path = tmp_path / "rig.json"
        rig_path.write_text(
            json.dumps(
                {
                    "name": "subs-only",
                    "channels": [
                        {"name": "SubFront", "output": 6, "kind": "sub", "group": "subs"},
                        {"name": "SubBack", "output": 7, "kind": "sub", "group": "subs"},
                    ],
                    "positions": [{"name": "mlp", "xyz_m": [0.0, 0.0, 1.0]}],
                }
            ),
            encoding="utf-8",
        )
        code = main(
            [
                "--json",
                "optimize",
                "--from-rew",
                str(REW_FIXTURES),
                "--rig",
                str(rig_path),
                "--out",
                str(tmp_path / "out"),
                "--stamp",
                STAMP,
                "--no-plots",
            ]
        )
        assert code == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["totals"]["channels"] == 2
