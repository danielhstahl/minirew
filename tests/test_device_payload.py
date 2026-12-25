"""A push payload is the preset, not a parallel invention (``mini-yyl.6``).

The claim ADR 0004 Decision 2 leans on for the daemon transport is that JSON is just another
encoding of the file: *the five numbers that would go over the wire are the five words that would go
into the preset's* ``<hex>`` *element*, coefficient for coefficient.  That is only true if the
payload is built from the writer's own output rather than next to it, which is how
:func:`minirew.device.build_push` is written - and it is what this module checks, by writing the
preset for real with ``minirew xml write``'s own entry point and reading the two back.

Everything else a live write would have inherited is pinned here too: the ADR 0002 refusals (a plan
over the head-room budget never becomes a payload), the clamped-gain warnings, the whole-block
ownership that stops a stale filter surviving a three-filter plan, the inverted ``bypass`` mirror,
the "never touch the input side" rule, and the list of plan features the transport cannot carry -
said out loud rather than quietly dropped.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from minirew.device import build_push, duration_of_samples
from minirew.errors import SettingsPlanError
from minirew.minidsp import f32hex, hexf32, load_plan, parse
from minirew.minidsp.config_write import WriteLimits, apply_plan, write_plan

REPO = Path(__file__).resolve().parents[1]
TEMPLATE = REPO / "tests" / "fixtures" / "minidsp" / "Flex HTx-settings-2.xml"
PLAN = REPO / "tests" / "golden" / "minidsp" / "plan.toml"


def channel_payload(push: Any, output: int) -> Any:
    return next(channel for channel in push.channels if channel.output == output)


def applied_template(plan: Any = None) -> Any:
    """The template preset with *plan* applied to it, as the codec models it (in memory)."""
    config = parse(TEMPLATE)
    apply_plan(config, load_plan(PLAN) if plan is None else plan)
    return config


# ---------------------------------------------------------------------------------
# the claim: payload == file
# ---------------------------------------------------------------------------------


class TestThePayloadIsTheFile:
    def test_coefficients_are_the_presets_hex_words_exactly(self, tmp_path: Path) -> None:
        push = build_push(TEMPLATE, PLAN)
        written = tmp_path / "out.xml"
        write_plan(TEMPLATE, PLAN, written)
        preset = parse(written)

        checked = 0
        for channel in push.channels:
            if not channel.peq:
                continue
            model = preset.channel(channel.output)
            for slot in channel.peq:
                coefficient = slot.get("coeff")
                if coefficient is None:
                    continue
                words = model.peq[slot["index"]].coefficients
                sent = (
                    coefficient["b0"],
                    coefficient["b1"],
                    coefficient["b2"],
                    coefficient["a1"],
                    coefficient["a2"],
                )
                assert sent == tuple(words), (
                    f"output {channel.output} slot {slot['index']}: the wire and the file disagree"
                )
                # ... and each of them is exactly one binary32 word, i.e. what `<hex>` prints
                assert all(hexf32(f32hex(value)) == value for value in sent)
                checked += 1
        assert checked == 7, "the golden plan puts seven filters in the path; all seven are checked"

    def test_gains_and_delays_are_read_back_out_of_the_preset(self) -> None:
        push = build_push(TEMPLATE, PLAN)
        config = applied_template()
        for channel in push.channels:
            model = config.channel(channel.output)
            if channel.gain_db is not None:
                assert channel.gain_db == model.gain_db
            if channel.delay_ms is not None:
                assert channel.delay_samples == model.delay_samples
                assert channel.delay_ms == pytest.approx(model.delay_ms)

    def test_the_bypass_flag_is_the_mirror_of_the_files(self, tmp_path: Path) -> None:
        push = build_push(TEMPLATE, PLAN)
        written = tmp_path / "out.xml"
        write_plan(TEMPLATE, PLAN, written)
        preset = parse(written)
        for channel in push.channels:
            for slot in channel.peq:
                model = preset.channel(channel.output).peq[slot["index"]]
                in_path = model.applied and not model.is_pass_through
                assert slot["bypass"] is (not in_path), (
                    "<bypass>0</bypass> means applied (ADR 0001 Decision 5), so the daemon's"
                    " bypass is the mirror of it - and a slot that is applied but an identity"
                    " (docs §7: an empty slot is an applied pass-through) is not in the path"
                )
                assert ("coeff" in slot) is in_path

    def test_the_payload_is_plain_json(self) -> None:
        push = build_push(TEMPLATE, PLAN)
        again = json.loads(json.dumps(push.as_mapping()))
        assert again["payloads"] == push.payloads


# ---------------------------------------------------------------------------------
# what a whole block means
# ---------------------------------------------------------------------------------


class TestThePeqBlockIsOwned:
    def test_a_two_filter_plan_owns_and_parks_all_ten_slots(self) -> None:
        push = build_push(TEMPLATE, PLAN)
        first = channel_payload(push, 1)
        assert len(first.peq) == 10
        assert [slot["bypass"] for slot in first.peq] == [False, False] + [True] * 8

    def test_an_empty_peq_list_clears_the_block(self) -> None:
        plan = {"schema": 1, "channel": [{"output": 7, "peq": []}]}
        push = build_push(TEMPLATE, plan)
        seventh = channel_payload(push, 7)
        assert len(seventh.peq) == 10
        assert all(slot["bypass"] is True for slot in seventh.peq)
        assert all("coeff" not in slot for slot in seventh.peq)

    def test_an_output_the_plan_says_nothing_about_carries_nothing(self) -> None:
        plan = {"schema": 1, "channel": [{"output": 4, "gain_db": 1.0}]}
        push = build_push(TEMPLATE, plan)
        fourth = channel_payload(push, 4)
        assert fourth.peq == ()
        assert fourth.as_mapping() == {"index": 3, "gain": 1.0}


# ---------------------------------------------------------------------------------
# the writer's refusals are the transport's refusals
# ---------------------------------------------------------------------------------


class TestTheWriterGuardsTheWire:
    def test_a_plan_over_the_headroom_budget_never_becomes_a_payload(self) -> None:
        plan = {
            "schema": 1,
            "channel": [
                {
                    "output": 7,
                    "peq": [
                        {"freq_hz": 30.0, "q": 2.0, "gain_db": 12.0},
                        {"freq_hz": 45.0, "q": 2.0, "gain_db": 12.0},
                    ],
                }
            ],
        }
        with pytest.raises(SettingsPlanError, match="headroom"):
            build_push(TEMPLATE, plan)

    def test_a_clamped_gain_is_said_loudly_and_the_wire_gets_the_clamp(self) -> None:
        plan = {"schema": 1, "channel": [{"output": 1, "gain_db": 40.0}]}
        push = build_push(TEMPLATE, plan, limits=WriteLimits())
        assert push.warnings, "a clamped number has to be reported, not swallowed"
        assert channel_payload(push, 1).gain_db == WriteLimits().trim_db[1]

    def test_an_eleventh_filter_is_refused_the_same_way(self) -> None:
        plan = {
            "schema": 1,
            "channel": [
                {
                    "output": 1,
                    "peq": [
                        {"freq_hz": 20.0 + 10.0 * step, "q": 1.0, "gain_db": -1.0}
                        for step in range(11)
                    ],
                }
            ],
        }
        with pytest.raises(SettingsPlanError):
            build_push(TEMPLATE, plan)


# ---------------------------------------------------------------------------------
# what the transport cannot carry, and what it must never touch
# ---------------------------------------------------------------------------------


class TestWhatTheTransportRefusesToShow:
    def test_bass_management_is_reported_as_not_representable(self) -> None:
        push = build_push(TEMPLATE, PLAN)
        text = " ".join(push.not_representable)
        assert "crossover" in text
        assert "bass-management gain" in text
        assert "partial write" in text

    def test_a_plan_with_only_trims_is_representable_whole(self) -> None:
        plan = {"schema": 1, "channel": [{"output": 2, "gain_db": -3.0, "delay_ms": 6.0}]}
        assert build_push(TEMPLATE, plan).not_representable == ()

    def test_no_payload_can_name_the_input_side(self) -> None:
        """The input bank is off limits (ADR 0004 Decision 4): not even as an empty key."""
        push = build_push(TEMPLATE, PLAN)
        for body in push.payloads:
            assert set(body) <= {"index", "gain", "delay", "peq"}
        assert "inputs" not in json.dumps(push.as_mapping())

    def test_peq_slot_indices_are_zero_based(self) -> None:
        first = channel_payload(build_push(TEMPLATE, PLAN), 1)
        assert [slot["index"] for slot in first.peq] == list(range(10))

    def test_the_upstream_commands_are_zero_based_and_escape_a_negative_gain(self) -> None:
        plan = {"schema": 1, "channel": [{"output": 3, "gain_db": -2.5, "delay_ms": 3.0}]}
        commands = build_push(TEMPLATE, plan).cli_commands
        assert any(command.endswith("output 2 gain -- -2.5") for command in commands)
        assert any(command.endswith("output 2 delay 3") for command in commands)


class TestDurationRendering:
    def test_a_whole_sample_count_is_the_value_and_the_duration_is_a_rendering(self) -> None:
        assert duration_of_samples(576) == {"secs": 0, "nanos": 12_000_000}
        assert duration_of_samples(48_000) == {"secs": 1, "nanos": 0}
        assert duration_of_samples(54_000) == {"secs": 1, "nanos": 125_000_000}
        assert duration_of_samples(1) == {"secs": 0, "nanos": round(1e9 / 48_000)}

    def test_a_payload_delay_is_the_sample_count_not_a_guess(self) -> None:
        push = build_push(TEMPLATE, PLAN)
        body = channel_payload(push, 1).as_mapping()
        assert body["delay"] == {"secs": 0, "nanos": 12_000_000}


def test_load_plan_and_build_push_agree_on_the_plan_object() -> None:
    """``build_push`` takes a path, a mapping or a parsed plan and means the same thing each time."""
    from_path = build_push(TEMPLATE, PLAN)
    from_mapping = build_push(TEMPLATE, load_plan(PLAN))
    assert from_path.payloads == from_mapping.payloads
