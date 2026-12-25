"""The Flex HT settings **writer** (``mini-yyl.4``) as assertions.

``config_io`` reads a preset and writes back what it read, and ``biquads`` designs the
words; what is tested here is the layer that decides *what to write*: a
:class:`~minirew.minidsp.config_write.WritePlan` (per-output PEQ list, delays, trims, LR4
bass management) applied to a template preset.  The groups:

* **the plan**: TOML/YAML/JSON in, typed plan out, every malformed thing refused with the
  key that caused it named; the ``[bass_management]`` block expanded into per-output LR4
  pairs the way the reference presets hold them (docs §4.1, §8);
* **the limits**: clamped-with-a-warning (gains, the delay ceiling, the PEQ overflow when
  explicitly asked for) versus refused (too many slots, a filter outside the configured
  band/Q, a negative delay, and the headroom budget);
* **the file**: a fixture template plus the fixture plan reproduces the committed golden
  byte for byte; the golden re-reads to the plan's values; the half of the word map doc §8
  says ``preserve`` is copied through untouched; ``bypass`` follows doc §7 in both
  directions; a designed slot is bit-identical to the desktop app's own;
* **the CLI**: ``minirew xml write --template --plan --out``, its ``--dry-run``,
  ``--stamp``, ``--truncate-peq`` and the exit code of a refusal.

The goldens live in ``tests/golden/`` rather than ``tests/fixtures/`` because they are
*derived* here, not vendored from upstream - ``tests/fixtures`` is manifest-pinned to the
upstream commit (see ``tests/golden/README.md``).
"""

from __future__ import annotations

import difflib
import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from minirew.cli import STUB_COMMANDS, main
from minirew.config import AppConfig, OptimizerLimits
from minirew.errors import HeadroomExceededError as Headroom
from minirew.errors import (
    MalformedSettingsError,
    SettingsPlanError,
)
from minirew.minidsp import config_write as cw
from minirew.minidsp.config_io import (
    ELEMENT_COUNT,
    FAMILIES,
    RawEntry,
    find_family,
    loads,
    parse,
)

REPO = Path(__file__).resolve().parents[1]
FIXTURE_DIR = REPO / "tests" / "fixtures" / "minidsp"
GOLDEN_DIR = REPO / "tests" / "golden" / "minidsp"
TEMPLATE = FIXTURE_DIR / "Flex HTx-settings-2.xml"
PLAN_PATH = GOLDEN_DIR / "plan.toml"
GOLDEN = GOLDEN_DIR / "flex-htx-from-plan.xml"

#: The stamp the golden was written with, so the test can reproduce it exactly.
STAMP = datetime(2024, 6, 15, 9, 0, tzinfo=UTC)
STAMP_MS = int(STAMP.timestamp() * 1000)


def write_text_plan(text: str, *, template: Any = None, **kwargs: Any) -> cw.WriteReport:
    """Apply a TOML plan body to a fresh read of the reference template, writing no file."""
    return cw.write_plan(
        TEMPLATE if template is None else template,
        cw.load_plan_text(text),
        None,
        when=STAMP,
        **kwargs,
    )


@pytest.fixture
def template() -> Any:
    return parse(TEMPLATE)


@pytest.fixture
def golden_config() -> Any:
    return parse(GOLDEN)


# =================================================================================
# the plan
# =================================================================================


class TestPlanLoading:
    def test_the_golden_plan_is_the_documented_shape(self) -> None:
        plan = cw.load_plan(PLAN_PATH)
        assert plan.outputs == (1, 2, 3, 4, 5, 6, 7, 8)
        assert plan.refresh_lastsaved and plan.refresh_timestamp
        by_output = {channel.output: channel for channel in plan.channels}
        # a PEQ list only where the plan wrote one
        assert len(by_output[7].peq or ()) == 3
        assert len(by_output[8].peq or ()) == 2
        assert by_output[2].peq is None, "a channel the plan says nothing about must not empty"
        # the bass-management block became an LR4 pair per managed output...
        assert [(c.slot, c.filter_type, c.freq_hz) for c in by_output[1].crossovers or ()] == [
            (1, "LRLPF_4", 100.0),
            (5, "LRHPF_4", 100.0),
        ]
        # ...with that channel's own corner winning, and output 3 left unmanaged
        assert by_output[4].crossovers[1].freq_hz == 80.0
        assert by_output[3].crossovers[0].filter_type is None, "flag-only crossover"
        assert by_output[3].bm_gain_db == 0.0

    def test_json_and_yaml_load_the_same_plan_as_toml(self) -> None:
        mapping = cw.load_plan(PLAN_PATH).to_mapping()
        from_toml = cw.load_plan(PLAN_PATH)
        assert cw.load_plan_text(json.dumps(mapping), fmt="json").channels == from_toml.channels
        yaml_text = "schema: 1\nchannel:\n  - output: 1\n    gain_db: 0.5\n"
        assert cw.load_plan_text(yaml_text, fmt="yaml").outputs == (1,)

    def test_a_mapping_is_a_plan_too(self) -> None:
        plan = cw.load_plan({"channel": [{"output": 2, "delay_ms": 3.0}]})
        assert plan.channels == (cw.ChannelPlan(output=2, delay_ms=3.0),)
        assert plan.source == "<plan>"

    def test_a_plan_round_trips_through_its_own_mapping(self) -> None:
        plan = cw.load_plan(PLAN_PATH)
        again = cw.load_plan_text(json.dumps(plan.to_mapping()), fmt="json")
        assert again.channels == plan.channels
        assert again.boost_db_by_output() == plan.boost_db_by_output()

    def test_a_peq_entry_takes_the_names_an_optimizer_reaches_for(self) -> None:
        plan = cw.load_plan_text(
            "[[channel]]\noutput = 1\n[[channel.peq]]\nfreq = 100\nboost_db = -3\n"
        )
        assert plan.channels[0].peq == (cw.PeqPlan(freq_hz=100.0, q=0.7, gain_db=-3.0),)

    def test_an_unreadable_or_unknown_format_plan_says_so(self, tmp_path: Path) -> None:
        with pytest.raises(SettingsPlanError, match="cannot read the plan"):
            cw.load_plan(tmp_path / "nope.toml")
        with pytest.raises(SettingsPlanError, match="unknown plan format"):
            cw.load_plan_text("x", fmt="xml", source="x.xml")

    def test_invalid_syntax_is_named_not_dumped(self) -> None:
        with pytest.raises(SettingsPlanError, match="invalid TOML"):
            cw.load_plan_text("this is not = = toml", source="broken.toml")
        with pytest.raises(SettingsPlanError, match="invalid JSON"):
            cw.load_plan_text("{oops}", fmt="json", source="broken.json")

    def test_a_missing_frequency_or_gain_is_refused_with_an_example(self) -> None:
        with pytest.raises(SettingsPlanError, match="needs a frequency and a gain"):
            cw.load_plan_text("[[channel]]\noutput = 1\n[[channel.peq]]\nq = 0.7\n")

    def test_a_peq_slot_refuses_a_type_it_cannot_design(self) -> None:
        with pytest.raises(SettingsPlanError, match="cannot go in a PEQ slot"):
            cw.load_plan_text(
                "[[channel]]\noutput=1\n[[channel.peq]]\nfreq_hz=100\ngain_db=0\ntype='LRLPF_4'\n"
            )

    def test_a_crossover_refuses_a_slot_the_map_does_not_have(self) -> None:
        with pytest.raises(SettingsPlanError, match="crossover slot 3 does not exist"):
            cw.load_plan_text(
                "[[channel]]\noutput=1\n[[channel.crossover]]\nslot=3\n"
                "type='LRLPF_4'\nfreq_hz=100\n"
            )

    def test_a_crossover_needs_a_corner_to_design_from(self) -> None:
        with pytest.raises(SettingsPlanError, match="needs a freq_hz"):
            cw.load_plan_text(
                "[[channel]]\noutput=1\n[[channel.crossover]]\nslot=1\ntype='LRHPF_4'\n"
            )

    def test_a_filter_above_the_band_a_config_allows_is_refused_when_designed(self) -> None:
        """A plan (or a config) that lets a filter past Nyquist still cannot design it."""
        with pytest.raises(SettingsPlanError, match="Nyquist"):
            write_text_plan(
                "[[channel]]\noutput = 1\n[[channel.peq]]\nfreq_hz = 30000\ngain_db = -1\n",
                limits=cw.WriteLimits(peq_freq_hz=(20.0, 40_000.0)),
            )

    def test_unknown_keys_and_versions_are_refused(self) -> None:
        with pytest.raises(SettingsPlanError, match="unknown key"):
            cw.load_plan_text("schema = 1\nbass_mangagement = {}\n")
        with pytest.raises(SettingsPlanError, match="unknown key"):
            cw.load_plan_text("[[channel]]\noutput = 1\nloudness = 3\n")
        with pytest.raises(SettingsPlanError, match="schema 7"):
            cw.load_plan_text("schema = 7\n")

    def test_a_channel_table_has_to_name_its_channel(self) -> None:
        with pytest.raises(SettingsPlanError, match="needs an output number"):
            cw.load_plan_text("[[channel]]\ngain_db = 1\n")
        with pytest.raises(SettingsPlanError, match="drives outputs 1..8"):
            cw.load_plan_text("[[channel]]\noutput = 9\n")
        with pytest.raises(SettingsPlanError, match="already has a channel table"):
            cw.load_plan_text("[[channel]]\noutput = 1\n[[channel]]\noutput = 1\n")

    def test_a_number_is_a_number(self) -> None:
        with pytest.raises(SettingsPlanError, match="expected a number"):
            cw.load_plan_text("[[channel]]\noutput = 1\ngain_db = 'loud'\n")
        with pytest.raises(SettingsPlanError, match="expected a whole number"):
            cw.load_plan_text("[[channel]]\noutput = 1.5\n")


class TestBassManagementBlock:
    def test_the_block_fills_every_output_it_names(self) -> None:
        plan = cw.load_plan_text(
            "[bass_management]\ncrossover_hz = 90\nsatellite_outputs = [1, 2]\n"
            "sub_outputs = [7]\ngain_db = -8\n"
        )
        by_output = {channel.output: channel for channel in plan.channels}
        assert sorted(by_output) == [1, 2, 7]
        assert all(channel.bm_gain_db == -8.0 for channel in plan.channels)
        assert by_output[7].crossovers[0].filter_type == "LRLPF_4"
        assert by_output[7].crossovers[1].filter_type == "LRHPF_4"

    def test_with_no_lists_it_manages_the_outputs_the_plan_named(self) -> None:
        plan = cw.load_plan_text(
            "[bass_management]\ncrossover_hz = 80\n\n[[channel]]\noutput = 5\n"
        )
        assert plan.outputs == (5,)
        assert plan.channels[0].crossovers[0].freq_hz == 80.0

    def test_a_channels_own_corner_or_slot_list_beats_the_block(self) -> None:
        plan = cw.load_plan_text(
            "[bass_management]\ncrossover_hz = 100\nmanaged_outputs = [1, 2]\n\n"
            "[[channel]]\noutput = 1\ncrossover_hz = 80\n\n"
            "[[channel]]\noutput = 2\n[[channel.crossover]]\nslot = 5\nbypass = true\n"
        )
        by_output = {channel.output: channel for channel in plan.channels}
        assert by_output[1].crossovers[0].freq_hz == 80.0
        assert [c.slot for c in by_output[2].crossovers] == [5]
        assert by_output[2].bm_gain_db == -10.0, "the block still sets the shared BM gain"

    def test_naming_both_a_corner_and_a_slot_list_is_a_contradiction(self) -> None:
        with pytest.raises(SettingsPlanError, match="ignored because"):
            cw.load_plan_text(
                "[[channel]]\noutput = 1\ncrossover_hz = 80\n"
                "[[channel.crossover]]\nslot = 1\nbypass = true\n"
            )

    def test_the_block_refuses_an_order_or_family_it_cannot_build(self) -> None:
        with pytest.raises(SettingsPlanError, match="is not one of"):
            cw.load_plan_text("[bass_management]\norder = 6\n")
        with pytest.raises(SettingsPlanError, match="not 'LR' or 'BW'"):
            cw.load_plan_text("[bass_management]\nfamily = 'Bessel'\n")


class TestWriteLimitsFromConfig:
    def test_the_defaults_are_the_configs_defaults(self) -> None:
        limits = cw.WriteLimits.from_config(AppConfig())
        assert limits.peq_slots_per_output == 10
        assert limits.peq_freq_hz == (20.0, 8000.0)
        assert limits.peq_gain_db == (-12.0, 12.0)
        assert limits.headroom_db == pytest.approx(18.0)

    def test_an_optimizer_limits_or_whole_config_both_work(self) -> None:
        tight = OptimizerLimits(max_total_gain_db=6.0, max_filters_per_output=4)
        assert cw.WriteLimits.from_config(tight).peq_slots_per_output == 4
        config = AppConfig(optimizer=tight)
        assert cw.WriteLimits.from_config(config).headroom_db == pytest.approx(6.0)

    def test_the_device_can_never_be_asked_for_more_than_ten_slots(self) -> None:
        assert (
            cw.WriteLimits.from_config(
                OptimizerLimits(max_filters_per_output=64)
            ).peq_slots_per_output
            == 10
        )


# =================================================================================
# clamped with a warning, or refused
# =================================================================================


class TestClamping:
    def test_a_trim_out_of_range_is_clamped_and_said_aloud(self) -> None:
        report = write_text_plan("[[channel]]\noutput = 1\ngain_db = 40\n")
        assert report.config.channel(1).gain_db == pytest.approx(15.0, abs=1e-6)
        assert any("outside -40..15" in warning for warning in report.warnings), report.warnings

    def test_a_peq_gain_out_of_range_is_clamped_to_the_configured_band(self) -> None:
        report = write_text_plan(
            "[[channel]]\noutput = 1\n[[channel.peq]]\nfreq_hz = 100\nq = 1\ngain_db = -30\n",
            limits=cw.WriteLimits(peq_gain_db=(-12.0, 12.0)),
        )
        assert report.config.slot("PEQ_1_1").boost_db == pytest.approx(-12.0)
        assert any("PEQ at 100 Hz gain" in w for w in report.warnings), report.warnings

    def test_a_bass_management_gain_out_of_range_is_clamped_too(self) -> None:
        report = write_text_plan("[[channel]]\noutput = 1\nbm_gain_db = -60\n")
        assert report.config.channel(1).bm_gain_db == pytest.approx(-40.0)
        assert any("bass-management gain" in w for w in report.warnings), report.warnings

    def test_a_huge_delay_is_clamped_to_the_sanity_bound(self) -> None:
        report = write_text_plan("[[channel]]\noutput = 1\ndelay_ms = 5000\n")
        assert report.config.channel(1).delay_ms == 1000.0
        assert any("outside 0..1000" in w for w in report.warnings)

    def test_a_negative_delay_is_refused_because_the_word_is_unsigned(self) -> None:
        with pytest.raises(SettingsPlanError, match="unsigned") as exc_info:
            write_text_plan("[[channel]]\noutput = 1\ndelay_ms = -2\n")
        assert "align every output to the longest path" in str(exc_info.value)

    def test_the_delay_written_is_the_sample_count_it_can_hold(self) -> None:
        report = write_text_plan("[[channel]]\noutput = 1\ndelay_ms = 5.555\n")
        assert report.config.channel(1).delay_samples == 267
        assert report.config.channel(1).delay_ms == 5.56


class TestRefusals:
    def test_eleven_filters_on_one_output_are_refused_not_truncated(self) -> None:
        peq = "".join(
            f"[[channel.peq]]\nfreq_hz = {40 * index}\nq = 1\ngain_db = -1\n"
            for index in range(1, 12)
        )
        with pytest.raises(SettingsPlanError, match="11 PEQ filters do not fit") as exc_info:
            write_text_plan(f"[[channel]]\noutput = 1\n{peq}")
        assert "optimizer.max_filters_per_output" in str(exc_info.value)

    def test_truncating_is_possible_but_only_when_asked_for(self) -> None:
        peq = "".join(
            f"[[channel.peq]]\nfreq_hz = {40 * index}\nq = 1\ngain_db = -{index}\n"
            for index in range(1, 12)
        )
        limits = replace(cw.WriteLimits(), keep_strongest_on_overflow=True)
        report = write_text_plan(f"[[channel]]\noutput = 1\n{peq}", limits=limits)
        assert len(report.config.channel(1).active_peq) == 10
        assert any("dropped 40 Hz -1 dB" in w for w in report.warnings), report.warnings

    def test_a_filter_outside_the_configured_band_or_q_is_refused(self) -> None:
        with pytest.raises(SettingsPlanError, match="outside the configured filter band"):
            write_text_plan(
                "[[channel]]\noutput = 1\n[[channel.peq]]\nfreq_hz = 12000\ngain_db = -1\n"
            )
        with pytest.raises(SettingsPlanError, match="Q 40 at 100 Hz is outside"):
            write_text_plan(
                "[[channel]]\noutput = 1\n[[channel.peq]]\nfreq_hz = 100\nq = 40\ngain_db = -1\n"
            )

    def test_the_headroom_budget_refuses_a_plan_that_would_clip(self) -> None:
        text = (
            "[[channel]]\noutput = 1\n"
            "[[channel.peq]]\nfreq_hz = 30\ngain_db = 7\n"
            "[[channel.peq]]\nfreq_hz = 60\ngain_db = 6\n"
            "[[channel.peq]]\nfreq_hz = 90\ngain_db = 6\n"
        )
        with pytest.raises(Headroom, match="headroom budget") as exc_info:
            write_text_plan(text)
        assert exc_info.value.budget_db == pytest.approx(18.0)
        assert exc_info.value.summed_boost_db == pytest.approx(19.0)
        assert "Cut 1.0 dB of boost" in str(exc_info.value)

    def test_cuts_and_parked_slots_do_not_count_against_the_budget(self) -> None:
        text = (
            "[[channel]]\noutput = 1\n"
            "[[channel.peq]]\nfreq_hz = 30\ngain_db = -20\n"
            "[[channel.peq]]\nfreq_hz = 60\ngain_db = 10\nbypass = true\n"
        )
        assert cw.load_plan_text(text).channels[0].boost_db == 0.0

    def test_a_budget_from_the_config_is_the_budget_used(self, tmp_path: Path) -> None:
        config = tmp_path / "minirew.toml"
        config.write_text("[optimizer]\nmax_total_gain_db = 1.0\n")
        code = main(
            [
                "-c",
                str(config),
                "xml",
                "write",
                "--template",
                str(TEMPLATE),
                "--plan",
                str(GOLDEN_DIR / "plan.toml"),
                "--dry-run",
            ]
        )
        assert code == 2, "the reference plan boosts 4 dB, over a 1 dB budget"

    def test_every_problem_comes_out_at_once(self) -> None:
        with pytest.raises(SettingsPlanError) as exc_info:
            write_text_plan(
                "[[channel]]\noutput = 1\n[[channel.peq]]\nfreq_hz = 12000\ngain_db = -1\n"
                "[[channel]]\noutput = 2\ndelay_ms = -1\n"
            )
        assert len(exc_info.value.problems) == 2

    def test_an_output_the_device_does_not_have_is_refused(self, template: Any) -> None:
        plan = cw.WritePlan(channels=(cw.ChannelPlan(output=9, gain_db=0.0),), source="t")
        with pytest.raises(SettingsPlanError, match="outputs 1..8"):
            cw.apply_plan(template, plan)

    def test_validate_plan_says_what_apply_plan_refuses(self, template: Any) -> None:
        plan = cw.load_plan_text("[[channel]]\noutput = 1\ndelay_ms = -1\n")
        problems = cw.validate_plan(template, plan)
        assert len(problems) == 1
        assert cw.headroom_problems(plan.channels, cw.WriteLimits()) == ()
        with pytest.raises(SettingsPlanError):
            cw.apply_plan(template, plan)

    def test_a_refused_plan_leaves_the_template_alone(self, template: Any) -> None:
        with pytest.raises(SettingsPlanError):
            cw.apply_plan(template, cw.load_plan_text("[[channel]]\noutput = 1\ndelay_ms = -1\n"))
        assert template.dirty_elements == ()
        assert cw.resolve_plan(template, cw.load_plan_text("schema = 1\n")).ok


# =================================================================================
# the file: template + plan -> golden
# =================================================================================


def golden_diff(written: bytes, expected: bytes) -> str:
    """The few first lines of a golden mismatch, so a failure says where to look."""
    lines = list(
        difflib.unified_diff(
            expected.decode().splitlines(), written.decode().splitlines(), "golden", "written"
        )
    )
    return "\n".join(lines[:24])


def children_in_order(config: Any, name: str) -> tuple[str, ...]:
    return tuple(tag for tag, _ in config.entry(name).children)


class TestGoldenFile:
    def test_the_fixture_plan_reproduces_the_golden_byte_for_byte(self) -> None:
        report = cw.write_plan(TEMPLATE, PLAN_PATH, None, when=STAMP)
        assert report.data == GOLDEN.read_bytes(), golden_diff(report.data, GOLDEN.read_bytes())

    def test_the_golden_is_a_complete_flex_ht_preset(self, golden_config: Any) -> None:
        assert golden_config.element_count == ELEMENT_COUNT
        assert golden_config.word_count == 1656
        assert golden_config.serialize() == GOLDEN.read_bytes()
        assert golden_config.lastsaved_ms == STAMP_MS
        assert golden_config.settings_version == "1.1.17"
        assert len(golden_config.filter_slots()) == 114
        for slot in golden_config.filter_slots():
            assert children_in_order(golden_config, slot.name) == (
                "freq",
                "q",
                "boost",
                "type",
                "bypass",
                "dec",
                "hex",
            )

    def test_the_stamps_are_the_ones_the_plan_asked_for(self, golden_config: Any) -> None:
        template = parse(TEMPLATE)
        assert golden_config.lastsaved_ms == STAMP_MS
        # the plan asks for it: bump by one, keeping doc §1's "newer is bigger" (mod 2**32)
        assert golden_config.timestamp == template.timestamp + 1

    def test_every_number_the_plan_asked_for_is_the_number_in_the_file(
        self, golden_config: Any
    ) -> None:
        plan = cw.load_plan(PLAN_PATH)
        by_output = {channel.output: channel for channel in plan.channels}
        for output, channel in by_output.items():
            device = golden_config.channel(output)
            if channel.gain_db is not None:
                assert device.gain_db == pytest.approx(channel.gain_db, abs=1e-6), output
            if channel.delay_ms is not None:
                assert device.delay_ms == pytest.approx(channel.delay_ms, abs=0.011), output
            if channel.bm_gain_db is not None:
                assert device.bm_gain_db == pytest.approx(channel.bm_gain_db, abs=1e-6), output
        assert golden_config.channel(2).gain_db == pytest.approx(2.2, abs=1e-6)

    def test_the_peq_lists_are_applied_in_order_and_the_rest_are_parked(
        self, golden_config: Any
    ) -> None:
        left = golden_config.channel(1)
        assert [(s.freq_hz, s.q, s.boost_db) for s in left.active_peq] == [
            (158.0, 0.7, -8.5),
            (690.0, 0.7, 0.1),
        ]
        assert all(slot.applied for slot in left.active_peq)
        sub = golden_config.channel(8)
        assert len(sub.active_peq) == 2
        third = sub.peq[2]
        assert not third.applied, "doc §7: a parked slot is bypass=1"
        assert not third.is_pass_through, "and parking keeps the coefficients it had"

    def test_the_bass_management_landed_where_the_plan_said(self, golden_config: Any) -> None:
        assert golden_config.channel(1).bm_gain_db == pytest.approx(-10.0, abs=1e-6)
        assert golden_config.channel(3).bm_gain_db == pytest.approx(0.0)
        assert [
            (s.filter_type, s.freq_hz, s.applied)
            for s in golden_config.channel(4).crossover.ordered
        ] == [
            ("LRLPF_4", 80.0, True),
            ("LRHPF_4", 80.0, True),
        ]
        parked = golden_config.channel(3).crossover.low
        assert not parked.applied
        assert parked.filter_type == "BWLPF_4", "flag-only change: its words are the template's"

    def test_a_designed_slot_is_the_desktop_apps_own_bytes(self, golden_config: Any) -> None:
        """The writer's 158 Hz / Q 0.7 / -8.5 dB slot vs the app's own copy of it."""
        written = golden_config.entry("PEQ_1_1")
        reference = parse(TEMPLATE).entry("PEQ_1_4")
        assert written.hex_text == reference.hex_text
        assert written.dec_text == reference.dec_text
        assert written.child("freq") == reference.child("freq")
        assert written.child("bypass") == "0", "doc §7: 0 means applied, and this plan applies it"

    def test_a_crossover_the_template_already_held_keeps_its_words(
        self, golden_config: Any
    ) -> None:
        """Re-designing a 100 Hz LR4 gives byte-identical ``hex``; only ``dec`` can differ."""
        template = parse(TEMPLATE)
        for name in ("BM_BPF_1_1", "BM_BPF_1_5", "BM_BPF_8_1"):
            assert golden_config.entry(name).hex_text == template.entry(name).hex_text, name

    def test_only_families_doc_8_allows_to_rewrite_were_touched(self) -> None:
        report = cw.write_plan(TEMPLATE, PLAN_PATH, None, when=STAMP)
        rewrite = {family.pattern for family in FAMILIES if family.write_policy == "rewrite"}
        for change in report.changes:
            family, _ = find_family(change.element)
            assert family is not None, change.element
            assert family.write_policy == "rewrite", f"{change.element} is {family.pattern}"
        assert rewrite >= {"DGain_N_N", "Delay_N_N", "BM_DGain_N", "PEQ_N_N", "BM_BPF_N_N"}

    def test_everything_the_plan_did_not_touch_is_still_the_templates_bytes(self) -> None:
        template = parse(TEMPLATE)
        report = cw.write_plan(TEMPLATE, PLAN_PATH, None, when=STAMP)
        written = report.config
        touched = {change.element for change in report.changes}
        for name, entry in written.raw.items():
            if name in touched:
                continue
            assert entry.render() == template.entry(name).render(), name
        # the four things doc §8 names specifically
        for name in (
            "DGain_1_0_status",
            "COMP_1_0_status",
            "Meter_In_1",
            "BM_Mixer_1_1",
            "Out_Mixer_0_0_pol",
            "BM_BPF_ALL_1",
            "polarity_out_1_0",
        ):
            assert written.entry(name).render() == template.entry(name).render(), name
        assert written.output_labels == template.output_labels
        assert written.input_labels == template.input_labels

    def test_writing_the_plan_again_changes_nothing(self, golden_config: Any) -> None:
        """The plan is a fixed point: applying it to its own output is a no-op."""
        report = cw.apply_plan(golden_config, cw.load_plan(PLAN_PATH), when=STAMP)
        assert report.changes == ()
        assert report.config.serialize() == GOLDEN.read_bytes()

    def test_the_report_says_what_it_did(self) -> None:
        report = cw.write_plan(TEMPLATE, PLAN_PATH, None, when=STAMP)
        summary = report.summary()
        assert "written from" in summary and "stamped lastsaved" in summary
        assert "adv" in summary, "the five imported sub slots are called out"
        payload = report.to_mapping()
        assert payload["bytes"] == report.bytes_written
        assert payload["stamps"] == ["lastsaved 2024-06-15T09:00:00+00:00", "timestamp 3522065642"]
        assert payload["changed"][0]["element"].startswith("PEQ_1")


class TestWriterSemantics:
    def test_an_empty_plan_writes_nothing_and_restamps_nothing(self) -> None:
        template = parse(TEMPLATE)
        before = template.lastsaved_ms
        report = cw.apply_plan(template, cw.WritePlan(source="empty"))
        assert report.changes == () and report.stamps == ()
        assert report.config.serialize() == TEMPLATE.read_bytes()
        assert template.lastsaved_ms == before

    def test_a_plan_that_restates_the_template_is_not_a_change(self) -> None:
        template = parse(TEMPLATE)
        text = "[[channel]]\noutput = 1\ngain_db = 0.4\ndelay_ms = 12.0\nbm_gain_db = -10\n"
        report = cw.apply_plan(template, cw.load_plan_text(text), when=STAMP)
        assert report.changes == ()
        assert report.config.serialize() == TEMPLATE.read_bytes()

    def test_an_empty_peq_list_parks_every_live_filter_of_the_block(self) -> None:
        before = parse(TEMPLATE)
        report = write_text_plan("[[channel]]\noutput = 7\npeq = []\n")
        parked = [change.element for change in report.changes if change.element.startswith("PEQ_7")]
        assert parked == ["PEQ_7_1", "PEQ_7_2", "PEQ_7_3"], "MSO's three live sections"
        for name in parked:
            assert report.config.slot(name).sections == before.slot(name).sections
            assert not report.config.slot(name).applied

    def test_a_filter_the_plan_parks_keeps_its_designed_coefficients(self) -> None:
        report = write_text_plan(
            "[[channel]]\noutput = 1\n[[channel.peq]]\nfreq_hz = 100\nq = 2\ngain_db = -4\n"
            "bypass = true\n"
        )
        slot = report.config.slot("PEQ_1_1")
        assert not slot.applied
        assert slot.boost_db == pytest.approx(-4.0)
        assert not slot.is_pass_through

    def test_the_model_and_the_bytes_agree_after_a_write(self) -> None:
        """`report.config`'s typed half matches reading the file it rendered."""
        report = cw.write_plan(TEMPLATE, PLAN_PATH, None, when=STAMP)
        reread = loads(report.data)
        for name in ("PEQ_1_1", "PEQ_7_2", "BM_BPF_4_5", "BM_BPF_3_1"):
            mine, theirs = report.config.slot(name), reread.slot(name)
            assert mine.coefficients == theirs.coefficients, name
            assert mine.filter_type == theirs.filter_type, name
            assert (mine.freq_hz, mine.q, mine.boost_db) == (
                theirs.freq_hz,
                theirs.q,
                theirs.boost_db,
            )
            assert mine.applied == theirs.applied, name
        assert [s.applied for s in report.config.channel(8).peq] == [
            s.applied for s in reread.channel(8).peq
        ]

    def test_parking_a_pair_needs_no_corner(self) -> None:
        """``bypass_crossover`` on its own parks the crossover the template already holds."""
        before = parse(TEMPLATE)
        report = write_text_plan("[[channel]]\noutput = 7\nbypass_crossover = true\n")
        assert [change.element for change in report.changes] == ["BM_BPF_7_1", "BM_BPF_7_5"]
        assert all(not slot.applied for slot in report.config.channel(7).crossover.ordered)
        for name in ("BM_BPF_7_1", "BM_BPF_7_5"):
            assert report.config.entry(name).child("dec") == before.entry(name).child("dec")

    def test_a_flag_only_crossover_changes_bypass_and_nothing_else(self) -> None:
        template = parse(TEMPLATE)
        report = write_text_plan(
            "[[channel]]\noutput = 3\n[[channel.crossover]]\nslot = 1\nbypass = true\n",
            template=template,
        )
        assert [change.element for change in report.changes] == ["BM_BPF_3_1"]
        assert report.config.entry("BM_BPF_3_1").child("dec") == template.entry("BM_BPF_3_1").child(
            "dec"
        )

    def test_a_crossover_can_be_written_into_the_outputs_own_pair(self) -> None:
        report = write_text_plan(
            "[[channel]]\noutput = 1\n[[channel.crossover]]\nfamily = 'BPF'\nslot = 5\n"
            "type = 'LRHPF_4'\nfreq_hz = 120\n"
        )
        assert [change.element for change in report.changes] == ["BPF_1_5"]
        assert report.config.slot("BPF_1_5").freq_hz == 120.0

    def test_a_lowpass_in_the_highpass_slot_is_warned_about_not_silently_written(self) -> None:
        report = write_text_plan(
            "[[channel]]\noutput = 1\n[[channel.crossover]]\nslot = 5\ntype = 'LRLPF_4'\n"
            "freq_hz = 100\n"
        )
        assert any("is the highpass of the pair" in w for w in report.warnings), report.warnings

    def test_write_plan_creates_the_file_and_its_parent(self, tmp_path: Path) -> None:
        target = tmp_path / "deep" / "dir" / "out.xml"
        report = cw.write_plan(TEMPLATE, PLAN_PATH, target, when=STAMP)
        assert target.read_bytes() == GOLDEN.read_bytes()
        assert report.path == target and report.bytes_written == len(report.data)

    def test_a_mapping_is_an_adequate_plan_for_the_library(self, tmp_path: Path) -> None:
        target = tmp_path / "out.xml"
        cw.write_plan(
            parse(TEMPLATE), {"channel": [{"output": 5, "gain_db": 1.0}]}, target, when=STAMP
        )
        assert parse(target).channel(5).gain_db == pytest.approx(1.0, abs=1e-6)

    def test_a_file_is_written_only_after_it_reads_back(self, tmp_path: Path, monkeypatch) -> None:
        """The loadable check is the writer's promise: no read-back, no file on disk."""

        def refuse(*args: Any, **kwargs: Any) -> Any:
            raise MalformedSettingsError("simulated: this is not a preset")

        target = tmp_path / "never.xml"
        monkeypatch.setattr(cw, "loads", refuse)
        with pytest.raises(SettingsPlanError, match="does not read back"):
            cw.write_plan(TEMPLATE, PLAN_PATH, target, when=STAMP)
        assert not target.exists()


class TestTimestamps:
    def test_the_device_timestamp_is_left_alone_by_default(self) -> None:
        template = parse(TEMPLATE)
        before = template.timestamp
        report = write_text_plan("[[channel]]\noutput = 1\ngain_db = 1.0\n")
        assert report.config.timestamp == before
        assert f"<timestamp>{before}</timestamp>".encode() in report.data

    def test_refresh_timestamp_bumps_the_device_counter(self) -> None:
        report = write_text_plan(
            "refresh_timestamp = true\n\n[[channel]]\noutput = 1\ngain_db = 1.0\n"
        )
        assert report.config.timestamp == parse(TEMPLATE).timestamp + 1
        assert report.stamps[-1] == f"timestamp {report.config.timestamp}"

    def test_the_counter_wraps_instead_of_leaving_the_word(self, template: Any) -> None:
        template.timestamp = 0xFFFFFFFF
        template.refresh_timestamp()
        assert template.timestamp == 0
        assert b"<timestamp>0</timestamp>" in template.serialize()

    def test_a_restamp_only_happens_when_something_changed(self) -> None:
        before = parse(TEMPLATE).lastsaved_ms
        report = write_text_plan("schema = 1\n")
        assert report.stamps == ()
        assert report.config.lastsaved_ms == before


# =================================================================================
# the two config_io helpers the writer needed
# =================================================================================


def bare_filter_entry(**overrides: Any) -> RawEntry:
    fields: dict[str, Any] = {
        "tag": "filter",
        "name": "PEQ_1_1",
        "addr": 838,
        "line": 1,
        "family": "PEQ_N_N",
        "indexes": (1, 1),
        "children": (("freq", "20"), ("dec", "1,0,0,0,0"), ("hex", "3f800000,0,0,0,0")),
    }
    fields.update(overrides)
    return RawEntry(**fields)


class TestRawEntrySetChild:
    def test_an_existing_child_is_replaced_in_place(self, template: Any) -> None:
        entry = template.entry("PEQ_1_1")
        entry.set_child("q", "0.9")
        assert tuple(tag for tag, _ in entry.children) == (
            "freq",
            "q",
            "boost",
            "type",
            "bypass",
            "dec",
            "hex",
        )
        assert entry.child("q") == "0.9" and entry.is_dirty

    def test_a_missing_child_lands_in_the_documented_order(self) -> None:
        entry = bare_filter_entry()
        entry.set_child("bypass", "0")
        entry.set_child("q", "0.7")
        entry.set_child("type", "PK")
        assert tuple(tag for tag, _ in entry.children) == (
            "freq",
            "q",
            "type",
            "bypass",
            "dec",
            "hex",
        )

    def test_the_value_children_still_go_through_set_value(self) -> None:
        with pytest.raises(MalformedSettingsError, match="goes through set_value"):
            bare_filter_entry().set_child("hex", "00000000")

    def test_a_child_the_element_type_does_not_have_is_refused(self) -> None:
        with pytest.raises(MalformedSettingsError, match="a filter has no <colour> child"):
            bare_filter_entry().set_child("colour", "blue")
        item = bare_filter_entry(tag="item", name="DGain_1_0", children=(("dec", "0"),))
        with pytest.raises(MalformedSettingsError, match="an item has no <colour> child"):
            item.set_child("colour", "blue")


# =================================================================================
# minirew xml write
# =================================================================================


class TestCli:
    def run(self, *argv: str, capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
        code = main(list(argv))
        captured = capsys.readouterr()
        return code, captured.out, captured.err

    def test_write_produces_the_same_bytes_the_library_does(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        target = tmp_path / "cli.xml"
        code, out, err = self.run(
            "xml",
            "write",
            "--template",
            str(TEMPLATE),
            "--plan",
            str(PLAN_PATH),
            "--stamp",
            "2024-06-15T09:00:00Z",
            "--out",
            str(target),
            capsys=capsys,
        )
        assert code == 0 and err == ""
        assert target.read_bytes() == GOLDEN.read_bytes()
        assert "wrote 95095 bytes" in out

    def test_json_output_carries_the_report(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        code, out, _ = self.run(
            "--json",
            "xml",
            "write",
            "--template",
            str(TEMPLATE),
            "--plan",
            str(PLAN_PATH),
            "--dry-run",
            capsys=capsys,
        )
        payload = json.loads(out)
        assert code == 0 and payload["dry_run"] is True
        assert payload["out"] is None and payload["bytes"] == GOLDEN.stat().st_size
        assert any("adv" in warning for warning in payload["warnings"])

    def test_a_dry_run_writes_no_file(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        target = tmp_path / "never.xml"
        code, _, _ = self.run(
            "xml",
            "write",
            "--template",
            str(TEMPLATE),
            "--plan",
            str(PLAN_PATH),
            "--out",
            str(target),
            "--dry-run",
            capsys=capsys,
        )
        assert code == 0
        assert not target.exists()

    def test_an_out_is_required_unless_the_run_is_dry(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, _, err = self.run(
            "xml",
            "write",
            "--template",
            str(TEMPLATE),
            "--plan",
            str(PLAN_PATH),
            capsys=capsys,
        )
        assert code == 2 and "--out" in err

    def test_a_bad_stamp_is_one_line_on_stderr(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        code, _, err = self.run(
            "xml",
            "write",
            "--template",
            str(TEMPLATE),
            "--plan",
            str(PLAN_PATH),
            "--stamp",
            "yesterday",
            "--out",
            str(tmp_path / "x.xml"),
            capsys=capsys,
        )
        assert code == 2 and "ISO-8601" in err and "Traceback" not in err

    def test_a_refusal_is_exit_2_with_the_budget_in_the_message(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        plan = tmp_path / "loud.toml"
        plan.write_text(
            "[[channel]]\noutput = 1\n[[channel.peq]]\nfreq_hz = 30\ngain_db = 9\n"
            "[[channel.peq]]\nfreq_hz = 60\ngain_db = 9\n"
            "[[channel.peq]]\nfreq_hz = 90\ngain_db = 9\n"
        )
        target = tmp_path / "loud.xml"
        code, _, err = self.run(
            "xml",
            "write",
            "--template",
            str(TEMPLATE),
            "--plan",
            str(plan),
            "--out",
            str(target),
            capsys=capsys,
        )
        assert code == 2
        assert "headroom budget" in err and "Traceback" not in err
        assert not target.exists()

    def test_a_structural_refusal_names_its_problem_once(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        """The summary line and the detail line must not be the same sentence twice."""
        plan = tmp_path / "odd.toml"
        plan.write_text("[[channel]]\noutput = 7\n[[channel.crossover]]\nslot = 3\nfreq_hz = 100\n")
        code, _, err = self.run(
            "xml",
            "write",
            "--template",
            str(TEMPLATE),
            "--plan",
            str(plan),
            "--dry-run",
            capsys=capsys,
        )
        assert code == 2
        assert err.count("slot 3 does not exist") == 1
        assert "refused, 1 problem" in err and "Traceback" not in err

    def test_truncate_peq_buys_an_overflow_at_the_price_of_a_warning(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        peq = "".join(
            f"[[channel.peq]]\nfreq_hz = {40 * index}\nq = 1\ngain_db = -{index}\n"
            for index in range(1, 12)
        )
        plan = tmp_path / "many.toml"
        plan.write_text(f"[[channel]]\noutput = 1\n{peq}")
        target = tmp_path / "many.xml"
        code, out, _ = self.run(
            "xml",
            "write",
            "--template",
            str(TEMPLATE),
            "--plan",
            str(plan),
            "--truncate-peq",
            "--out",
            str(target),
            capsys=capsys,
        )
        assert code == 0 and target.is_file()
        assert "dropped" in out

    def test_the_group_needs_its_subcommand(self) -> None:
        with pytest.raises(SystemExit) as exit_info:
            main(["xml"])
        assert exit_info.value.code == 2

    def test_the_stub_list_no_longer_contains_xml(self) -> None:
        assert "xml" not in STUB_COMMANDS


class TestPlanParsingEdges:
    """Every rejection path of the loader, so the message is not a surprise later."""

    @pytest.mark.parametrize(
        ("mapping", "pattern"),
        [
            ({"channel": [{"output": 1, "gain_db": [1]}]}, "expected a number"),
            ({"channel": [{"output": 1, "gain_db": float("inf")}]}, "finite number"),
            ({"channel": [3]}, "expected a table"),
            ({"channel": {}}, "expected a list of tables"),
            ({"channel": [{"output": 1, "peq": 3}]}, r"\.peq: expected a list of tables"),
            (
                {"channel": [{"output": 1, "crossover": 3}]},
                r"\.crossover: expected a list of tables",
            ),
            ({"bass_management": {"managed_outputs": 1.5}}, "expected a list of output numbers"),
            ({"bass_management": {"nonsense": 1}}, "bass_management: unknown key"),
            ({"channel": [{"output": 1, "bypass_crossover": "maybe"}]}, "yes/no value"),
        ],
    )
    def test_a_bad_value_names_its_key(self, mapping: dict, pattern: str) -> None:
        with pytest.raises(SettingsPlanError, match=pattern):
            cw.load_plan(mapping)

    def test_a_scalar_output_list_is_wrapped_not_refused(self) -> None:
        plan = cw.load_plan({"bass_management": {"satellite_outputs": 3}})
        assert plan.outputs == (3,)

    def test_a_flag_written_as_0_or_1_reads_as_a_flag(self) -> None:
        plan = cw.load_plan({"channel": [{"output": 1, "bypass_crossover": 1}]})
        assert plan.channels[0].crossovers[0].bypass is True

    def test_a_filter_geometry_that_cannot_be_designed_is_refused(self) -> None:
        with pytest.raises(SettingsPlanError, match="frequency must be above 0"):
            cw.load_plan({"channel": [{"output": 1, "peq": [{"freq_hz": 0, "gain_db": 1}]}]})
        with pytest.raises(SettingsPlanError, match="Q must be above 0"):
            cw.load_plan(
                {"channel": [{"output": 1, "peq": [{"freq_hz": 100, "q": 0, "gain_db": 1}]}]}
            )

    def test_a_peaking_type_in_a_crossover_slot_is_refused(self) -> None:
        with pytest.raises(SettingsPlanError, match="not a crossover type"):
            cw.load_plan(
                {
                    "channel": [
                        {"output": 1, "crossover": [{"slot": 1, "type": "PK", "freq_hz": 100}]}
                    ]
                }
            )
        with pytest.raises(SettingsPlanError, match="family 'XX'"):
            cw.load_plan({"channel": [{"output": 1, "crossover": [{"family": "xx"}]}]})

    def test_a_plan_level_problem_can_arrive_without_the_loader(self) -> None:
        plan = cw.WritePlan(channels=(cw.ChannelPlan(output=0),), source="direct")
        assert plan.problems() and "outputs 1..8" in plan.problems()[0]

    def test_a_bypassed_filter_and_a_flag_only_crossover_still_render_themselves(self) -> None:
        plan = cw.load_plan(
            {
                "channel": [
                    {
                        "output": 1,
                        "peq": [{"freq_hz": 100, "gain_db": 3, "bypass": True}],
                        "crossover": [{"slot": 5, "bypass": True}],
                    }
                ]
            }
        )
        mapping = plan.to_mapping()["channel"][0]
        assert mapping["peq"][0]["bypass"] is True
        assert mapping["crossover"][0] == {"slot": 5, "family": "BM_BPF", "bypass": True}
        assert plan.channels[0].crossovers[0].passband == ""

    def test_the_report_exposes_which_elements_got_dirty(self) -> None:
        report = write_text_plan("[[channel]]\noutput = 1\ngain_db = 1.0\n")
        assert report.dirty_elements == ("DGain_1_0",)
