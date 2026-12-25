"""The console's JavaScript, executed by node and asserted from Python.

The front end has no build step and no npm install, which is a good trade for a tool that
has to work offline - but it also means nothing would otherwise *run* the logic in the
scripts, and "it's only a page" is how a rig editor ends up quietly dropping a field.  So
the pure parts of the scripts export themselves for node, ``scripts/dev/web_js_checks.js``
drives them, and the assertions live here in the same language as the rest of the suite.

What is checked, and why it would hurt:

* the reference sweeps in ``rigform.js`` are the ones :mod:`minirew.signals` plays, so the
  editor cannot offer a sweep the measurement code would reject;
* a rig document survives form → rig → form with the fields the form does not show
  (``alignment``, ``calibration_file``) intact and a second pass unchanged;
* the live reducer ends up in the right place for a full transcript including a replayed
  event after a reconnect, and rebuilds the same table from a session resource;
* the plot's log/dB mapping: ends of the axis, clamping, a flat curve not dividing by zero.

The whole file skips if node is not installed (the tests are a bonus, not a dependency).
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from minirew.rig import default_channels
from minirew.server import web
from minirew.signals import SweepSpec

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "dev" / "web_js_checks.js"


def node_report() -> dict[str, Any]:
    result = subprocess.run(
        ["node", str(SCRIPT)], capture_output=True, text=True, timeout=120, check=False
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@pytest.fixture(scope="module")
def report() -> dict[str, Any]:
    return node_report()


class TestScriptsParse:
    @pytest.mark.parametrize("name", sorted(path.name for path in web.STATIC_DIR.glob("*.js")))
    def test_every_script_is_valid_javascript(self, name: str) -> None:
        result = subprocess.run(
            ["node", "--check", str(web.STATIC_DIR / name)],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert result.returncode == 0, f"{name}: {result.stderr}"

    def test_the_pure_scripts_export_themselves_for_node(self) -> None:
        for name in ("api.js", "rigform.js", "plot.js", "session.js", "planview.js"):
            text = (web.STATIC_DIR / name).read_text(encoding="utf-8")
            assert "module.exports" in text, f"{name} cannot be required by a test"
        # ui.js is the DOM glue: it is only syntax-checked, never imported headlessly
        assert "document" in (web.STATIC_DIR / "ui.js").read_text(encoding="utf-8")

    def test_the_check_script_exists_where_the_make_target_says(self) -> None:
        assert SCRIPT.is_file()


class TestSweepDefaults:
    def test_the_editors_reference_sweeps_are_the_ones_the_code_plays(self, report: dict) -> None:
        """One table in JS, one in Python: they must say the same thing."""
        expected = {}
        for kind in ("satellite", "sub", "full"):
            spec = SweepSpec.for_kind(kind)
            expected[kind] = {
                "fstart": float(spec.fstart),
                "fend": float(spec.fend),
                "duration_s": float(spec.duration_s),
                "level_dbfs": float(spec.level_dbfs),
            }
        assert report["kindSweeps"] == expected

    def test_the_default_channels_sweep_inside_their_kinds_band(self, report: dict) -> None:
        sweeps = report["kindSweeps"]
        for channel in default_channels():
            band = sweeps[channel.kind]
            assert channel.default_sweep().fstart == pytest.approx(band["fstart"])
            assert channel.default_sweep().fend == pytest.approx(band["fend"])


class TestRigForm:
    def test_the_form_round_trips_without_losing_the_rig(self, report: dict) -> None:
        round_trip = report["roundTrip"]
        assert round_trip["name"] == "my-rig"
        assert round_trip["min_snr_db"] == 24, "a typed number has to land as a number"
        assert round_trip["smoothing"] == ["1/6"]
        # fields the form does not show must be carried through untouched
        assert round_trip["alignmentPreserved"] == "self"
        assert round_trip["calibrationPreserved"] == "umik.txt"
        assert round_trip["stable"], "a second pass through the form changed the rig"
        assert round_trip["subSweep"] == report["kindSweeps"]["sub"]

    def test_the_rows_are_the_table_the_editor_draws(self, report: dict) -> None:
        assert [row["name"] for row in report["channelRows"]] == ["L", "SubFront"]
        assert report["channelRows"][1]["output"] == 6
        assert report["channelRows"][1]["fend"] == 150
        assert [row["name"] for row in report["positionRows"]] == ["mlp", "left"]
        assert report["positionRows"][0]["z"] == 1.1

    def test_a_clean_rig_has_no_problems_and_a_broken_one_names_them(self, report: dict) -> None:
        assert report["problems"] == []
        text = "\n".join(report["brokenProblems"])
        assert "name" in text
        assert "unique" in text
        assert "output number" in text
        assert "Nyquist" in text

    def test_new_and_added_rows_are_thing_a_user_can_save(self, report: dict) -> None:
        assert report["blank"] == [["L", 1], ["R", 2]]
        added = report["emptyChannel"]
        assert added["name"] == "CH4" and added["output"] == 4
        assert added["sweep"] == report["kindSweeps"]["satellite"]
        assert "sub" in report["describe"] and "4 sweeps" in report["describe"]

    def test_the_session_bodies_are_what_the_api_accepts(self, report: dict) -> None:
        bodies = report["sessionBodies"]
        assert "channels" not in bodies["all"], "measure all means the profile's own channels"
        assert bodies["one"]["channels"] == ["L"]
        assert bodies["retry"]["level_dbfs"] == -26 and bodies["retry"]["run_id"] == "redo-1"
        assert "level_dbfs" not in bodies["blankLevel"], "an empty level box means 'not set'"
        assert "positions" not in bodies["blankLevel"]

    def test_the_bodies_the_form_builds_validate_against_the_server(self, report: dict) -> None:
        """`SessionRequest` is `extra="forbid"`: a stray key would be a 422 at runtime."""
        from minirew.server.sessions import SessionRequest

        allowed = set(SessionRequest.model_fields)
        for name, body in report["sessionBodies"].items():
            assert set(body) <= allowed, f"{name} posts keys the API forbids: {set(body) - allowed}"


class TestLiveReducer:
    def test_a_full_transcript_lands_in_the_right_place(self, report: dict) -> None:
        replay = report["replay"]
        assert replay["status"] == "completed_with_errors"
        assert replay["terminal"] is True
        assert replay["percent"] == 100
        assert replay["order"] == ["L@mlp", "SubFront@mlp"]
        assert replay["effects"][-1] == "done"
        assert replay["counts"] == {"total": 2, "done": 1, "bad": 1}

    def test_a_replayed_event_after_a_reconnect_does_not_double_count(self, report: dict) -> None:
        replay = report["replay"]
        assert replay["logLength"] == 8, "every event belongs in the log, replay included"
        assert replay["counts"]["done"] == 1, "the duplicate job_done must not add a second job"

    def test_a_failed_job_shows_its_verdict_and_its_advice(self, report: dict) -> None:
        rows = {row["job"]: row for row in report["replay"]["rows"]}
        assert rows["L@mlp"]["verdict"] == "ok"
        assert rows["L@mlp"]["peak"] == -18.2
        assert rows["SubFront@mlp"]["verdict"] == "failed"
        assert "error" in rows["SubFront@mlp"]["note"]

    def test_a_refresh_rebuilds_the_same_table_from_the_resource(self, report: dict) -> None:
        rebuilt = report["rebuilt"]
        assert rebuilt["order"] == ["L@mlp", "R@mlp"]
        assert rebuilt["verdicts"] == ["clipped", "ok"]


class TestPlotMaths:
    def test_the_frequency_axis_is_1_2_5_per_decade(self, report: dict) -> None:
        assert report["plot"]["ticks"] == [20, 50, 100, 200, 500, 1000, 2000, 5000, 10000, 20000]
        assert report["plot"]["labels"] == [
            "20",
            "50",
            "100",
            "200",
            "500",
            "1k",
            "2k",
            "5k",
            "10k",
            "20k",
        ]

    def test_the_axis_ends_are_the_axis_ends(self, report: dict) -> None:
        left, middle, right = report["plot"]["xEnds"]
        assert left < middle < right
        assert report["plot"]["xClamped"] == left, "out-of-band input must not draw off-canvas"
        top, bottom = report["plot"]["yTopBottom"]
        assert top < bottom, "dB increases upwards on the screen too"

    def test_a_flat_curve_does_not_break_the_db_axis(self, report: dict) -> None:
        flat = report["plot"]["boundsFlat"]
        assert flat["span"] >= 12 and flat["step"] > 0 and flat["hi"] > flat["lo"]
        bounds = report["plot"]["bounds"]
        assert bounds["hi"] >= 3 and bounds["lo"] <= -34, "the curve must fit inside its own axis"
        assert bounds["hi"] - bounds["lo"] == bounds["span"]
        assert bounds["span"] % bounds["step"] == 0, "grid lines must be whole"

    def test_the_time_axis_has_a_readable_step(self, report: dict) -> None:
        assert report["plot"]["msStep"] == 50
        assert report["plot"]["xMs"] > 300


class TestFormatters:
    def test_numbers_are_said_one_way_everywhere(self, report: dict) -> None:
        assert report["format"]["num"] == ["75.1", "-", "-", "-"]
        assert report["format"]["signed"] == ["+2.5", "-2.5", "-"]
        assert report["format"]["hz"] == ["20", "999", "1.2k", "20k"]
        assert report["format"]["bytes"] == ["512 B", "2 kB", "3.0 MB", ""]
        assert report["format"]["plural"] == ["1 sweep", "3 sweeps"]

    def test_an_api_error_says_what_the_server_said(self, report: dict) -> None:
        assert report["format"]["describe"] == "nope [not_found]"

    def test_the_token_store_holds_and_clears_in_memory_when_there_is_no_browser(
        self, report: dict
    ) -> None:
        assert report["tokenStore"] == {"stored": "abc", "cleared": ""}


class TestPlanView:
    """`planview.js` - the arithmetic behind the optimiser screen (mini-pep.3).

    These are the numbers an operator decides on: which filters were chosen, how much
    headroom they cost, which download is the preset, and whether the room agreed with the
    plan.  All of it is arithmetic on the plan document, so all of it can be wrong quietly -
    hence being pinned here rather than eyeballed in a browser.
    """

    def test_the_totals_the_screen_shows_are_the_documents_own(self, report: dict) -> None:
        """Stated totals and re-derived ones agree, so a stale summary cannot survive."""
        stated = report["plan"]["totals"]
        derived = report["plan"]["derived"]
        assert stated["filters"] == derived["filters"]
        assert stated["total_cut_db"] == pytest.approx(derived["total_cut_db"])
        assert stated["total_boost_db"] == pytest.approx(derived["total_boost_db"])
        assert derived["worst_rms_after_db"] is None, "derived from filters alone, no metrics"

    def test_boost_is_what_headroom_means_and_cut_is_not(self, report: dict) -> None:
        headroom = report["plan"]["headroom"]
        assert headroom["boost_db"] == pytest.approx(2.5)
        assert headroom["cut_db"] == pytest.approx(8.02)
        assert headroom["cap_db"] == 18
        assert headroom["used_pct"] == 14, "2.5 dB of an 18 dB cap"
        assert headroom["over"] is False
        # with no cap in the document the screen says "unknown", not "free"
        assert report["plan"]["headroomNoCap"]["cap_db"] is None
        assert report["plan"]["headroomNoCap"]["used_pct"] == 0

    def test_every_filter_is_a_cut_or_a_boost_by_its_sign(self, report: dict) -> None:
        assert [row[1] for row in report["plan"]["filters"]] == ["cut", "boost", "cut"]
        assert report["plan"]["filters"][0][2] == "273 Hz -5.02 dB Q1.89"
        assert report["plan"]["filters"][1][3] == "dip", "the plan's own purpose survives"
        assert report["plan"]["emptyFilterRow"] == []
        per_channel = {row[0]: row for row in report["plan"]["channels"]}
        assert per_channel["L"][3] == pytest.approx(-8.02) and per_channel["L"][4] == pytest.approx(
            2.5
        )
        assert per_channel["SubFront"][2] == 0, "a channel with no filters has nothing to sum"

    def test_a_channel_row_carries_what_a_card_draws(self, report: dict) -> None:
        left = dict(
            zip(
                (
                    "channel",
                    "output",
                    "n",
                    "cut",
                    "boost",
                    "crossover",
                    "delay",
                    "rms_before",
                    "rms_after",
                ),
                report["plan"]["channels"][0],
                strict=True,
            )
        )
        assert left["crossover"] == "LR4 @ 100 Hz"
        assert left["delay"] == 12.0
        assert left["rms_before"] > left["rms_after"], "the fit is supposed to help"

    def test_the_constraint_chips_echo_the_limits_that_ran(self, report: dict) -> None:
        chips = dict(report["plan"]["constraints"])
        assert chips["filters/output"] == "6"
        assert chips["cut-only"] == "no"
        assert chips["band"] == "300\u20133k Hz"
        assert chips["sub pair"] == "one PEQ"

    def test_the_download_row_offers_everything_that_exists_and_nothing_that_does_not(
        self, report: dict
    ) -> None:
        links = report["plan"]["links"]
        assert [row[0] for row in links] == ["plan", "report", "html", "xml", "rew"]
        # the name a download is saved under is the content-addressed one the server offered
        assert [row[2] for row in links] == [
            "plan-aaaa.json",
            "report-bbbb.md",
            "report-cccc.html",
            "flex-ht-settings-gggg.xml",
            "L.rew-dddd.txt",
        ]
        assert "xml" not in report["plan"]["linksWithoutXml"], "no template, no preset button"
        assert "plot:L" not in [row[0] for row in links], "plots are not a download button"
        has_plan, has_xml, rew, plots, other = report["plan"]["artefactGroups"]
        assert (has_plan, has_xml, rew, plots) == (True, True, 1, 1)
        assert other == ["meta"], "provenance is not a download a user is offered"

    def test_the_plot_adds_the_measured_post_eq_curve_only_after_a_verification(
        self, report: dict
    ) -> None:
        assert [row[0] for row in report["plan"]["series"]] == [
            "measured",
            "target",
            "predicted post-EQ",
        ]
        assert [row[0] for row in report["plan"]["seriesVerified"]] == [
            "measured",
            "target",
            "predicted post-EQ",
            "measured post-EQ",
        ]
        # a verification row without curves of its own falls back to the plan's, never blanks
        assert [row["name"] for row in report["plan"]["seriesNoCurves"]] == ["measured", "target"]

    def test_the_constraint_form_posts_what_the_api_accepts(self, report: dict) -> None:
        """`OptimizeRequest`/`VerifyRequest` are `extra="forbid"`: a stray key is a 422."""
        from minirew.server.plans import OptimizeRequest, VerifyRequest

        optimize = report["plan"]["optimizeBody"]
        assert set(optimize) <= set(OptimizeRequest.model_fields), set(optimize) - set(
            OptimizeRequest.model_fields
        )
        assert optimize["max_filters"] is None if "max_filters" in optimize else True
        assert "max_filters" not in optimize, "an empty box means the config's number"
        assert optimize["min_frequency_hz"] == 300 and optimize["cut_only"] is False
        assert optimize["plots"] is False and optimize["with_multisub"] is True
        assert optimize["channels"] == ["L"]
        assert "template_xml" not in optimize and "target" not in optimize

        verify = report["plan"]["verifyBody"]
        assert set(verify) <= set(VerifyRequest.model_fields)
        assert verify == {"session_id": "room-2", "tolerance_db": 1.5}
        assert report["plan"]["verifyBodyBlank"] == {}, "no session means do not post"

    def test_the_form_refuses_the_mistakes_it_can_see(self, report: dict) -> None:
        problems = " ".join(report["plan"]["problems"])
        assert "session" in problems
        assert "frequency range" in problems
        assert "filter count" in problems
        assert report["plan"]["problemsClean"] == []

    def test_a_verdict_the_server_invented_degrades_to_a_warning(self, report: dict) -> None:
        kinds = dict(report["plan"]["verdicts"])
        assert kinds["as-planned"] == "ok"
        assert kinds["worse"] == "bad"
        assert kinds["made-up"] == "warn", "an unknown verdict is a warning, never a crash"

    def test_a_verification_row_becomes_a_sentence_of_numbers(self, report: dict) -> None:
        assert report["plan"]["verificationRows"] == [["L", "as-planned"], ["SubFront", "no-fit"]]
        assert report["plan"]["verificationSummary"]["verdict"] == "as-planned"
        assert report["plan"]["verdictNumbers"] == [
            "measured 4.32 dB",
            "predicted 3.90 dB",
            "measured post-EQ 4.00 dB",
            "promise kept -0.10 dB",
            "delivered +0.32 dB",
        ]
