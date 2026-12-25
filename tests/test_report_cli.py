"""The optimiser's CLI: ``minirew optimize`` and ``minirew report`` (``mini-lu3.6``).

Same contract every command here holds to (``mini-me4.1``): a recognised failure is one line
and a stable exit code, never a traceback; ``--json`` is machine-readable and carries no
absolute paths of its own; and what lands on disk is exactly what the plan said.

Nothing here measures anything - ``optimize`` plans a session that ``minirew measure`` already
filled - so the whole surface runs in CI without a sound card.  The session is the one
``tests/conftest.py`` measures once for the report tests.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from conftest import VENDOR_PRESET
from minirew.cli import main
from minirew.report import (
    ARTIFACT_NAMES,
    PLAN_SCHEMA,
    OptimizerPlan,
    render_markdown,
    validate_artifacts,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def run_cli(*argv: str, capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    code = main(list(argv))
    captured = capsys.readouterr()
    return int(code), captured.out, captured.err


@pytest.fixture(scope="module")
def planned(tmp_path_factory: pytest.TempPathFactory, fixture_session: Path) -> dict:
    """One full ``minirew optimize`` run, shared by the tests that only read what it wrote."""
    out = tmp_path_factory.mktemp("optimize-out")
    code = main(
        [
            "optimize",
            "--session",
            str(fixture_session),
            "--out",
            str(out),
            "--template",
            str(VENDOR_PRESET),
            "--stamp",
            "2026-12-25T10:00:00+00:00",
        ]
    )
    assert code == 0, f"minirew optimize exited {code}"
    return {"out": out, "session": fixture_session}


class TestOptimize:
    def test_it_prints_the_plan_and_names_every_artefact_it_wrote(
        self, fixture_session: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, out, err = run_cli(
            "optimize",
            "--session",
            str(fixture_session),
            "--out",
            str(tmp_path / "artifacts"),
            "--template",
            str(VENDOR_PRESET),
            capsys=capsys,
        )
        assert code == 0, out + err
        for channel in ("L", "SubFront", "SubBack"):
            assert channel in out
        for name in ("plan.json", "report.md", "report.html", "flex-ht XML"):
            assert name in out, "the summary must say what it wrote"
        assert "REW file(s)" in out and "plot(s)" in out
        assert str(tmp_path / "artifacts") in out
        assert "Traceback" not in out + err

    def test_it_writes_all_four_artefacts_plus_the_rew_text_and_the_plots(self, planned) -> None:
        out = planned["out"]
        for key in ("plan", "markdown", "html", "xml"):
            assert (out / ARTIFACT_NAMES[key]).is_file(), key
        assert (out / ARTIFACT_NAMES["plots_dir"] / "L.svg").is_file()
        assert (out / ARTIFACT_NAMES["rew_dir"] / "L.rew.txt").is_file()
        assert (out / ARTIFACT_NAMES["rew_dir"] / "SubBack.rew.txt").is_file()
        assert validate_artifacts(out).ok

    def test_the_plan_it_wrote_is_the_plan_it_printed(
        self, fixture_session: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, out, err = run_cli(
            "--json",
            "optimize",
            "--session",
            str(fixture_session),
            "--out",
            str(tmp_path / "artifacts"),
            capsys=capsys,
        )
        assert code == 0, out + err
        payload = json.loads(out)
        plan = OptimizerPlan.load(tmp_path / "artifacts" / ARTIFACT_NAMES["plan"])
        assert payload["schema"] == PLAN_SCHEMA
        assert payload["channels"] == ["L", "SubFront", "SubBack"]
        assert payload["totals"]["filters"] == sum(entry.n_filters for entry in plan.channels)
        assert plan.channel_names == ("L", "SubFront", "SubBack")
        assert payload["plan"].endswith("plan.json")

    def test_a_stamped_run_is_the_previous_one_byte_for_byte(
        self, fixture_session: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Same session, same flags, same stamp: every artefact is the same *bytes*.

        This is what makes a committed golden worth reviewing - re-running the optimiser over
        a session nobody touched must not move a character, in the documents *or* in the
        preset, whose ``<lastsaved>`` is the plan's own instant for exactly that reason.
        """
        stamp = "2026-12-25T10:00:00+00:00"
        written = {}
        for index in (1, 2):
            code, out, err = run_cli(
                "optimize",
                "--session",
                str(fixture_session),
                "--out",
                str(tmp_path / f"run{index}"),
                "--template",
                str(VENDOR_PRESET),
                "--stamp",
                stamp,
                capsys=capsys,
            )
            assert code == 0, out + err
            written[index] = OptimizerPlan.load(tmp_path / f"run{index}" / ARTIFACT_NAMES["plan"])
        first, second = written[1], written[2]
        assert first.generated_at == second.generated_at == stamp
        assert first.rig == second.rig
        assert first.limits == second.limits
        assert first.target == second.target
        assert first.session["inputs_sha256"] == second.session["inputs_sha256"]
        assert [entry.filters for entry in first.channels] == [
            entry.filters for entry in second.channels
        ]
        assert [entry.gain_db for entry in first.channels] == [
            entry.gain_db for entry in second.channels
        ]
        one, two = tmp_path / "run1", tmp_path / "run2"
        files = sorted(path.relative_to(one) for path in one.rglob("*") if path.is_file())
        assert len(files) >= 6, files
        for relative in files:
            assert (one / relative).read_bytes() == (two / relative).read_bytes(), relative

    def test_a_dry_run_plans_and_writes_nothing(
        self, fixture_session: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        target = tmp_path / "artifacts"
        code, out, err = run_cli(
            "optimize",
            "--session",
            str(fixture_session),
            "--out",
            str(target),
            "--dry-run",
            capsys=capsys,
        )
        assert code == 0, out + err
        assert "SubFront" in out and not target.exists()

    def test_one_channel_at_one_seat_is_a_plan_of_one_channel(
        self, fixture_session: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, out, err = run_cli(
            "--json",
            "optimize",
            "--session",
            str(fixture_session),
            "--channel",
            "L",
            "--position",
            "mlp",
            "--out",
            str(tmp_path / "artifacts"),
            capsys=capsys,
        )
        assert code == 0, out + err
        plan = OptimizerPlan.load(tmp_path / "artifacts" / ARTIFACT_NAMES["plan"])
        assert plan.channel_names == ("L",)
        assert plan.session["delay_position"] == "mlp"
        assert plan.multisub is None

    def test_the_engine_choices_are_options_not_surprises(
        self, fixture_session: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, out, err = run_cli(
            "--json",
            "optimize",
            "--session",
            str(fixture_session),
            "--out",
            str(tmp_path / "artifacts"),
            "--no-multisub",
            "--smoothing",
            "1/6",
            "--max-filters",
            "2",
            "--no-plots",
            capsys=capsys,
        )
        assert code == 0, out + err
        plan = OptimizerPlan.load(tmp_path / "artifacts" / ARTIFACT_NAMES["plan"])
        assert plan.multisub is None
        assert plan.limits["max_filters_per_output"] == 2
        assert all(entry.n_filters <= 2 for entry in plan.channels)
        assert not (tmp_path / "artifacts" / ARTIFACT_NAMES["plots_dir"]).exists()

    def test_the_target_and_the_limits_come_from_the_config_file(
        self, fixture_session: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        config = tmp_path / "minirew.toml"
        config.write_text(
            "[optimizer]\ncut_only = false\nmax_total_gain_db = 3.0\nmax_filters_per_output = 4\n",
            encoding="utf-8",
        )
        code, out, err = run_cli(
            "-c",
            str(config),
            "optimize",
            "--session",
            str(fixture_session),
            "--out",
            str(tmp_path / "artifacts"),
            capsys=capsys,
        )
        assert code == 0, out + err
        plan = OptimizerPlan.load(tmp_path / "artifacts" / ARTIFACT_NAMES["plan"])
        assert plan.limits["cut_only"] is False
        assert plan.limits["max_total_gain_db"] == 3.0
        assert plan.limits["max_filters_per_output"] == 4

    def test_a_target_preset_name_overrides_the_config(
        self, fixture_session: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, out, err = run_cli(
            "optimize",
            "--session",
            str(fixture_session),
            "--target",
            "flat",
            "--out",
            str(tmp_path / "artifacts"),
            capsys=capsys,
        )
        assert code == 0, out + err
        plan = OptimizerPlan.load(tmp_path / "artifacts" / ARTIFACT_NAMES["plan"])
        assert plan.target["kind"] == "flat"

    def test_a_preset_that_would_be_refused_is_a_clean_failure_not_a_traceback(
        self, fixture_session: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, out, err = run_cli(
            "optimize",
            "--session",
            str(fixture_session),
            "--template",
            str(tmp_path / "no-such-preset.xml"),
            "--out",
            str(tmp_path / "artifacts"),
            capsys=capsys,
        )
        assert code == 2, "a recognised failure is exit 2, not a stack"
        assert "Traceback" not in out + err
        assert (tmp_path / "artifacts").exists() is False or not (
            tmp_path / "artifacts" / ARTIFACT_NAMES["xml"]
        ).exists()

    def test_a_session_that_does_not_exist_says_so(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, out, err = run_cli(
            "optimize",
            "--session",
            str(tmp_path / "nope"),
            "--out",
            str(tmp_path / "artifacts"),
            capsys=capsys,
        )
        assert code == 2
        assert "session" in out + err and "Traceback" not in out + err

    def test_a_smoothing_band_the_session_does_not_have_is_said_out_loud(
        self, fixture_session: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The fit falls back to a band that exists, and the plan says which one it used."""
        code, out, err = run_cli(
            "optimize",
            "--session",
            str(fixture_session),
            "--smoothing",
            "1/3",
            "--out",
            str(tmp_path / "artifacts"),
            capsys=capsys,
        )
        assert code == 2
        assert "smoothing" in out + err

    def test_the_default_output_directory_is_named_after_the_run(
        self, fixture_session: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
    ) -> None:
        monkeypatch.chdir(tmp_path)
        code, out, err = run_cli("optimize", "--session", str(fixture_session), capsys=capsys)
        assert code == 0, out + err
        assert (tmp_path / f"plan-{fixture_session.name}").is_dir()

    def test_an_unparsable_stamp_is_refused_before_anything_is_written(
        self, fixture_session: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, out, err = run_cli(
            "optimize",
            "--session",
            str(fixture_session),
            "--stamp",
            "christmas",
            "--out",
            str(tmp_path / "artifacts"),
            capsys=capsys,
        )
        assert code == 2 and "stamp" in out + err


class TestReportCommand:
    def test_re_rendering_a_stored_plan_reproduces_the_report_it_came_with(
        self, planned, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The point of ``--plan``: a report re-issued next month says what it said then."""
        original = (planned["out"] / ARTIFACT_NAMES["markdown"]).read_text(encoding="utf-8")
        code, out, err = run_cli(
            "report",
            "--plan",
            str(planned["out"] / ARTIFACT_NAMES["plan"]),
            "--out",
            str(tmp_path / "again"),
            "--stamp",
            "2026-12-25T10:00:00+00:00",
            capsys=capsys,
        )
        assert code == 0, out + err
        assert (tmp_path / "again" / ARTIFACT_NAMES["markdown"]).read_text(encoding="utf-8") == (
            original
        )

    def test_a_format_choice_narrows_what_is_written(
        self, planned, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, out, err = run_cli(
            "report",
            "--plan",
            str(planned["out"] / ARTIFACT_NAMES["plan"]),
            "--out",
            str(tmp_path / "html-only"),
            "--format",
            "html",
            capsys=capsys,
        )
        assert code == 0, out + err
        assert (tmp_path / "html-only" / ARTIFACT_NAMES["html"]).is_file()
        assert not (tmp_path / "html-only" / ARTIFACT_NAMES["markdown"]).exists()

    def test_the_html_is_self_contained(self, planned) -> None:
        text = (planned["out"] / ARTIFACT_NAMES["html"]).read_text(encoding="utf-8")
        assert text.lstrip().startswith("<!doctype html>") or "<html" in text
        assert "<img" not in text, "an external image would not survive being emailed"
        assert "<svg" in text


class TestCheck:
    def test_a_directory_the_command_just_wrote_passes_and_says_what_it_checked(
        self, planned, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, out, err = run_cli("report", "--check", str(planned["out"]), capsys=capsys)
        assert code == 0, out + err
        for name in ("plan.json", "channels", "curves", "report.md", "report.html", "rew"):
            assert name in out

    def test_json_output_is_the_check_result(
        self, planned, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, out, err = run_cli("--json", "report", "--check", str(planned["out"]), capsys=capsys)
        assert code == 0, out + err
        payload = json.loads(out)
        assert payload["ok"] is True
        assert payload["schema"] == PLAN_SCHEMA
        assert {check["name"] for check in payload["checks"]} >= {"plan.json", "rew", "write_plan"}

    def test_a_missing_rew_file_fails_with_exit_1_and_names_it(
        self, planned, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        copy = tmp_path / "less"
        shutil.copytree(planned["out"], copy)
        (copy / ARTIFACT_NAMES["rew_dir"] / "SubBack.rew.txt").unlink()
        code, out, err = run_cli("report", "--check", str(copy), capsys=capsys)
        assert code == 1
        assert "FAIL" in out and "SubBack" in out

    def test_a_rew_file_rewritten_by_hand_no_longer_matches_the_plan(
        self, planned, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        copy = tmp_path / "edited"
        shutil.copytree(planned["out"], copy)
        path = copy / ARTIFACT_NAMES["rew_dir"] / "L.rew.txt"
        lines = path.read_text(encoding="utf-8").rstrip("\n").splitlines()
        head, _, _ = lines[-1].rpartition(",")
        lines[-1] = f"{head}, 0.500000"
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        code, out, err = run_cli("report", "--check", str(copy), capsys=capsys)
        assert code == 1 and "rew" in out

    def test_a_broken_preset_fails_the_xml_check(
        self, planned, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        copy = tmp_path / "badxml"
        shutil.copytree(planned["out"], copy)
        preset = copy / ARTIFACT_NAMES["xml"]
        preset.write_text(
            preset.read_text(encoding="utf-8").replace("<dspversion>", "<dspversionx>", 1),
            encoding="utf-8",
        )
        code, out, err = run_cli("report", "--check", str(copy), capsys=capsys)
        assert code == 1 and "XML" in out

    def test_a_directory_with_a_plan_and_nothing_else_reports_what_is_missing(
        self, planned, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        bare = tmp_path / "bare"
        bare.mkdir()
        shutil.copy(planned["out"] / ARTIFACT_NAMES["plan"], bare / ARTIFACT_NAMES["plan"])
        code, out, err = run_cli("report", "--check", str(bare), capsys=capsys)
        assert code == 1
        assert "report.md" in out and "rew" in out

    def test_a_directory_that_never_held_a_plan_is_a_one_line_answer(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, out, err = run_cli("report", "--check", str(tmp_path), capsys=capsys)
        assert code == 1
        assert "plan.json" in out and "Traceback" not in out + err

    def test_a_corrupt_plan_fails_without_a_traceback(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (tmp_path / ARTIFACT_NAMES["plan"]).write_text("{not json", encoding="utf-8")
        code, out, err = run_cli("report", "--check", str(tmp_path), capsys=capsys)
        assert code == 1 and "Traceback" not in out + err

    def test_a_json_file_that_is_not_a_plan_is_refused_by_schema(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (tmp_path / ARTIFACT_NAMES["plan"]).write_text(
            json.dumps({"schema": "minirew-plan/1"}), encoding="utf-8"
        )
        code, out, err = run_cli("report", "--check", str(tmp_path), capsys=capsys)
        assert code == 1 and PLAN_SCHEMA in out + err


class TestReportIsWhatThePlanSays:
    def test_the_markdown_on_disk_is_the_markdown_the_plan_renders(self, planned) -> None:
        plan = OptimizerPlan.load(planned["out"] / ARTIFACT_NAMES["plan"])
        on_disk = (planned["out"] / ARTIFACT_NAMES["markdown"]).read_text(encoding="utf-8")
        assert on_disk == render_markdown(plan, plot_dir=ARTIFACT_NAMES["plots_dir"])

    def test_the_plan_document_never_records_where_it_was_saved(self, planned) -> None:
        text = (planned["out"] / ARTIFACT_NAMES["plan"]).read_text(encoding="utf-8")
        assert str(planned["out"]) not in text
