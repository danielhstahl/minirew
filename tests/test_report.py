"""The optimiser's output: the plan document, the four artefacts, the REW text (``mini-lu3.6``).

Four things are pinned here, in four groups:

* **the document** - ``plan.json``'s schema tag, the fact that every channel states its gain,
  delay, PEQ and crossover, that the inputs it was fitted to are hashed, and that writing and
  reading it is a round trip;
* **the goldens** - the plan and the report for the fixture session (``tests/conftest.py``),
  compared with a numeric tolerance: a fitted filter is the output of a bounded least-squares
  solve, so the shape of an answer is the contract, not its last decimal
  (``scripts/dev/report_goldens.py`` re-records them);
* **the REW text** - byte-exact against its golden, and re-imported through the biquad codec
  to the same coefficients it was written from, which is the claim ``minidsp-rs`` cares about;
* **the artefacts** - that all four get written from a fake-audio session, that the preset
  they include validates with the Flex HT reader, and that :func:`validate_artifacts` - the
  step CI runs - actually fails when one of them is wrong.
"""

from __future__ import annotations

import json
import math
import re
import shutil
from pathlib import Path
from typing import Any

import pytest

from minirew.bassmgmt import plan_from_rig
from minirew.config import AppConfig
from minirew.errors import PlanningError
from minirew.minidsp.biquads import peaking
from minirew.minidsp.config_write import WritePlan
from minirew.minidsp.inspection import validate_file
from minirew.optimizer import PeqFilter
from minirew.report import (
    ARTIFACT_NAMES,
    PLAN_SCHEMA,
    REW_PEQ_HEADER,
    WALL_CLOCK_KEYS,
    OptimizerPlan,
    PlanChannel,
    biquad_agreement,
    decimate,
    digest_inputs,
    parse_rew_peq_text,
    plan_from_session,
    plan_summary,
    plan_table,
    read_rew_peq_file,
    render_html,
    render_markdown,
    rew_peq_text,
    validate_artifacts,
    write_artifacts,
)

REPO = Path(__file__).resolve().parents[1]
GOLDEN = REPO / "tests" / "golden" / "report"
VENDOR_PRESET = REPO / "tests" / "fixtures" / "minidsp" / "Flex HTx-settings-2.xml"
STAMP = "2026-12-25T10:00:00+00:00"


# =====================================================================================
# numeric-tolerance comparison against the goldens
# =====================================================================================

#: Anything that reads as a decimal number, in JSON or in a printed table.
_NUMBER = re.compile(r"-?\d+\.\d+(?:[eE][-+]?\d+)?")
#: An absolute path in a rendered report (the session directory is the only one it prints).
_PATH = re.compile(r"(?<![\w])/[^\s`|]+")


def portable(text: str) -> str:
    """Blank out absolute paths, so a golden recorded on one machine compares on another."""
    return _PATH.sub("<session>", text)


def portable_json(document: dict[str, Any]) -> dict[str, Any]:
    """The same idea for the plan document: the session's two path fields become ``<session>``."""
    session = document.setdefault("session", {})
    for key in ("root", "dir"):
        if key in session:
            session[key] = "<session>"
    return document


#: A sha256 (or its printed prefix), and an ISO-8601 instant: both are properties of *this*
#: measurement run, so a golden recorded from another session cannot and should not repeat them.
_SHA = re.compile(r"\b[0-9a-f]{12,64}\b")
_ISO = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:\+00:00|Z)?")


def stabilise(document: Any) -> Any:
    """Hashes and instants replaced by placeholders - the parts of a plan that are per-session.

    The plan hashes the measurements it was fitted to (that is the point of it), and it
    records when the run was created.  A golden recorded from a *different* measurement of the
    same synthetic world therefore differs in exactly those two kinds of value, and only in
    those: everything the engines decided has to agree.
    """
    if isinstance(document, str):
        return _ISO.sub("<time>", _SHA.sub("<hash>", document))
    if isinstance(document, dict):
        return {key: stabilise(value) for key, value in document.items()}
    if isinstance(document, list):
        return [stabilise(item) for item in document]
    return document


def copy_artifacts(artifacts, destination: Path) -> Path:
    """A writable copy of a written artefact set, for the tests that break things."""
    destination.mkdir(parents=True, exist_ok=True)
    for path in sorted(artifacts.out.rglob("*")):
        target = destination / path.relative_to(artifacts.out)
        if path.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(path, target)
    return destination


def _split_numbers(text: str) -> tuple[list[str], list[float]]:
    """A text's non-numeric skeleton plus its numbers, for a tolerant text compare."""
    numbers = [float(match.group()) for match in _NUMBER.finditer(text)]
    skeleton = _NUMBER.sub("#", text)
    return skeleton, numbers


def assert_text_close(got: str, want: str, *, where: str = "text") -> None:
    """Same words, same order, same lines; numbers within a tolerance.

    The tolerance is ``max(0.02, 1e-3 * |value|)``: the plan publishes Hz to 3 dp and dB to
    2 dp, and a refit on another numpy/scipy can move the digit below the one that is
    published.  Nothing that a human or a machine reads as a *different number* gets through.
    """
    got_lines, want_lines = got.splitlines(), want.splitlines()
    assert len(got_lines) == len(want_lines), (
        f"{where}: {len(got_lines)} lines, the golden has {len(want_lines)}\n"
        + "\n".join(
            f"  {index}: {a!r} != {b!r}"
            for index, (a, b) in enumerate(zip(got_lines, want_lines, strict=False))
            if a != b
        )[:2000]
    )
    for index, (one, other) in enumerate(zip(got_lines, want_lines, strict=True), start=1):
        skeleton_a, numbers_a = _split_numbers(one)
        skeleton_b, numbers_b = _split_numbers(other)
        assert skeleton_a == skeleton_b, f"{where}:{index}: {one!r} != {other!r}"
        for left, right in zip(numbers_a, numbers_b, strict=True):
            assert abs(left - right) <= max(0.02, abs(right) * 1e-3), (
                f"{where}:{index}: {left} vs {right} in {one!r}"
            )


def assert_json_close(got: Any, want: Any, *, where: str = "$") -> None:
    """Same shape, same keys, same strings; numbers within the same tolerance as above."""
    if isinstance(want, dict):
        assert isinstance(got, dict), f"{where}: expected an object, got {type(got).__name__}"
        assert set(got) == set(want), (
            f"{where}: keys differ (only in got: {sorted(set(got) - set(want))}, "
            f"only in golden: {sorted(set(want) - set(got))})"
        )
        for key in want:
            assert_json_close(got[key], want[key], where=f"{where}.{key}")
        return
    if isinstance(want, list):
        assert isinstance(got, list), f"{where}: expected an array"
        assert len(got) == len(want), f"{where}: {len(got)} items, golden has {len(want)}"
        for index, (one, other) in enumerate(zip(got, want, strict=True)):
            assert_json_close(one, other, where=f"{where}[{index}]")
        return
    if isinstance(want, bool) or want is None or isinstance(want, str):
        assert got == want, f"{where}: {got!r} != {want!r}"
        return
    if isinstance(want, (int, float)):
        assert isinstance(got, (int, float)), f"{where}: {got!r} is not a number"
        assert abs(float(got) - float(want)) <= max(0.02, abs(float(want)) * 1e-3), (
            f"{where}: {got} vs {want}"
        )
        return
    raise AssertionError(f"{where}: cannot compare {type(want).__name__}")


# =====================================================================================
# the plan document
# =====================================================================================


class TestPlanDocument:
    def test_the_schema_tag_is_pinned(self, report_plan) -> None:
        assert report_plan.schema == PLAN_SCHEMA == "minirew-optimizer-plan/1"
        assert report_plan.to_json_dict()["schema"] == PLAN_SCHEMA

    def test_the_document_names_its_session_and_hashes_its_inputs(self, report_plan) -> None:
        session = report_plan.session
        assert session["run_id"] == "fixture"
        assert session["measurements"] == 6
        assert sorted(session["positions"]) == ["mlp", "seat-2"]
        assert session["inputs"], "no input files were hashed"
        assert session["inputs_sha256"] == digest_inputs(session["inputs"])
        paths = {entry["path"] for entry in session["inputs"]}
        assert "manifest.json" in paths and "state.json" in paths
        assert any(name.endswith("fr.csv") for name in paths)

    def test_an_input_hash_is_the_file_it_claims_to_be(self, report_plan, fixture_session) -> None:
        entry = next(
            item for item in report_plan.session["inputs"] if item["path"].endswith("fr.csv")
        )
        import hashlib

        digest = hashlib.sha256((fixture_session / entry["path"]).read_bytes()).hexdigest()
        assert entry["sha256"] == digest
        assert entry["bytes"] == (fixture_session / entry["path"]).stat().st_size

    def test_every_channel_states_gain_delay_peq_and_crossover(self, report_plan) -> None:
        assert report_plan.channel_names == ("L", "SubFront", "SubBack")
        for entry in report_plan.channels:
            assert entry.output in (1, 6, 7)
            assert entry.gain_db is not None, entry.channel
            assert entry.delay_ms is not None, entry.channel
            assert entry.delay_samples is not None, entry.channel
            assert entry.crossover.get("managed"), entry.channel
            assert entry.target.get("fingerprint"), entry.channel
            assert isinstance(entry.filters, tuple)
            assert entry.metrics, f"{entry.channel}: no fit metrics"
            assert entry.measurements, f"{entry.channel}: no hashed inputs"

    def test_the_targets_are_the_config_ones_cut_per_class(self, report_plan) -> None:
        assert report_plan.target["kind"] == "harman"
        assert report_plan.target["crossover_hz"] == 100.0
        by_name = {entry.channel: entry for entry in report_plan.channels}
        assert by_name["L"].target["class"] == "satellite"
        assert by_name["L"].target["band_hz"][0] == 100.0
        assert by_name["SubFront"].target["class"] == "subwoofer"
        assert by_name["SubFront"].target["band_hz"][1] == 100.0

    def test_the_write_plan_it_carries_is_one_the_writer_accepts(self, report_plan) -> None:
        mapping = plan_from_mapping_of(report_plan)
        plan = WritePlan.from_mapping(mapping, source="test")
        assert sorted(plan.outputs) == [1, 6, 7]
        assert not plan.problems()
        for channel in plan.channels:
            assert channel.peq is not None or channel.gain_db is not None

    def test_writing_then_reading_the_plan_is_a_round_trip(self, report_plan, tmp_path) -> None:
        path = report_plan.write(tmp_path / "plan.json")
        assert path.is_file()
        again = OptimizerPlan.load(path)
        assert again.to_json_dict() == report_plan.to_json_dict()
        assert again.generated_at == STAMP

    def test_a_plan_of_another_schema_is_refused_not_misread(self, report_plan) -> None:
        data = report_plan.to_json_dict()
        data["schema"] = "minirew-optimizer-plan/2"
        with pytest.raises(PlanningError, match="minirew-optimizer-plan/1"):
            OptimizerPlan.from_json_dict(data)

    def test_a_missing_or_unparseable_plan_file_names_the_file(self, tmp_path) -> None:
        with pytest.raises(PlanningError, match="no plan file"):
            OptimizerPlan.load(tmp_path / "nothing.json")
        broken = tmp_path / "broken.json"
        broken.write_text("{not json", encoding="utf-8")
        with pytest.raises(PlanningError, match="not JSON"):
            OptimizerPlan.load(broken)

    def test_the_totals_are_derived_from_the_channels_never_trusted(self, report_plan) -> None:
        totals = report_plan.compute_totals()
        assert totals["channels"] == len(report_plan.channels)
        assert totals["filters"] == sum(entry.n_filters for entry in report_plan.channels)
        assert totals["total_boost_db"] == 0.0, "cut-only is the default: no boost may appear"
        assert totals["total_cut_db"] <= 0.0

    def test_the_published_plan_contains_no_wall_clock(self, report_plan) -> None:
        """A plan is a golden, so it may not contain the one number a re-run cannot repeat.

        The timings are not hidden - ``minirew optimize`` prints them - they just do not
        belong to the document, which is a claim about the room, not about the CPU.
        """
        document = json.dumps(report_plan.to_json_dict())
        for key in WALL_CLOCK_KEYS:
            assert f'"{key}"' not in document, key
        assert report_plan.fit_wall_clock, "the fit still knows how long it took"
        assert "built in" not in plan_summary(report_plan)
        assert "built in" in plan_summary(report_plan, with_wall_clock=True)
        # ...and writing then reading it back changes nothing at all.
        assert json.loads(report_plan.to_json()) == report_plan.to_json_dict()

    def test_a_sub_pair_shares_one_joint_filter_list_across_both_legs(self, report_plan) -> None:
        front = report_plan.by_channel("SubFront")
        back = report_plan.by_channel("SubBack")
        assert front.filters == back.filters
        assert front.filters, "the fixture pair should need at least one section"
        assert any("both legs" in note for note in front.notes)
        assert report_plan.multisub is not None
        assert {item["sub"] for item in report_plan.multisub["settings"]} == {"SubFront", "SubBack"}

    def test_the_curves_are_decimated_to_a_bounded_log_grid(self, report_plan) -> None:
        for entry in report_plan.channels:
            freqs = entry.curves["freqs"]
            assert 2 < len(freqs) <= 200
            assert freqs == sorted(freqs)
            for key in ("measured_db", "target_db", "eq_db", "corrected_db"):
                assert len(entry.curves[key]) == len(freqs)

    def test_decimate_keeps_the_endpoints_and_one_sample_per_wanted_point(self) -> None:
        freqs = [float(10 * n) for n in range(1, 101)]
        curves = {"measured_db": [float(-n) for n in range(1, 101)]}
        out = decimate(freqs, curves, points=20)
        assert out["freqs"][0] == 10.0 and out["freqs"][-1] == 1000.0
        assert len(out["freqs"]) <= 20
        assert out["measured_db"][0] == -1.0 and out["measured_db"][-1] == -100.0


def plan_from_mapping_of(plan: OptimizerPlan) -> dict[str, Any]:
    """The plan's own preset mapping (the one ``minirew xml write`` would be handed)."""
    return plan.to_write_plan_mapping()


# =====================================================================================
# the goldens
# =====================================================================================


class TestGoldens:
    def test_the_plan_matches_the_committed_golden(self, report_plan) -> None:
        golden = stabilise(
            portable_json(json.loads((GOLDEN / "plan.json").read_text(encoding="utf-8")))
        )
        assert_json_close(
            stabilise(portable_json(report_plan.to_json_dict())),
            stabilise(golden),
            where="plan.json",
        )

    def test_the_report_matches_the_committed_golden(self, report_plan) -> None:
        assert_text_close(
            stabilise(portable(render_markdown(report_plan))),
            stabilise(portable((GOLDEN / "report.md").read_text(encoding="utf-8"))),
            where="report.md",
        )

    def test_the_cli_table_matches_the_committed_golden(self, report_plan) -> None:
        assert_text_close(
            plan_table(report_plan),
            (GOLDEN / "plan-table.txt").read_text(encoding="utf-8"),
            where="plan-table.txt",
        )

    def test_the_rew_text_matches_its_golden_byte_for_byte(self, report_plan) -> None:
        for entry in report_plan.channels:
            text = entry.rew_text(stamp=STAMP, source=PLAN_SCHEMA)
            golden = GOLDEN / "rew" / f"{entry.channel}.txt"
            if not text:
                assert not golden.exists(), f"{entry.channel}: golden for an empty filter list"
                continue
            assert text == golden.read_text(encoding="utf-8"), entry.channel


# =====================================================================================
# the REW PEQ text codec
# =====================================================================================


class TestRewTextCodec:
    FILTERS = (
        PeqFilter(freq_hz=24.0, q=2.5, gain_db=4.0),
        PeqFilter(freq_hz=31.0, q=1.4, gain_db=-6.5),
        PeqFilter(freq_hz=87.25, q=4.0, gain_db=-4.1875),
    )

    def test_the_file_is_exactly_the_shape_rew_writes(self) -> None:
        text = rew_peq_text("SubFront", self.FILTERS, output=7, stamp="2026-12-25T10:00:00+00:00")
        assert text.startswith("REW Filter Settings File\nFormat version: 1.0\n")
        assert "Channel: SubFront\nOutput: 7\nNumber of Filters: 3\n\n" in text
        assert REW_PEQ_HEADER + "\n1, 24.000000, 4.000000, 2.500000\n" in text
        assert text.splitlines()[-1] == "3, 87.250000, -4.187500, 4.000000"
        assert text.endswith("\n")

    def test_writing_then_parsing_returns_the_same_filters(self) -> None:
        parsed = parse_rew_peq_text(rew_peq_text("SubFront", self.FILTERS, output=7))
        assert parsed.channel == "SubFront" and parsed.output == 7
        assert len(parsed) == 3
        for got, want in zip(parsed.filters, self.FILTERS, strict=True):
            assert (got.freq_hz, got.q, got.gain_db) == (want.freq_hz, want.q, want.gain_db)
        assert [row["number"] for row in parsed.rows] == [1.0, 2.0, 3.0]

    def test_the_reimported_text_designs_the_same_biquads(self) -> None:
        """The ticket's round trip: same filters through the biquad codec, not just the same text."""
        parsed = parse_rew_peq_text(rew_peq_text("SubFront", self.FILTERS, output=7))
        assert biquad_agreement(self.FILTERS, parsed.filters) == 0.0
        for parsed_filter, want in zip(parsed.filters, self.FILTERS, strict=True):
            mine = peaking(parsed_filter.freq_hz, parsed_filter.q, parsed_filter.gain_db)
            reference = peaking(want.freq_hz, want.q, want.gain_db)
            assert mine.words == reference.words

    def test_a_filter_list_from_a_session_survives_the_same_round_trip(self, report_plan) -> None:
        for entry in report_plan.channels:
            if not entry.filters:
                continue
            parsed = parse_rew_peq_text(entry.rew_text(stamp=STAMP))
            worst = biquad_agreement(entry.filters, parsed.filters)
            assert worst <= 1e-9, f"{entry.channel}: {worst}"

    def test_the_writer_is_a_function_of_its_data(self) -> None:
        one = rew_peq_text("L", self.FILTERS, output=1, stamp=STAMP)
        two = rew_peq_text("L", self.FILTERS, output=1, stamp=STAMP)
        assert one == two
        assert one != rew_peq_text("L", self.FILTERS[:2], output=1, stamp=STAMP)

    def test_mappings_are_accepted_as_well_as_filter_objects(self) -> None:
        as_mappings = [{"freq_hz": 40.0, "q": 3.0, "gain_db": -2.0}]
        assert "1, 40.000000, -2.000000, 3.000000" in rew_peq_text("C", as_mappings)
        with pytest.raises(PlanningError, match="frequency and a gain"):
            rew_peq_text("C", [{"q": 3.0}])

    def test_agreement_is_about_coefficients_not_filter_count(self) -> None:
        assert biquad_agreement(self.FILTERS, self.FILTERS) == 0.0
        assert biquad_agreement(self.FILTERS, self.FILTERS[:2]) == math.inf
        assert biquad_agreement(self.FILTERS, self.FILTERS[:-1] + (self.FILTERS[0],)) > 0.0

    def test_a_rew_file_carries_the_coefficients_the_codec_designs(self, report_plan) -> None:
        """The claim a downstream tool relies on: `minidsp-rs` loads our words, not near-words."""
        for entry in report_plan.channels:
            if not entry.filters:
                continue
            parsed = parse_rew_peq_text(entry.rew_text(stamp=STAMP))
            words = parsed.biquads(sample_rate_hz=report_plan.samplerate_hz)
            assert len(words) == entry.n_filters
            for biquad, want in zip(words, entry.filters, strict=True):
                reference = peaking(want.freq_hz, want.q, want.gain_db)
                assert biquad.words == reference.words, (entry.channel, want)

    def test_a_file_on_disk_reads_back(self, tmp_path) -> None:
        path = tmp_path / "L.rew.txt"
        path.write_text(rew_peq_text("L", self.FILTERS, output=1), encoding="utf-8")
        assert len(read_rew_peq_file(path)) == 3
        with pytest.raises(PlanningError, match="no REW PEQ file"):
            read_rew_peq_file(tmp_path / "missing.txt")

    def test_rew_variants_the_real_world_writes_are_understood(self) -> None:
        pipe = (
            "Channel: L\nNumber of Filters: 1\n\nFilter number| Freq Hz| Gain dB| Q\n"
            "1| 1000.5| -2.25| 3.5\n"
        )
        parsed = parse_rew_peq_text(pipe)
        assert parsed.filters[0].freq_hz == 1000.5
        assert parsed.filters[0].gain_db == -2.25
        # REW also writes a bandwidth column after Q; the fourth field is what counts.
        five = f"{REW_PEQ_HEADER}, Oct\n1, 100.0, -1.0, 2.0, 0.5\n"
        assert parse_rew_peq_text(five).filters[0].q == 2.0

    def test_a_file_that_is_not_rew_text_is_refused_with_a_line_number(self) -> None:
        with pytest.raises(PlanningError, match="no 'Filter number"):
            parse_rew_peq_text("biquad1,\nb0=0.9996\n")
        with pytest.raises(PlanningError, match="line 4|:4:"):
            parse_rew_peq_text(f"Channel: L\n\n{REW_PEQ_HEADER}\n1, 100.0, nope, 2.0\n")
        with pytest.raises(PlanningError, match="expected"):
            parse_rew_peq_text(f"{REW_PEQ_HEADER}\n1, 100.0, -2.0\n")

    def test_an_empty_channel_writes_no_file(self, report_plan) -> None:
        empty = PlanChannel(channel="R", output=2)
        assert empty.rew_text() == ""
        assert empty.n_filters == 0
        assert empty.crossover_text == "full range (not managed)"


# =====================================================================================
# the artefacts
# =====================================================================================


class TestArtifacts:
    def test_all_four_artefacts_are_written_when_given_a_template(self, report_artifacts) -> None:
        out = report_artifacts.out
        assert (out / ARTIFACT_NAMES["plan"]).is_file()
        assert (out / ARTIFACT_NAMES["markdown"]).is_file()
        assert (out / ARTIFACT_NAMES["html"]).is_file()
        assert (out / ARTIFACT_NAMES["xml"]).is_file()
        assert report_artifacts.missing() == ()
        assert set(report_artifacts.rew) <= set(report_artifacts.plots)
        assert report_artifacts.rew, "the fixture plan should leave REW text behind"

    def test_the_preset_it_wrote_is_loadable_by_the_flex_ht_reader(self, report_artifacts) -> None:
        report = validate_file(report_artifacts.xml)
        assert report.ok, [finding.message for finding in report.errors]

    def test_without_a_template_the_plan_is_still_complete_and_says_why(
        self, report_plan, tmp_path
    ) -> None:
        arts = write_artifacts(report_plan, tmp_path / "notemplate")
        assert arts.xml is None
        assert not (tmp_path / "notemplate" / ARTIFACT_NAMES["xml"]).exists()
        assert any("template" in note for note in arts.notes)
        assert arts.plan.is_file() and arts.markdown.is_file() and arts.html.is_file()

    def test_no_plots_writes_reports_without_figures(self, report_plan, tmp_path) -> None:
        arts = write_artifacts(report_plan, tmp_path / "noplots", plots=False)
        assert arts.plots == {}
        assert "](plots/" not in arts.markdown.read_text(encoding="utf-8")
        assert "<svg" not in arts.html.read_text(encoding="utf-8")

    def test_a_machine_without_matplotlib_still_gets_the_other_three_artefacts(
        self, report_plan, tmp_path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``--no-plots`` is a flag, and a machine with no matplotlib is the same situation."""
        monkeypatch.setattr("minirew.report.plots_available", lambda: False)
        arts = write_artifacts(report_plan, tmp_path / "nompl")
        assert arts.plots == {}
        assert any("matplotlib" in note for note in arts.notes)
        assert arts.plan.is_file() and arts.markdown.is_file() and arts.html.is_file()
        assert "](plots/" not in arts.markdown.read_text(encoding="utf-8")
        assert validate_artifacts(tmp_path / "nompl").ok, "a plan without figures is still a plan"

    def test_the_html_is_self_contained_and_printable(self, report_artifacts) -> None:
        text = report_artifacts.html.read_text(encoding="utf-8")
        assert text.startswith("<!doctype html>")
        assert "<script" not in text
        assert "<img" not in text, "an external image would not survive being emailed"
        assert text.count("<svg") == len(report_artifacts.plots)
        assert "<style>" in text

    def test_the_markdown_links_one_figure_per_plotted_channel(self, report_artifacts) -> None:
        text = report_artifacts.markdown.read_text(encoding="utf-8")
        for channel in report_artifacts.plots:
            assert f"](plots/{channel}.svg)" in text
        assert f"`{REW_PEQ_HEADER}`" in text

    def test_formats_can_narrow_the_report_to_one_flavour(self, report_plan, tmp_path) -> None:
        arts = write_artifacts(report_plan, tmp_path / "htmlonly", formats=("html",))
        assert arts.html is not None and arts.markdown is None

    def test_the_artifact_set_reports_what_it_wrote(self, report_artifacts) -> None:
        payload = report_artifacts.to_json_dict()
        assert payload["plan"].endswith("plan.json")
        assert set(payload["rew"]) <= set(payload["plots"])
        assert "plan.json" in report_artifacts.summary()


class TestValidation:
    def test_a_directory_the_writer_just_wrote_passes(self, report_artifacts) -> None:
        report = validate_artifacts(report_artifacts.out)
        assert report.ok, report.text()
        assert {check.name for check in report.checks} >= {
            "plan.json",
            "channels",
            "curves",
            "report.md",
            "report.html",
            "rew",
            "write_plan",
            "flex-ht XML",
        }

    def test_a_missing_plan_json_is_a_failure_that_names_it(self, tmp_path) -> None:
        report = validate_artifacts(tmp_path)
        assert not report.ok and report.exit_code == 1
        assert report.checks[0].name == "plan.json"
        assert "not found" in report.checks[0].detail

    def test_a_missing_rew_file_fails_the_rew_check(self, report_artifacts, tmp_path) -> None:
        copy = copy_artifacts(report_artifacts, tmp_path / "less")
        victim = sorted((copy / ARTIFACT_NAMES["rew_dir"]).glob("*.rew.txt"))[0]
        victim.unlink()
        report = validate_artifacts(copy)
        assert not report.ok and report.exit_code == 1
        rew = next(check for check in report.checks if check.name == "rew")
        assert not rew.ok and "no file" in rew.detail

    def test_a_tampered_rew_file_fails_on_the_coefficients(
        self, report_artifacts, tmp_path
    ) -> None:
        """A REW file that no longer matches the plan must fail, and say which channel."""
        copy = copy_artifacts(report_artifacts, tmp_path / "tampered")
        victim = sorted((copy / ARTIFACT_NAMES["rew_dir"]).glob("*.rew.txt"))[0]
        lines = victim.read_text(encoding="utf-8").rstrip("\n").splitlines()
        head, _, _ = lines[-1].rpartition(",")
        lines[-1] = f"{head}, 0.500000"
        victim.write_text("\n".join(lines) + "\n", encoding="utf-8")
        report = validate_artifacts(copy)
        rew = next(check for check in report.checks if check.name == "rew")
        assert not rew.ok and victim.stem.split(".")[0] in rew.detail

    def test_a_rew_file_that_lost_a_filter_fails_on_the_count(
        self, report_artifacts, tmp_path
    ) -> None:
        """One section imported from REW instead of three is a different preset, and must fail."""
        copy = copy_artifacts(report_artifacts, tmp_path / "short")
        victim = next(
            path
            for path in sorted((copy / ARTIFACT_NAMES["rew_dir"]).glob("*.rew.txt"))
            if len(path.read_text(encoding="utf-8").rstrip("\n").splitlines()) > 9
        )
        lines = victim.read_text(encoding="utf-8").rstrip("\n").splitlines()
        victim.write_text("\n".join(lines[:-1]) + "\n", encoding="utf-8")
        report = validate_artifacts(copy)
        rew = next(check for check in report.checks if check.name == "rew")
        assert not rew.ok and "re-imported" in rew.detail

    def test_a_broken_preset_fails_the_xml_check(self, report_artifacts, tmp_path) -> None:
        copy = copy_artifacts(report_artifacts, tmp_path / "badxml")
        preset = copy / ARTIFACT_NAMES["xml"]
        text = preset.read_text(encoding="utf-8")
        preset.write_text(text.replace("<dspversion>", "<dspversionx>", 1), encoding="utf-8")
        report = validate_artifacts(copy)
        assert not report.ok
        assert not next(c for c in report.checks if c.name == "flex-ht XML").ok

    def test_a_report_that_lost_a_channel_fails_its_check(self, report_artifacts, tmp_path) -> None:
        copy = copy_artifacts(report_artifacts, tmp_path / "lost")
        (copy / ARTIFACT_NAMES["markdown"]).write_text("# nothing\n", encoding="utf-8")
        report = validate_artifacts(copy)
        assert not next(c for c in report.checks if c.name == "report.md").ok

    def test_a_directory_with_no_such_path_fails_with_one_line(self, tmp_path) -> None:
        report = validate_artifacts(tmp_path / "nope")
        assert not report.ok and "no such directory" in report.text()


# =====================================================================================
# assembly edges (what the CLI relies on)
# =====================================================================================


class TestPlanAssembly:
    def test_a_directory_that_is_not_a_session_says_what_is_missing(self, tmp_path) -> None:
        with pytest.raises(PlanningError, match="no session directory"):
            plan_from_session(tmp_path / "nowhere")
        (tmp_path / "empty").mkdir()
        with pytest.raises(PlanningError, match="manifest.json"):
            plan_from_session(tmp_path / "empty")

    def test_a_stamp_makes_the_whole_document_reproducible(self, fixture_session, tmp_path) -> None:
        """The plan a stamped run produces is a function of its inputs and nothing else."""
        one = plan_from_session(fixture_session, stamp=STAMP).to_json_dict()
        two = plan_from_session(fixture_session, stamp=STAMP).to_json_dict()
        assert json.dumps(one, sort_keys=True) == json.dumps(two, sort_keys=True)
        assert one["generated_at"] == STAMP

    def test_without_a_stamp_the_plan_is_still_stamped_with_a_time(
        self, fixture_session, frozen_clock
    ) -> None:
        """An unstamped plan is not unstamped - it is stamped with *now*, and now is frozen here.

        Which is also why the goldens are byte-comparable: the instant a plan carries is the
        instant the clock was set to, never the one the runner happened to be at.
        """
        plan = plan_from_session(fixture_session)
        assert plan.generated_at == frozen_clock.iso

    def test_an_unknown_seat_is_refused_by_name(self, fixture_session) -> None:
        with pytest.raises(PlanningError, match="no measurements at position"):
            plan_from_session(fixture_session, position="kitchen")

    def test_planning_one_channel_keeps_the_plan_to_that_channel(self, fixture_session) -> None:
        plan = plan_from_session(fixture_session, channels=["L"], stamp=STAMP)
        assert plan.channel_names == ("L",)
        assert plan.multisub is None
        assert plan.by_channel("L").filters is not None

    def test_switching_the_sub_consolidation_off_fits_each_sub_alone(self, fixture_session) -> None:
        plan = plan_from_session(fixture_session, with_multisub=False, stamp=STAMP)
        assert plan.multisub is None
        front = plan.by_channel("SubFront")
        back = plan.by_channel("SubBack")
        assert not any("both legs" in note for note in front.notes)
        assert front.metrics != back.metrics or front.filters != back.filters

    def test_an_existing_measurement_store_is_accepted_directly(self, fixture_session) -> None:
        from minirew.session import MeasurementStore

        store = MeasurementStore(root=fixture_session.parent, run_id=fixture_session.name)
        plan = plan_from_session(store, stamp=STAMP)
        assert plan.channel_names == ("L", "SubFront", "SubBack")

    def test_the_plan_records_the_bass_management_it_used(self, report_plan) -> None:
        bass = report_plan.bass_management
        assert bass["gain_db"] == -10.0
        assert bass["corners"]  # channel -> corner
        assert "bass management" in bass["summary"]
        assert report_plan.limits["cut_only"] is True

    def test_the_crossover_the_plan_states_is_the_one_bass_mgmt_derived(self, report_plan) -> None:
        derived = plan_from_rig(_rig_of(report_plan))
        for entry in report_plan.channels:
            expected = derived.for_output(entry.output)
            assert entry.crossover["cutoff_hz"] == expected.cutoff_hz
            assert entry.crossover["bm_gain_db"] == expected.bm_gain_db


def _rig_of(plan: OptimizerPlan):
    from minirew.rig import Rig

    entry = plan.rig
    return Rig.from_mapping(
        {
            "name": entry["name"],
            "samplerate": entry["samplerate_hz"],
            "channels": [
                {
                    "name": channel["channel"],
                    "output": channel["output"],
                    "kind": channel["kind"],
                    "group": channel["group"],
                    "spl_target_db": channel["spl_target_db"],
                    "enabled": channel["enabled"],
                }
                for channel in entry["channels"]
                if channel["enabled"]
            ],
        }
    )


def test_the_default_config_is_what_the_plan_respected(report_plan) -> None:
    config = AppConfig()
    assert report_plan.limits == config.optimizer.to_mapping()
    assert render_html(report_plan).startswith("<!doctype html>")
