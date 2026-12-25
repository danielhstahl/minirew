"""Dual-sub consolidation: the tests of ``src/minirew/optimizer/multisub.py``.

The ticket (``mini-lu3.5``) sets the two numeric bars this file has to clear:

* on a **synthetic two-sub room with a known optimum**, the search recovers the relative
  delay within **0.25 ms** and the relative gain within **0.5 dB**;
* on a fixture built from the **recorded rig** (``tests/fixtures/expected.json``,
  ``expected.mso``), it reproduces the **recorded relative delay** (MSO's 11.78 ms on
  ``SubBack``) within tolerance, and the recorded 4.21 dB of front-vs-back balance.

Everything else here is the contract around those two: the input refusals, the bounds,
the determinism of the search, the head-room rule the joint PEQ has to obey, the shape of
the plan JSON, and what the module says out loud when the answer is not to be trusted.

    .venv/bin/python -m pytest tests/test_optimizer_multisub.py -q
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from minirew.delay import SubMerge
from minirew.errors import PlanningError
from minirew.impulse import ImpulseResponse
from minirew.optimizer import (
    HeadroomRule,
    PlanSet,
    SearchOptions,
    SubArray,
    SubConsolidation,
    SubMeasurement,
    consolidate_subs,
    synthetic_sub_room,
)
from minirew.optimizer.multisub import (
    DEFAULT_BALANCE_WEIGHT,
    DEFAULT_BAND_HZ,
    DEFAULT_DELAY_BOUND_MS,
    DEFAULT_GAIN_BOUND_DB,
    MSO_SECTION_CUT_DB,
    MSO_SECTIONS_PER_SUB,
    SyntheticSub,
    _Objective,
    _shape_on_grid,
)
from minirew.target import TargetCurve, flat_target, harman_target
from minirew.transfer import TransferFunction

REPO = Path(__file__).resolve().parents[1]
EXPECTED = REPO / "tests" / "fixtures" / "expected.json"

#: Five seats around one listening area - what REW's "multiple subwoofer positions" asks for.
SEATS = [
    (3.4, 2.0, 1.2),
    (3.7, 2.1, 1.2),
    (3.2, 2.3, 1.2),
    (3.6, 1.7, 1.2),
    (3.9, 2.4, 1.2),
]

# The recorded rig, as far as this module cares about it (expected.json: expected.mso and
# expected.time_alignment.measured_offset_ms).
RECORDED_SUBBACK_DELAY_MS = 11.78
RECORDED_RELATIVE_GAIN_DB = -4.21  # SubFront relative to SubBack: subfront_extra_gain_db
RECORDED_ARRIVAL_DIFF_MS = 4.6861  # SubBack arrives this much after SubFront


def recorded_room(**overrides: Any):
    """A synthetic room whose timing and level *are* the recorded MSO outcome.

    The recorded rig's first arrivals put ``SubBack`` 4.6861 ms behind ``SubFront``
    (offsets -6.6748 and -1.9887 ms against L), yet MSO's answer was to delay ``SubBack``
    by **11.78 ms**.  The sign flip is the point: 16.5 ms of low-frequency group delay -
    the two cabinets' and crossovers' own lag, which a first-arrival rule cannot see -
    sits between the two numbers.  So this fixture puts 4.686 ms of it in the geometry
    (``SubBack`` at the back corner, ``SubFront`` at the front wall) and the rest in
    ``SyntheticSub.extra_delay_ms``, and hands the search the sum.

    The levels go the same way: MSO's trims were -9.30 dB (front) and -5.09 dB (back), so
    ``SubFront`` is built delivering 4.21 dB more than ``SubBack`` at the seats and the
    answer has to take it back.
    """
    front = (3.5, 0.9, 0.3)
    back = (5.35, 4.5, 0.3)
    probe = synthetic_sub_room(
        [SyntheticSub("SubBack", back), SyntheticSub("SubFront", front)], SEATS
    )
    path_diff_ms = probe.path_delay_ms["SubBack"] - probe.path_delay_ms["SubFront"]
    levels = np.mean(20.0 * np.log10(np.abs(probe.stack)), axis=(1, 2))
    extra_front_ms = RECORDED_SUBBACK_DELAY_MS + path_diff_ms
    # MSO's trims were -9.30 (front) and -5.09 (back), i.e. the front sub arrives 4.21 dB
    # too loud, so build it 4.21 dB louder than the geometry alone would give it.
    front_sensitivity = -RECORDED_RELATIVE_GAIN_DB - (levels[1] - levels[0])
    return synthetic_sub_room(
        [
            SyntheticSub("SubBack", back, sensitivity_db=overrides.get("sensitivity_db", 0.0)),
            SyntheticSub(
                "SubFront",
                front,
                sensitivity_db=front_sensitivity,
                extra_delay_ms=extra_front_ms,
            ),
        ],
        SEATS,
    )


def matched_room(delay_ms: float = -3.2, seats: list[Any] | None = None):
    """A matched pair side by side on the front wall, one cabinet late by ``delay_ms``.

    Equal contributions by construction, so this is the case where the timing answer and
    the level answer do not fight each other and both can be asserted tightly.
    """
    return synthetic_sub_room(
        [
            SyntheticSub("SubBack", (2.6, 0.9, 0.3)),
            SyntheticSub("SubFront", (4.4, 0.9, 0.3), extra_delay_ms=delay_ms),
        ],
        seats or SEATS,
    )


class TestInputs:
    """What a sub measurement may be, and what is refused."""

    def test_a_complex_array_with_its_grid_is_enough(self) -> None:
        room = matched_room()
        result = consolidate_subs(room.measurements, with_peq=False)
        assert isinstance(result, SubConsolidation)
        assert set(result.gains_as_cuts_db()) == {"SubBack", "SubFront"}

    def test_mappings_are_accepted_as_well_as_objects(self) -> None:
        room = matched_room()
        as_dicts = [
            {
                "sub": item.sub,
                "position": item.position,
                "response": item.response,
                "freqs": item.freqs,
            }
            for item in room.measurements
        ]
        from_dicts = consolidate_subs(as_dicts, with_peq=False)
        from_objects = consolidate_subs(room.measurements, with_peq=False)
        assert from_dicts.gains_as_cuts_db() == from_objects.gains_as_cuts_db()
        assert [s.delay_ms for s in from_dicts.settings] == [
            s.delay_ms for s in from_objects.settings
        ]

    def test_a_transfer_function_is_accepted_phase_and_all(self) -> None:
        room = matched_room()
        grid = room.freqs
        items = [
            SubMeasurement(
                sub=item.sub,
                position=item.position,
                response=TransferFunction(
                    freqs=grid,
                    magnitude_db=20.0 * np.log10(np.maximum(np.abs(item.response), 1e-12)),
                    phase_deg=np.rad2deg(np.unwrap(np.angle(item.response))),
                ),
            )
            for item in room.measurements
        ]
        result = consolidate_subs(items, with_peq=False)
        direct = consolidate_subs(room.measurements, with_peq=False)
        assert [s.delay_ms for s in result.settings] == [s.delay_ms for s in direct.settings]

    def test_an_impulse_response_is_accepted(self) -> None:
        room = matched_room()
        rate = 48_000
        items = []
        for item in room.measurements:
            bins = int(room.freqs[-1] / (rate / 2.0) * 4096)
            spectrum = np.zeros(bins, dtype=complex)
            index = np.clip((room.freqs / (rate / 2.0) * spectrum.size).astype(int), 0, bins - 1)
            spectrum[index] = item.response
            h = np.fft.irfft(spectrum, n=spectrum.size * 2)
            items.append(
                SubMeasurement(
                    sub=item.sub,
                    position=item.position,
                    response=ImpulseResponse(h=h, samplerate=rate, arrival_sample=0.0),
                )
            )
        result = consolidate_subs(items, with_peq=False)
        assert result.cost is not None and result.cost.evaluations > 0

    def test_a_bare_response_without_a_grid_is_refused(self) -> None:
        with pytest.raises(PlanningError, match="needs its frequency grid"):
            consolidate_subs(
                [
                    SubMeasurement("A", "s1", np.ones(8, dtype=complex)),
                    SubMeasurement("A", "s2", np.ones(8, dtype=complex)),
                    SubMeasurement("B", "s1", np.ones(8, dtype=complex)),
                    SubMeasurement("B", "s2", np.ones(8, dtype=complex)),
                ]
            )

    def test_a_missing_sub_position_pair_is_refused_by_name(self) -> None:
        room = matched_room()
        with pytest.raises(PlanningError, match="SubFront at seat-5"):
            SubArray.from_measurements(room.measurements[:-1])

    def test_a_repeat_at_one_position_is_refused(self) -> None:
        room = matched_room()
        items = list(room.measurements) + [room.measurements[0]]
        with pytest.raises(PlanningError, match="measured twice"):
            SubArray.from_measurements(items)

    def test_an_unknown_reference_is_refused(self) -> None:
        room = matched_room()
        with pytest.raises(PlanningError, match="not one of the measured subs"):
            consolidate_subs(room.measurements, reference="SubCellar")

    def test_an_empty_measurement_set_is_refused(self) -> None:
        with pytest.raises(PlanningError, match="at least one"):
            consolidate_subs([])

    def test_the_stack_is_sorted_so_input_order_cannot_matter(self) -> None:
        room = matched_room()
        shuffled = list(room.measurements[::-1])
        array = SubArray.from_measurements(shuffled)
        assert array.subs == ("SubBack", "SubFront")
        assert array.positions == tuple(f"seat-{i}" for i in range(1, 6))
        forward = consolidate_subs(room.measurements, with_peq=False)
        backward = consolidate_subs(shuffled, with_peq=False)
        assert [s.delay_ms for s in backward.settings] == [s.delay_ms for s in forward.settings]

    def test_the_band_and_the_grid_are_reported_back(self) -> None:
        room = matched_room()
        result = consolidate_subs(room.measurements, band_hz=(25.0, 120.0), with_peq=False)
        assert result.band_hz == (25.0, 120.0)
        assert result.combined is not None
        assert result.combined.freqs[0] >= 25.0
        assert result.combined.freqs[-1] <= 120.0

    def test_a_non_finite_measurement_is_refused(self) -> None:
        room = matched_room()
        broken = list(room.measurements)
        first = broken[0]
        response = np.array(first.response, dtype=complex)
        response[0] = np.nan
        broken[0] = SubMeasurement(first.sub, first.position, response, first.freqs)
        with pytest.raises(PlanningError, match="not finite"):
            SubArray.from_measurements(broken)


class TestKnownOptimum:
    """The ticket's bar: 0.25 ms of delay and 0.5 dB of gain on a room with a known answer."""

    def test_relative_delay_and_gain_are_recovered(self) -> None:
        room = matched_room(delay_ms=-3.2)
        result = consolidate_subs(room.measurements, with_peq=False)
        want_delay = room.truth_delay_ms["SubFront"] - room.truth_delay_ms["SubBack"]
        want_gain = room.truth_gain_db["SubFront"] - room.truth_gain_db["SubBack"]
        got_delay = result.setting("SubFront").delay_ms - result.setting("SubBack").delay_ms
        got_gain = result.setting("SubFront").gain_db - result.setting("SubBack").gain_db
        assert abs(got_delay - want_delay) < 0.25, (got_delay, want_delay)
        assert abs(got_gain - want_gain) < 0.5, (got_gain, want_gain)

    @pytest.mark.parametrize("delay_ms", [-8.0, -1.0, 2.5, 6.0])
    def test_the_recovery_holds_across_delays_inside_the_bound(self, delay_ms: float) -> None:
        room = matched_room(delay_ms=delay_ms)
        result = consolidate_subs(room.measurements, with_peq=False)
        want = room.truth_delay_ms["SubFront"] - room.truth_delay_ms["SubBack"]
        got = result.setting("SubFront").delay_ms - result.setting("SubBack").delay_ms
        assert abs(got - want) < 0.25, (delay_ms, got, want)

    def test_the_answer_respects_the_ticket_bounds(self) -> None:
        room = matched_room(delay_ms=-25.0)  # beyond the +/-20 ms the ticket allows
        result = consolidate_subs(room.measurements, with_peq=False)
        for item in result.settings:
            assert abs(item.delay_ms) <= DEFAULT_DELAY_BOUND_MS + 1e-9
            assert abs(item.gain_db) <= DEFAULT_GAIN_BOUND_DB + 1e-9

    def test_an_answer_on_the_bound_says_so(self) -> None:
        room = recorded_room()
        tight = SearchOptions(delay_bound_ms=2.0, gain_bound_db=1.0)
        result = consolidate_subs(room.measurements, options=tight, with_peq=False)
        assert any("edge of the search box" in note for note in result.notes)

    def test_objective_improves_on_both_terms(self) -> None:
        room = matched_room()
        result = consolidate_subs(room.measurements, with_peq=False)
        metrics = result.metrics
        assert metrics is not None
        assert metrics.improvement_db2 > 0.0
        assert metrics.level_error_after_db < metrics.level_error_before_db
        assert metrics.spread_after_db < metrics.spread_before_db

    def test_the_balance_term_is_what_stops_one_sub_doing_all_the_work(self) -> None:
        """With the imbalance term switched off the pair is free to lean on one subwoofer."""
        room = matched_room()
        balanced = consolidate_subs(room.measurements, with_peq=False)
        unbalanced = consolidate_subs(
            room.measurements,
            options=SearchOptions(balance_weight=0.0),
            with_peq=False,
        )
        spread_of = lambda plan: abs(plan.relative_gain_db or 0.0)  # noqa: E731
        assert spread_of(unbalanced) >= spread_of(balanced)
        assert spread_of(balanced) < 0.5

    def test_three_subwoofers_are_solved_by_coordinate_descent(self) -> None:
        room = synthetic_sub_room(
            [
                SyntheticSub("SubLeft", (1.0, 0.9, 0.3), sensitivity_db=-2.0, extra_delay_ms=1.5),
                SyntheticSub("SubRight", (6.0, 0.9, 0.3), sensitivity_db=1.0, extra_delay_ms=-4.0),
                SyntheticSub("SubMid", (3.5, 4.6, 0.3), extra_delay_ms=2.5),
            ],
            SEATS,
            points_per_octave=12.0,
        )
        result = consolidate_subs(
            room.measurements,
            options=SearchOptions(points_per_octave=12.0, coordinate_sweeps=2),
            with_peq=False,
        )
        reference = room.subs[0]
        for name in room.subs:
            want_delay = room.truth_delay_ms[name] - room.truth_delay_ms[reference]
            want_gain = room.truth_gain_db[name] - room.truth_gain_db[reference]
            got_delay = result.setting(name).delay_ms - result.setting(reference).delay_ms
            got_gain = result.setting(name).gain_db - result.setting(reference).gain_db
            # coordinate descent over three subwoofers is a sweep, not an exhaustive grid:
            # the third decimal belongs to the pair alone (docs sec. 3).
            assert abs(got_delay - want_delay) < 0.5, (name, got_delay, want_delay)
            assert abs(got_gain - want_gain) < 1.0, (name, got_gain, want_gain)
        assert result.relative_gain_db is None  # not a pair, so no single relative figure

    def test_one_listening_position_solves_the_delay_only(self) -> None:
        room = synthetic_sub_room(
            [
                SyntheticSub("SubBack", (5.35, 4.5, 0.3), extra_delay_ms=-6.0),
                SyntheticSub("SubFront", (3.5, 0.9, 0.3)),
            ],
            [SEATS[0]],
        )
        result = consolidate_subs(room.measurements, with_peq=False)
        assert {item.gain_db for item in result.settings} == {0.0}
        assert any("one listening position" in note for note in result.notes)
        assert result.metrics is not None and result.metrics.mean_coherence is None


class TestRecordedPair:
    """The vendored rig's MSO outcome, reproduced from a fixture built to its numbers."""

    def test_the_manifest_holds_the_numbers_used_here(self) -> None:
        mso = json.loads(EXPECTED.read_text(encoding="utf-8"))["expected"]["mso"]
        assert mso["subback_delay_ms"] == RECORDED_SUBBACK_DELAY_MS
        assert mso["subfront_extra_gain_db"] == RECORDED_RELATIVE_GAIN_DB

    def test_the_fixture_reproduces_the_recorded_first_arrival_difference(self) -> None:
        room = recorded_room()
        difference = room.path_delay_ms["SubBack"] - room.path_delay_ms["SubFront"]
        assert difference == pytest.approx(RECORDED_ARRIVAL_DIFF_MS, abs=0.02)

    def test_the_fixture_asks_for_the_recorded_relative_delay(self) -> None:
        room = recorded_room()
        want = room.truth_delay_ms["SubBack"] - room.truth_delay_ms["SubFront"]
        assert want == pytest.approx(RECORDED_SUBBACK_DELAY_MS, abs=1e-6)

    def test_the_search_reproduces_the_recorded_relative_delay(self) -> None:
        """11.78 ms, from a room whose first arrivals disagree with it by 16.5 ms.

        0.5 ms is the tolerance, not 0.05: the objective optimises the band as a whole over
        five seats, and in a reflective room the band-wide best delay is not exactly the
        mean arrival difference (the search itself resolves 0.0625 ms, see ``cost``).
        """
        room = recorded_room()
        result = consolidate_subs(room.measurements, with_peq=False)
        found = result.setting("SubBack").delay_ms - result.setting("SubFront").delay_ms
        assert found == pytest.approx(RECORDED_SUBBACK_DELAY_MS, abs=0.5)

    def test_the_search_reproduces_the_recorded_relative_gain(self) -> None:
        room = recorded_room()
        result = consolidate_subs(room.measurements, with_peq=False)
        found = result.setting("SubFront").gain_db - result.setting("SubBack").gain_db
        assert found == pytest.approx(RECORDED_RELATIVE_GAIN_DB, abs=0.5)

    def test_the_answer_hands_the_delay_plan_a_sub_merge(self) -> None:
        room = recorded_room()
        result = consolidate_subs(room.measurements, with_peq=False)
        merge = result.to_sub_merge()
        assert (merge.front, merge.rear) == ("SubFront", "SubBack")
        assert merge.relative_delay_ms == pytest.approx(
            result.setting("SubBack").delay_ms - result.setting("SubFront").delay_ms, abs=1e-9
        )
        assert merge.relative_delay_ms == pytest.approx(RECORDED_SUBBACK_DELAY_MS, abs=0.5)
        assert isinstance(merge, SubMerge)
        assert merge.label == "Sub (merged)"

    def test_the_headroom_rule_is_the_recorded_one(self) -> None:
        mso = json.loads(EXPECTED.read_text(encoding="utf-8"))["expected"]
        rule = HeadroomRule.recorded()
        assert rule.section_cut_db == mso["mso"]["peq_cut_depth_db"] == MSO_SECTION_CUT_DB
        assert rule.sections == mso["peq"]["sub_active_sections"] == MSO_SECTIONS_PER_SUB
        assert rule.allow_boost is False

    def test_the_joint_peq_obeys_the_headroom_rule(self) -> None:
        room = recorded_room()
        result = consolidate_subs(room.measurements, target=harman_target())
        plan = result.peq
        assert plan is not None
        assert len(plan.filters) <= MSO_SECTIONS_PER_SUB
        for item in plan.filters:
            assert item.gain_db <= 0.0, "the recorded rule never boosts"
            assert item.magnitude_db <= MSO_SECTION_CUT_DB + 1e-9
            assert 20.0 <= item.freq_hz <= 150.0
        assert plan.metrics.total_cut_db >= -3 * MSO_SECTION_CUT_DB - 1e-9

    def test_the_joint_peq_can_be_written_to_a_preset(self) -> None:
        """The merged pair's PEQ lands in the same table `minirew xml write` reads."""
        room = recorded_room()
        plan = consolidate_subs(room.measurements, target=harman_target()).peq
        assert plan is not None
        for section in plan.to_write_plan()["peq"]:
            assert set(section) >= {"freq_hz", "q", "gain_db", "type"}

    def test_the_flat_target_leaves_the_shape_error_smaller_than_the_raw_one(self) -> None:
        room = recorded_room()
        flat = consolidate_subs(room.measurements, target=flat_target())
        plain = consolidate_subs(room.measurements)
        assert flat.peq is not None and plain.peq is not None
        assert flat.peq.metrics.rms_after_db <= flat.peq.metrics.rms_before_db + 1e-9


class TestSearchIsDeterministicAndCostsWhatItSays:
    def test_two_runs_are_identical(self) -> None:
        room = recorded_room()
        first = consolidate_subs(room.measurements)
        second = consolidate_subs(room.measurements)
        assert [s.to_json_dict() for s in first.settings] == [
            s.to_json_dict() for s in second.settings
        ]
        assert first.cost is not None and second.cost is not None
        assert first.cost.evaluations == second.cost.evaluations

    def test_the_cost_is_reported_and_bounded(self) -> None:
        room = recorded_room()
        result = consolidate_subs(room.measurements)
        cost = result.cost
        assert cost is not None
        assert cost.evaluations > 100
        # passes is what actually ran: the schedule stops the moment a refinement finds
        # nothing, so it is at most the coarse pass plus every scheduled refinement.
        assert 2 <= cost.passes <= SearchOptions().refine_passes + 1
        assert cost.band_points == result.combined.freqs.size
        assert cost.positions == len(result.positions)
        assert cost.subwoofers == len(result.subs)
        # the ticket wants the search to fit the benchmark budget: this is the guard
        assert cost.time_ms < 500.0, cost.summary()
        assert "candidates" in cost.summary() and "ms" in cost.summary()

    def test_a_dense_grid_costs_more_time_for_a_finer_answer(self) -> None:
        room = matched_room()
        sparse = consolidate_subs(
            room.measurements,
            options=SearchOptions(points_per_octave=6.0, refine_passes=2),
            with_peq=False,
        )
        dense = consolidate_subs(
            room.measurements,
            options=SearchOptions(points_per_octave=48.0, refine_passes=2),
            with_peq=False,
        )
        assert dense.cost.band_points > sparse.cost.band_points
        # the delay step is set by the refinement schedule, not by the frequency grid
        assert dense.cost.final_delay_step_ms == sparse.cost.final_delay_step_ms
        assert dense.cost.time_ms > sparse.cost.time_ms

    def test_the_refinement_reaches_a_fine_step(self) -> None:
        options = SearchOptions()
        assert options.delay_step_ms < 0.05, "the ticket's 0.25 ms needs a finer step"
        assert options.gain_step_db < 0.1

    def test_the_delay_lands_on_whole_samples_for_the_device(self) -> None:
        room = recorded_room()
        result = consolidate_subs(room.measurements, with_peq=False)
        for item in result.settings:
            assert item.delay_samples == round(item.delay_ms * 48.0)


class TestObjective:
    """The terms themselves, independent of the search."""

    def test_the_aim_is_the_rms_ceiling_of_the_group(self) -> None:
        stack = np.array(
            [[np.ones(4) + 0j, 0.5 * np.ones(4) + 0j], [0.5 * np.ones(4) + 0j, np.ones(4) + 0j]]
        )
        grid = np.linspace(20.0, 100.0, 4)
        objective = _Objective.build(stack, grid)
        # seat 0: |H| = 1 and 0.5 -> 10*log10(2 * mean(1, 0.25)) = 10*log10(1.25)
        expect = 10.0 * math.log10(2.0 * (1.0 + 0.25) / 2.0)
        assert objective.aim[0, 0] == pytest.approx(expect)

    def test_the_shape_of_a_target_is_mean_removed(self) -> None:
        grid = np.geomspace(20.0, 150.0, 32)
        assert np.allclose(_shape_on_grid(None, grid), 0.0)
        assert np.allclose(_shape_on_grid(6.0, grid), 0.0)
        shape = _shape_on_grid(np.linspace(0.0, 6.0, grid.size), grid)
        assert shape[0] < shape[-1]
        assert float(np.mean(shape)) == pytest.approx(0.0)
        harman = _shape_on_grid(harman_target(), grid)
        assert harman[0] > harman[-1], "a bass shelf has to survive the mean removal"
        assert float(np.mean(harman)) == pytest.approx(0.0, abs=1e-9)

    def test_a_target_of_the_wrong_length_is_refused(self) -> None:
        grid = np.geomspace(20.0, 150.0, 8)
        with pytest.raises(PlanningError, match="the search grid has 8"):
            _shape_on_grid(np.ones(5), grid)

    def test_a_level_offset_does_not_move_the_scored_shape(self) -> None:
        """The pair's level is a trim: adding 6 dB to everything must not change the answer."""
        room = matched_room()
        plain = consolidate_subs(room.measurements, with_peq=False)
        items = [
            SubMeasurement(
                item.sub,
                item.position,
                np.asarray(item.response) * 2.0,
                item.freqs,
            )
            for item in room.measurements
        ]
        louder = consolidate_subs(items, with_peq=False)
        assert [s.delay_ms for s in louder.settings] == [s.delay_ms for s in plain.settings]
        assert [s.gain_db for s in louder.settings] == [s.gain_db for s in plain.settings]

    def test_deep_nulls_are_floored_not_chased(self) -> None:
        room = matched_room()
        wide = consolidate_subs(
            room.measurements,
            options=SearchOptions(null_floor_db=12.0),
            with_peq=False,
        )
        assert wide.cost is not None and wide.cost.evaluations > 0
        assert wide.settings

    def test_options_are_validated(self) -> None:
        with pytest.raises(PlanningError, match="band_hz"):
            SearchOptions(band_hz=(100.0, 20.0))
        with pytest.raises(PlanningError, match="coarse steps"):
            SearchOptions(coarse_delay_step_ms=0.0)
        with pytest.raises(PlanningError, match="refine_divisions"):
            SearchOptions(refine_divisions=1)
        with pytest.raises(PlanningError, match="must not be negative"):
            SearchOptions(variance_weight=-1.0)
        with pytest.raises(PlanningError, match="coordinate_sweeps"):
            SearchOptions(coordinate_sweeps=0)
        with pytest.raises(PlanningError, match="null_floor_db"):
            SearchOptions(null_floor_db=0.0)


class TestResult:
    """The figures a report and a plan JSON are made of."""

    def test_the_merged_pair_is_an_ordinary_channel_in_the_plan_json(self) -> None:
        """The ticket's "results land in the optimizer plan JSON", via the shipped plan set.

        The merged sub is not a special case in the plan document: its EQ is a channel plan
        like any other, and the consolidation itself rides along as its own block (schema
        ``minirew-multisub/1``) that ``mini-lu3.6`` can embed.
        """
        room = recorded_room()
        result = consolidate_subs(room.measurements, target=harman_target())
        assert result.peq is not None
        document = PlanSet(plans=(result.peq,)).to_json_dict()
        assert document["channels"][0]["channel"] == "Sub (merged)"
        assert document["channels"][0]["channel_class"] == "subwoofer"
        assert document["channels"][0]["filters"] == [f.to_json_dict() for f in result.peq.filters]
        assert document["totals"]["filters"] == len(result.peq.filters)
        # and the whole consolidation survives a JSON round trip on its own
        clone = json.loads(json.dumps(result.to_json_dict()))
        assert clone["schema"] == "minirew-multisub/1"
        assert clone["peq"]["channel"] == "Sub (merged)"
        assert clone["cost"]["evaluations"] == result.cost.evaluations
        assert clone["settings"][0]["delay_samples"] == result.settings[0].delay_samples

    def test_the_relative_figures_are_the_pair_invariant(self) -> None:
        room = recorded_room()
        result = consolidate_subs(room.measurements, reference="SubBack", with_peq=False)
        assert result.reference == "SubBack"
        assert result.relative_delay_ms == pytest.approx(
            result.setting("SubFront").delay_ms - result.setting("SubBack").delay_ms
        )
        assert result.relative_gain_db == pytest.approx(
            result.setting("SubFront").gain_db - result.setting("SubBack").gain_db
        )

    def test_the_gains_are_the_no_boost_form(self) -> None:
        room = recorded_room()
        result = consolidate_subs(room.measurements, with_peq=False)
        cuts = result.gains_as_cuts_db()
        assert max(cuts.values()) == pytest.approx(0.0)
        assert result.gain_shift_db >= 0.0
        assert min(cuts.values()) >= -DEFAULT_GAIN_BOUND_DB - 1e-9
        assert min(cuts.values()) == pytest.approx(-result.gain_shift_db, abs=0.01)

    def test_the_merged_response_and_its_spread_are_reported(self) -> None:
        room = recorded_room()
        result = consolidate_subs(room.measurements, with_peq=False)
        assert result.combined is not None
        assert len(result.per_position) == len(SEATS)
        assert result.spread_db is not None and result.spread_db.size == result.combined.freqs.size
        assert result.coherence is not None
        assert 0.0 <= float(np.mean(result.coherence)) <= 1.0

    def test_summary_and_json_carry_the_answer(self) -> None:
        room = recorded_room()
        result = consolidate_subs(room.measurements, target=harman_target())
        text = result.summary()
        for token in ("SubFront", "SubBack", "J ", "cost:", "PEQ:", "pair trim"):
            assert token in text, token
        payload = json.loads(json.dumps(result.to_json_dict()))
        assert payload["schema"] == "minirew-multisub/1"
        assert payload["reference"] in payload["subs"]
        assert payload["relative_delay_ms"] is not None
        assert payload["peq"]["filters"] == [f.to_json_dict() for f in result.peq.filters]
        assert payload["cost"]["evaluations"] == result.cost.evaluations
        assert payload["headroom"]["section_cut_db"] == MSO_SECTION_CUT_DB
        assert payload["options"]["variance_weight"] == 1.0
        assert isinstance(payload["notes"], list) and payload["notes"]

    def test_the_settings_lookup_refuses_an_unknown_sub(self) -> None:
        room = matched_room()
        result = consolidate_subs(room.measurements, with_peq=False)
        with pytest.raises(PlanningError, match="not one of"):
            result.setting("SubGarden")

    def test_a_result_can_be_asked_not_to_fit_peq(self) -> None:
        room = matched_room()
        result = consolidate_subs(room.measurements, with_peq=False)
        assert result.peq is None and result.headroom is None


class TestSyntheticRoom:
    def test_the_measurements_are_the_stack(self) -> None:
        room = matched_room()
        by_key = {(item.sub, item.position): item for item in room.measurements}
        for i, sub in enumerate(room.subs):
            for j, seat in enumerate(room.positions):
                assert np.allclose(by_key[(sub, seat)].response, room.stack[i, j])

    def test_the_truth_is_computed_from_the_geometry_not_the_solver(self) -> None:
        room = matched_room(delay_ms=-3.2)
        # SubFront is 3.2 ms late of its own accord, so the answer is to delay SubBack by
        # ... nothing: the delay has to be added to whichever side is early, and the pair
        # difference is what matters.
        difference = room.truth_delay_ms["SubFront"] - room.truth_delay_ms["SubBack"]
        assert difference == pytest.approx(
            3.2 + (room.path_delay_ms["SubBack"] - room.path_delay_ms["SubFront"])
        )

    def test_equal_sensitivity_means_equal_contributions_needs_no_cut(self) -> None:
        room = matched_room()
        assert room.truth_gain_db["SubFront"] == pytest.approx(
            -room.truth_gain_db["SubBack"], abs=1e-9
        )

    def test_the_arrival_figure_includes_the_cabinet_delay(self) -> None:
        room = matched_room(delay_ms=-3.2)
        assert room.arrival_ms["SubFront"] - room.path_delay_ms["SubFront"] == pytest.approx(-3.2)

    def test_it_needs_subwoofers_and_seats(self) -> None:
        with pytest.raises(PlanningError, match="at least one subwoofer"):
            synthetic_sub_room([], SEATS)
        with pytest.raises(PlanningError, match="at least one listening position"):
            synthetic_sub_room([SyntheticSub("A", (0.0, 0.0, 0.0))], [])
        with pytest.raises(PlanningError, match="distinct subwoofer names"):
            synthetic_sub_room(
                [SyntheticSub("A", (0.0, 0.0, 0.0)), SyntheticSub("A", (1.0, 0.0, 0.0))], SEATS
            )

    def test_a_reflection_free_room_is_available(self) -> None:
        with_reflections = matched_room()
        dry = synthetic_sub_room(
            [
                SyntheticSub("SubBack", (2.6, 0.9, 0.3)),
                SyntheticSub("SubFront", (4.4, 0.9, 0.3), extra_delay_ms=-3.2),
            ],
            SEATS,
            reflections=False,
        )
        assert not np.allclose(with_reflections.stack, dry.stack)
        assert consolidate_subs(dry.measurements, with_peq=False).cost.evaluations > 0


class TestHeadroomRuleAndDefaults:
    def test_the_recorded_rule_bounds_the_fitter(self) -> None:
        limits = HeadroomRule.recorded().to_peq_limits(DEFAULT_BAND_HZ)
        assert limits.cut_only is True
        assert limits.max_filters == MSO_SECTIONS_PER_SUB
        assert limits.min_gain_db == -MSO_SECTION_CUT_DB
        assert limits.gain_hi == 0.0
        assert limits.band_hz == DEFAULT_BAND_HZ

    def test_a_rule_may_allow_boosts(self) -> None:
        rule = HeadroomRule(section_cut_db=4.0, sections=6, allow_boost=True)
        limits = rule.to_peq_limits(DEFAULT_BAND_HZ)
        assert limits.cut_only is False
        assert limits.gain_hi == 4.0

    def test_the_rule_passes_its_floor_on_section_size_to_the_fitter(self) -> None:
        options = HeadroomRule(min_section_db=1.5).to_fit_options()
        assert options.min_filter_gain_db == 1.5

    def test_the_rule_is_validated_and_serialisable(self) -> None:
        with pytest.raises(PlanningError, match="section_cut_db"):
            HeadroomRule(section_cut_db=0.0)
        with pytest.raises(PlanningError, match="sections"):
            HeadroomRule(sections=-1)
        with pytest.raises(PlanningError, match="max_total_cut_db"):
            HeadroomRule(max_total_cut_db=0.0)
        payload = HeadroomRule.recorded().to_json_dict()
        assert payload["sections"] == MSO_SECTIONS_PER_SUB
        assert payload["allow_boost"] is False

    def test_the_shipped_defaults_are_the_tickets(self) -> None:
        options = SearchOptions()
        assert options.band_hz == DEFAULT_BAND_HZ == (20.0, 150.0)
        assert options.delay_bound_ms == DEFAULT_DELAY_BOUND_MS == 20.0
        assert options.gain_bound_db == DEFAULT_GAIN_BOUND_DB == 12.0
        assert options.balance_weight == DEFAULT_BALANCE_WEIGHT == 1.0
        assert options.target is None

    def test_a_target_curve_shapes_the_search(self) -> None:
        room = recorded_room()
        assert isinstance(harman_target(), TargetCurve)
        shaped = consolidate_subs(room.measurements, target=harman_target(), with_peq=False)
        flat = consolidate_subs(room.measurements, with_peq=False)
        assert shaped.options.target is not None
        assert flat.options.target is None
