"""Closed-loop verification, piece by piece (``mini-lu3.8``).

The loop itself is exercised end to end in
[`tests/validation/test_closed_loop.py`](validation/test_closed_loop.py), on rooms that look
like rooms.  What this module pins is the machinery it is made of, where a wrong number is
easy to state exactly:

* **the score** (§2) - the 1/6-octave in-band RMS, the worst deviation per octave band, and
  the split between what PEQ can fix (shape) and what only a trim can fix (level);
* **the null audit** (§3) - which dips a legal filter set could fill and which it cannot,
  and the difference between "a null" (no filter works) and "the policy forbids boost";
* **the decision** (§7) - accept / refine / the five stops, each on its own trigger;
* **the composition** - a refinement appends filters and moves the trim inside the slots and
  the gain window the device has;
* **the artefacts** - ``verification.json``/``.md``, their content, and ``report --check``
  agreeing that a directory with a verification in it still hangs together.

Nothing here measures a room, so the whole file runs in a second or two on a bare checkout.
"""

from __future__ import annotations

import json
import math
from itertools import pairwise

import numpy as np
import pytest

from minirew.config import AppConfig
from minirew.errors import PlanningError
from minirew.fake import rooms_for
from minirew.minidsp.biquads import peaking
from minirew.optimizer import PeqFilter
from minirew.report import ARTIFACT_NAMES, OptimizerPlan, PlanChannel, validate_artifacts
from minirew.rig import reference_rig
from minirew.verify import (
    DECISION_ACCEPT,
    DECISION_REFINE,
    DECISION_STOP_BUDGET,
    DECISION_STOP_NO_SLOTS,
    DECISION_STOP_NOT_MEASURED,
    DECISION_STOP_NULLS,
    DECISION_STOP_PASS_LIMIT,
    DECISION_STOP_PLATEAU,
    DECISION_STOP_ROLLED_BACK,
    VERDICT_IN_TOLERANCE,
    VERDICT_NOT_MEASURED,
    VERDICT_NULLS,
    VERDICT_RESIDUAL,
    NullDip,
    PlanUnit,
    ResidualError,
    VerifyOptions,
    apply_plan_to_rooms,
    audit_nulls,
    decide,
    eq_impulse,
    octave_bands,
    pass_key,
    read_verification,
    render_verification_markdown,
    residual_error,
    slots_left,
    units_of,
    verify_once,
    write_verification,
)

#: A grid wide enough for octave bands to mean something, coarse enough to read.
GRID = np.geomspace(20.0, 8_000.0, 600)
BAND = (20.0, 8_000.0)
ZERO = np.zeros(GRID.size)


def scored(residual: np.ndarray, *, band: tuple[float, float] = BAND) -> ResidualError:
    """A :class:`ResidualError` for an exact residual (no smoothing: what you write is scored)."""
    return residual_error(
        GRID, np.asarray(residual, dtype=float), ZERO, band_hz=band, smoothing=None
    )


def zigzag(db: float) -> np.ndarray:
    """A zero-mean residual with RMS and peak both ``db`` (alternating +/-)."""
    assert GRID.size % 2 == 0, "an even grid keeps the zigzag's mean exactly zero"
    return np.tile([db, -db], GRID.size // 2)


# ---------------------------------------------------------------------------------
# the score
# ---------------------------------------------------------------------------------


class TestTheScore:
    def test_a_flat_curve_against_target_scores_zero(self) -> None:
        error = scored(ZERO)
        assert error.rms_db == pytest.approx(0.0)
        assert error.shape_rms_db == pytest.approx(0.0)
        assert error.worst_band_max_db == pytest.approx(0.0)
        assert error.n_points == GRID.size

    def test_a_level_offset_is_shape_error_of_zero(self) -> None:
        """A channel that is flat and 6 dB quiet is a trim problem, not a PEQ problem."""
        error = scored(np.full(GRID.size, 6.0))
        assert error.rms_db == pytest.approx(6.0)
        assert error.level_db == pytest.approx(6.0)
        assert error.shape_rms_db == pytest.approx(0.0, abs=1e-9)
        assert error.worst_shape_band_max_db == pytest.approx(0.0, abs=1e-9)

    def test_the_rms_and_peak_are_the_residual_it_was_given(self) -> None:
        error = scored(zigzag(3.0))
        assert error.rms_db == pytest.approx(3.0, abs=1e-9)
        assert error.peak_db == pytest.approx(3.0, abs=1e-9)
        assert error.level_db == pytest.approx(0.0, abs=1e-9)

    def test_max_deviation_is_reported_per_octave_band_and_only_once(self) -> None:
        """The per-band table covers the scored band once, seams excepted."""
        residual = zigzag(2.0)
        error = scored(residual)
        assert error.bands, "no octave bands were scored"
        # The octave bands tile, so the table covers the curve about once: a grid point on a
        # shared edge can land in both bands, and the few points below the first band's lower
        # edge (20-22.3 Hz) belong to no full octave band at all.
        total = sum(band.n_points for band in error.bands)
        low_edge = error.bands[0].low_hz
        sliver = int(np.count_nonzero(GRID[low_edge > GRID]))
        assert total <= error.n_points + len(error.bands)
        assert total >= error.n_points - sliver
        centres = [band.centre_hz for band in error.bands]
        assert 1000.0 in centres and 125.0 in centres
        for band in error.bands:
            assert band.high_hz / band.centre_hz == pytest.approx(
                math.sqrt(2.0), rel=1e-6
            ) or band.high_hz == pytest.approx(BAND[1]), "only the top band is clipped"

    def test_a_single_band_bump_is_found_in_the_band_it_sits_in(self) -> None:
        bump = np.zeros(GRID.size)
        bump[(GRID >= 900.0) & (GRID <= 1100.0)] = 9.0
        error = scored(bump)
        assert error.peak_db == pytest.approx(9.0)
        assert error.peak_hz == pytest.approx(1_000.0, rel=0.12)
        row = next(band for band in error.bands if band.centre_hz == 1_000.0)
        assert row.max_db == pytest.approx(9.0)
        assert max(band.max_db for band in error.bands) == pytest.approx(9.0)
        assert error.worst_band is not None and error.worst_band.centre_hz == 1_000.0

    def test_the_ripple_a_one_sixth_octave_read_averages_away_is_not_counted(self) -> None:
        """Scoring is done at the resolution a correction is judged at, not at the FFT's."""
        ripple = zigzag(3.0)
        raw = residual_error(GRID, ripple, ZERO, band_hz=BAND, smoothing=None)
        smoothed = residual_error(GRID, ripple, ZERO, band_hz=BAND, smoothing="1/6")
        assert raw.rms_db == pytest.approx(3.0)
        assert smoothed.rms_db < raw.rms_db / 2.0, "1/6 octave should average the wiggle out"
        assert smoothed.smoothing == "6", "the score says what it was read at"
        # Energy averaging is not an arithmetic mean, so a symmetric ripple reads a shade
        # high on level; the acceptance rule is a bound, not an exact zero.
        assert abs(smoothed.level_db) < 0.75

    def test_the_band_narrows_what_is_scored(self) -> None:
        low_only = np.where(GRID < 200.0, 8.0, 0.0)
        error = scored(low_only, band=(20.0, 200.0))
        assert error.band_hz == (20.0, 200.0)
        assert error.rms_db == pytest.approx(8.0)
        assert all(band.high_hz <= 200.0 + 1e-9 for band in error.bands)

    def test_it_refuses_curves_that_do_not_line_up(self) -> None:
        with pytest.raises(PlanningError):
            residual_error(GRID, ZERO[:10], ZERO, band_hz=BAND)
        with pytest.raises(PlanningError):
            residual_error([], [], [], band_hz=BAND)
        with pytest.raises(PlanningError):
            residual_error(GRID, ZERO, ZERO, band_hz=(9_000.0, 9_500.0))

    def test_octave_bands_only_cover_the_band_asked_for(self) -> None:
        bands = octave_bands((20.0, 200.0))
        # 1/1-octave centres inside the scored band - 31.5, 63, 125 - which is what a sub's
        # 20-150 Hz band wants too: nothing above its own passband, nothing below 20 Hz.
        assert [centre for centre, _, _ in bands] == [31.5, 63.0, 125.0]
        assert all(high <= 200.0 + 1e-9 and low >= 20.0 - 1e-9 for _, low, high in bands)
        for centre, low, high in bands:
            assert high / centre == pytest.approx(math.sqrt(2.0), rel=1e-9)
            assert low / centre == pytest.approx(1 / math.sqrt(2.0), rel=1e-9)
        # They tile to within the preferred numbers' own rounding (63 x sqrt2 vs 125 / sqrt2).
        for (_, _, high), (_, low, _) in pairwise(bands):
            assert low == pytest.approx(high, rel=0.01)
        assert octave_bands((1000.0, 1200.0)), "a narrower band still gets a row"
        assert octave_bands((20.0, 150.0))[-1][0] == 125.0


# ---------------------------------------------------------------------------------
# the options
# ---------------------------------------------------------------------------------


class TestOptions:
    def test_the_tolerance_and_the_null_rule_come_from_the_config(self) -> None:
        config = AppConfig()
        options = VerifyOptions.from_config(config)
        assert options.tolerance_db == pytest.approx(config.optimizer.target_tolerance_db)
        assert options.null_max_hz == pytest.approx(config.optimizer.null_max_hz)
        assert options.null_max_depth_db == pytest.approx(config.optimizer.null_max_depth_db)
        assert options.cut_only is config.optimizer.cut_only

    def test_the_band_bound_defaults_to_four_times_the_rms_tolerance(self) -> None:
        assert VerifyOptions(tolerance_db=1.5).accept_band_max_db == pytest.approx(6.0)
        assert VerifyOptions(tolerance_db=2.0, band_max_db=3.0).accept_band_max_db == pytest.approx(
            3.0
        )

    def test_an_unknown_option_is_a_refusal_not_a_typo_it_accepts(self) -> None:
        with pytest.raises(PlanningError, match="unknown verify options"):
            VerifyOptions.from_config(None, max_passs=4)

    def test_within_checks_all_three_bounds(self) -> None:
        options = VerifyOptions(tolerance_db=2.0, band_max_db=4.0, level_tolerance_db=1.0)
        assert options.within(scored(zigzag(1.5)), level_db=0.5)
        assert not options.within(scored(zigzag(2.5)), level_db=0.0)  # rms over
        assert not options.within(scored(zigzag(3.5)), level_db=0.0)  # band over
        assert not options.within(scored(zigzag(1.0)), level_db=4.0)  # level over

    def test_it_publishes_both_the_requested_and_the_resolved_numbers(self) -> None:
        payload = VerifyOptions(tolerance_db=1.75).to_json_dict()
        assert payload["tolerance_db"] == pytest.approx(1.75)
        assert payload["accept_band_max_db"] == pytest.approx(7.0)


# ---------------------------------------------------------------------------------
# the null audit
# ---------------------------------------------------------------------------------


def notch(freq_hz: float, depth_db: float, *, width_oct: float) -> np.ndarray:
    """A residual with one Gaussian-ish dip of the requested width (in dB below the target)."""
    centre = math.log(freq_hz)
    sigma = width_oct / 2.355  # ~6 dB down at one sigma: close enough to set the half width
    return -depth_db * np.exp(-0.5 * ((np.log(GRID) - centre) / sigma) ** 2)


class TestTheNullAudit:
    def test_a_narrow_dip_high_in_the_band_is_a_null_and_says_why(self) -> None:
        audit = audit_nulls(GRID, notch(1_500.0, 12.0, width_oct=0.1), band_hz=BAND)
        assert audit.dips, "the notch was not found at all"
        assert not [dip for dip in audit.dips if dip.fillable]
        assert audit.non_minimum_phase and audit.dominant
        assert "octave wide" in audit.unfillable[0].why or "null line" in audit.unfillable[0].why
        assert audit.share == pytest.approx(1.0)

    def test_a_broad_low_dip_is_a_mode_and_eq_can_reach_it_when_boost_is_allowed(self) -> None:
        audit = audit_nulls(
            GRID,
            notch(60.0, 8.0, width_oct=1.0),
            band_hz=BAND,
            boost_available_db=12.0,
            cut_only=False,
        )
        assert audit.dips and all(dip.fillable for dip in audit.dips)
        assert audit.unfillable_db == pytest.approx(0.0)
        assert not audit.dominant and not audit.non_minimum_phase

    def test_cut_only_makes_a_fillable_dip_unequalisable_without_calling_it_a_null(self) -> None:
        audit = audit_nulls(GRID, notch(60.0, 8.0, width_oct=1.0), band_hz=BAND, cut_only=True)
        assert audit.dips and not [dip for dip in audit.dips if dip.fillable]
        assert "cut-only" in audit.unfillable[0].why
        assert not audit.non_minimum_phase, "a policy limit is not a non-minimum-phase dip"

    def test_a_dip_deeper_than_the_headroom_left_names_both_numbers(self) -> None:
        audit = audit_nulls(
            GRID,
            notch(60.0, 8.0, width_oct=1.0),
            band_hz=BAND,
            boost_available_db=3.0,
            cut_only=False,
        )
        why = audit.unfillable[0].why
        assert "+8.0 dB" in why and "3.0 dB" in why

    def test_a_shallow_dip_is_error_not_a_null(self) -> None:
        audit = audit_nulls(GRID, notch(1_500.0, 2.0, width_oct=0.5), band_hz=BAND)
        assert audit.dips == ()
        assert audit.rms_db > 0.0 and audit.share == pytest.approx(0.0)

    def test_it_explains_itself_in_one_line_per_unfillable_dip(self) -> None:
        residual = notch(1_500.0, 12.0, width_oct=0.1) + notch(3_000.0, 9.0, width_oct=0.2)
        audit = audit_nulls(GRID, residual, band_hz=BAND)
        assert len(audit.explanation) == len(audit.unfillable) + 1
        assert "non-minimum-phase" in audit.explanation[-1]

    def test_too_little_signal_is_not_an_audit(self) -> None:
        assert audit_nulls(GRID[:3], np.zeros(3), band_hz=BAND).dips == ()


# ---------------------------------------------------------------------------------
# the decision
# ---------------------------------------------------------------------------------


def make_row(
    name: str,
    score_db: float,
    verdict: str = VERDICT_RESIDUAL,
    *,
    n_filters: int = 1,
    level_db: float = 0.0,
    measured: bool = True,
) -> object:
    from minirew.verify import ChannelVerification, NullAudit

    error = scored(zigzag(score_db))
    return ChannelVerification(
        name=name,
        channels=(name,),
        output=1,
        channel_class="satellite",
        n_filters=n_filters,
        before=scored(zigzag(score_db + 4.0)),
        predicted=error,
        after=error if measured else None,
        nulls=NullAudit(
            rms_db=score_db,
            dips=(
                (NullDip(name, score_db, 0.1, 20.0, True, False, "above the null line", True),)
                if verdict == VERDICT_NULLS
                else ()
            ),
            unfillable_db=score_db if verdict == VERDICT_NULLS else 0.0,
        ),
        verdict=verdict if measured else VERDICT_NOT_MEASURED,
        level_error_db=level_db,
    )


class TestTheDecision:
    def options(self) -> VerifyOptions:
        return VerifyOptions(tolerance_db=2.0, band_max_db=6.0, max_passes=3, budget_s=60.0)

    def test_nothing_measured_is_not_verified_rather_than_verified(self) -> None:
        decision, reasons = decide(
            [make_row("L", 1.0, measured=False)], options=self.options(), index=1, elapsed_s=1.0
        )
        assert decision == DECISION_STOP_NOT_MEASURED
        assert reasons and "nothing re-measured" in reasons[0]

    def test_every_channel_inside_every_bound_is_accepted(self) -> None:
        decision, reasons = decide(
            [make_row("L", 1.2, VERDICT_IN_TOLERANCE)],
            options=self.options(),
            index=1,
            elapsed_s=1.0,
        )
        assert decision == DECISION_ACCEPT
        assert any("tolerance" in text for text in reasons)

    def test_a_pass_worse_than_the_best_is_rolled_back(self) -> None:
        decision, reasons = decide(
            [make_row("L", 5.0)],
            options=self.options(),
            index=2,
            elapsed_s=2.0,
            best=(3.0, 3.0),
        )
        assert decision == DECISION_STOP_ROLLED_BACK
        assert "5.00 dB now against 3.00 dB" in reasons[-1]

    def test_a_residual_made_only_of_nulls_stops_and_says_non_minimum_phase(self) -> None:
        decision, reasons = decide(
            [make_row("L", 6.0, VERDICT_NULLS)], options=self.options(), index=1, elapsed_s=1.0
        )
        assert decision == DECISION_STOP_NULLS
        assert any("non-minimum-phase" in text for text in reasons)

    def test_a_plateau_is_measured_on_the_channels_that_can_still_move(self) -> None:
        """A null-limited worst channel must not be the reason the loop says "plateau"."""
        decision, _ = decide(
            [make_row("C", 7.0, VERDICT_NULLS), make_row("L", 4.0)],
            options=self.options(),
            index=2,
            elapsed_s=2.0,
            previous={"L": 3.9, "C": 7.0},
        )
        assert decision == DECISION_STOP_PLATEAU

    def test_progress_keeps_the_loop_going(self) -> None:
        decision, _ = decide(
            [make_row("C", 7.0, VERDICT_NULLS), make_row("L", 3.0)],
            options=self.options(),
            index=2,
            elapsed_s=2.0,
            previous={"L": 4.0, "C": 7.0},
        )
        assert decision == DECISION_REFINE

    def test_the_pass_limit_stops_it_when_there_is_still_work(self) -> None:
        decision, reasons = decide(
            [make_row("L", 4.0)],
            options=self.options(),
            index=3,
            elapsed_s=2.0,
            previous={"L": 5.0},
        )
        assert decision == DECISION_STOP_PASS_LIMIT
        assert "3 of 3" in reasons[-1]

    def test_the_wall_clock_budget_stops_it_too(self) -> None:
        decision, reasons = decide(
            [make_row("L", 4.0)],
            options=self.options(),
            index=2,
            elapsed_s=61.0,
            previous={"L": 5.0},
        )
        assert decision == DECISION_STOP_BUDGET
        assert "61.0 s of 60" in reasons[-1]

    def test_no_slots_left_is_its_own_reason(self) -> None:
        decision, _ = decide(
            [make_row("L", 4.0, n_filters=10)],
            options=self.options(),
            index=2,
            elapsed_s=2.0,
            previous={"L": 5.0},
            slots_left=False,
        )
        assert decision == DECISION_STOP_NO_SLOTS

    def test_slots_left_follows_the_device_limit(self) -> None:
        config = AppConfig()
        rows = [make_row("L", 4.0, n_filters=int(config.optimizer.max_filters_per_output))]
        assert not slots_left(OptimizerPlan(), rows, config)
        assert slots_left(OptimizerPlan(), [make_row("L", 4.0, n_filters=1)], config)


# ---------------------------------------------------------------------------------
# putting the plan in the path
# ---------------------------------------------------------------------------------


def tiny_plan(**changes: object) -> OptimizerPlan:
    fields: dict[str, object] = {
        "channels": (
            PlanChannel(
                channel="L",
                output=1,
                channel_class="satellite",
                filters=(PeqFilter(200.0, 2.0, -6.0),),
                gain_db=-3.0,
                delay_samples=48,
            ),
        )
    }
    fields.update(changes)
    return OptimizerPlan(**fields)  # type: ignore[arg-type]


class TestPuttingThePlanInThePath:
    def test_the_simulated_peq_is_the_devices_own_biquad(self) -> None:
        """``eq_impulse`` must be the same filter ``minidsp.biquads.peaking`` writes."""
        filters = (PeqFilter(120.0, 4.0, -6.0), PeqFilter(1_500.0, 2.0, -3.0))
        taps = eq_impulse(filters, samplerate=48_000, taps=4096)
        assert taps is not None
        measured = 20.0 * np.log10(
            np.maximum(np.abs(np.fft.rfft(taps)), 1e-30)
        )  # dB, up to the array's own scaling
        grid = np.fft.rfftfreq(4096, d=1.0 / 48_000)
        keep = (grid > 30.0) & (grid < 6_000.0)
        expected = np.zeros(keep.sum())
        for item in filters:
            section = peaking(item.freq_hz, item.q, item.gain_db, sample_rate_hz=48_000)
            z = np.exp(-2j * np.pi * grid[keep] / 48_000)
            expected += 20.0 * np.log10(
                np.abs(
                    (section.numerator[0] + section.numerator[1] * z + section.numerator[2] * z * z)
                    / (
                        section.denominator[0]
                        + section.denominator[1] * z
                        + section.denominator[2] * z * z
                    )
                )
            )
        assert np.max(np.abs(measured[keep] - expected)) < 0.02

    def test_no_filters_means_no_impulse(self) -> None:
        assert eq_impulse([], samplerate=48_000) is None

    def test_applying_a_plan_moves_the_rooms_energy_and_shape(self) -> None:
        rig = reference_rig()
        rooms = rooms_for(rig)
        applied = apply_plan_to_rooms(rooms, tiny_plan(), samplerate=rig.samplerate)
        for name, room in applied.items():
            before = rooms[name].paths[(0, 0)].impulse(rig.samplerate)
            after = room.paths[(0, 0)].impulse(rig.samplerate)
            assert after.size >= before.size, "the delay should add samples"
            ratio = float(np.sqrt(np.mean(after**2)) / np.sqrt(np.mean(before**2)))
            assert ratio < 1.0, "a -3 dB trim with a -6 dB band must reduce the level"

    def test_a_channel_the_plan_does_not_name_is_left_alone(self) -> None:
        rig = reference_rig()
        rooms = rooms_for(rig)
        applied = apply_plan_to_rooms(rooms, tiny_plan(), samplerate=rig.samplerate)
        untouched = applied["mlp"].paths[(1, 0)].impulse(rig.samplerate)
        original = rooms["mlp"].paths[(1, 0)].impulse(rig.samplerate)
        assert np.allclose(untouched, original[: untouched.size])


# ---------------------------------------------------------------------------------
# units, one pass, the report
# ---------------------------------------------------------------------------------


class TestUnitsAndOnePass:
    def test_a_consolidated_sub_pair_is_one_unit(self) -> None:
        config = AppConfig()
        plan = OptimizerPlan(
            multisub={"subs": ["SubFront", "SubBack"]},
            channels=(
                PlanChannel(channel="L", output=1, channel_class="satellite"),
                PlanChannel(channel="SubFront", output=6, channel_class="subwoofer"),
                PlanChannel(channel="SubBack", output=7, channel_class="subwoofer"),
            ),
        )
        units = units_of(plan, config=config, rig=reference_rig())
        assert [unit.name for unit in units] == ["L", "SubFront+SubBack"]
        pair = units[-1]
        assert pair.is_pair and pair.shape_only
        # the pair's gain is the mean of the legs, its filters the shared joint list
        pair_plan = OptimizerPlan(
            multisub=plan.multisub,
            channels=(
                PlanChannel(
                    channel="SubFront",
                    output=6,
                    channel_class="subwoofer",
                    gain_db=-4.0,
                    filters=(PeqFilter(50.0, 4.0, -3.0),),
                ),
                PlanChannel(
                    channel="SubBack",
                    output=7,
                    channel_class="subwoofer",
                    gain_db=-8.0,
                    filters=(PeqFilter(50.0, 4.0, -3.0),),
                ),
            ),
        )
        units = units_of(pair_plan, config=config, rig=reference_rig())
        assert units[-1].gain_db(pair_plan) == pytest.approx(-6.0)
        assert len(units[-1].filters(pair_plan)) == 1

    def test_a_simulated_world_agrees_with_the_plan_exactly(self) -> None:
        """Feed ``verify_once`` an after-curve that is the plan applied: delta must be nil."""
        unit = PlanUnit(
            name="L",
            channels=("L",),
            output=1,
            channel_class="satellite",
            band_hz=(20.0, 8_000.0),
        )
        plan = tiny_plan()
        before = type("Curve", (), {"freqs": GRID, "magnitude_db": np.sin(np.log(GRID)) * 2.0})()
        rows = verify_once(
            plan,
            before={"L": before},
            after=None,
            units=[unit],
            options=VerifyOptions(),
            sample_rate_hz=48_000,
        )
        assert len(rows) == 1
        predicted = rows[0].predicted
        assert predicted is not None
        # the predicted curve is the before curve plus the plan: no filters missing, none extra
        eq = np.asarray([PeqFilter(200.0, 2.0, -6.0).gain_db_at(freq) for freq in GRID])
        expected = residual_error(
            GRID, before.magnitude_db + eq - 3.0, ZERO, band_hz=BAND, smoothing=None
        )
        assert predicted.shape_rms_db == pytest.approx(expected.shape_rms_db, abs=1e-9)
        assert rows[0].verdict == VERDICT_NOT_MEASURED

    def test_pass_key_is_worst_then_mean(self) -> None:
        rows = [make_row("L", 3.0), make_row("R", 5.0)]
        assert pass_key(rows) == pytest.approx((5.0, 4.0), abs=1e-9)
        assert pass_key([])[0] != pass_key([])[0], "no rows means NaN, not zero"


# ---------------------------------------------------------------------------------
# the artefacts
# ---------------------------------------------------------------------------------


@pytest.fixture()
def report():
    from minirew.verify import ChannelVerification, VerificationPass, VerificationReport  # noqa: E501

    plan = tiny_plan()
    rows = (
        ChannelVerification(
            name="L",
            channels=("L",),
            output=1,
            channel_class="satellite",
            n_filters=1,
            before=scored(zigzag(6.0)),
            predicted=scored(zigzag(3.0)),
            after=scored(zigzag(3.2)),
            nulls=audit_nulls(GRID, notch(1_500.0, 11.0, width_oct=0.1), band_hz=BAND),
            verdict=VERDICT_RESIDUAL,
            curves={
                "freqs": list(GRID),
                "measured_db": list(scored(zigzag(3.2)).bands[0].shape_max_db * np.ones(GRID.size)),
                "corrected_db": list(ZERO),
            },
            level_error_db=-0.4,
        ),
    )
    passes = (
        VerificationPass(
            index=1, decision=DECISION_REFINE, reasons=("one reason",), rows=rows, best=True
        ),
    )
    return VerificationReport(
        plan=plan,
        passes=passes,
        decision=DECISION_STOP_PLATEAU,
        reasons=("the last pass bought nothing",),
        session="runs/fixture",
        started_at="2026-12-25T12:00:00+00:00",
    )


class TestTheArtefacts:
    def test_the_markdown_says_the_verdict_and_why_it_stopped(self, report) -> None:
        text = render_verification_markdown(report)
        assert "plateau" in text.lower()
        assert "the last pass bought nothing" in text
        assert "1/6-oct" in text
        assert "| L |" in text, "the per-channel table must have a row"

    def test_it_writes_json_markdown_html_and_a_plot_per_channel(self, report, tmp_path) -> None:
        paths = write_verification(report, tmp_path, plots=True)
        assert (tmp_path / ARTIFACT_NAMES["verification"]).is_file()
        assert (tmp_path / ARTIFACT_NAMES["verification_md"]).is_file()
        assert (tmp_path / ARTIFACT_NAMES["verification_html"]).is_file()
        assert (tmp_path / ARTIFACT_NAMES["plan"]).is_file(), "the verified plan travels too"
        assert paths["verification"].is_file()

    def test_the_json_is_the_document_the_reader_needs(self, report, tmp_path) -> None:
        write_verification(report, tmp_path, plots=False)
        document = read_verification(tmp_path)
        assert document["schema"] == "minirew-plan-verification/1"
        assert document["decision"] == DECISION_STOP_PLATEAU
        row = document["passes"][0]["rows"][0]
        assert row["before"]["shape_rms_db"] == pytest.approx(6.0)
        assert row["nulls"]["non_minimum_phase"] is True
        assert row["level_error_db"] == pytest.approx(-0.4)

    def test_report_check_accepts_a_directory_with_a_verification_in_it(
        self, report, tmp_path
    ) -> None:
        write_verification(report, tmp_path, plots=True)
        checked = validate_artifacts(tmp_path)
        assert checked.ok, checked.text()
        names = {check.name for check in checked.checks}
        assert "verification" in names

    def test_a_broken_verification_fails_the_check(self, report, tmp_path) -> None:
        write_verification(report, tmp_path, plots=False)
        path = tmp_path / ARTIFACT_NAMES["verification"]
        broken = json.loads(path.read_text(encoding="utf-8"))
        broken["schema"] = "minirew-plan-verification/0"
        broken["passes"] = []
        path.write_text(json.dumps(broken), encoding="utf-8")
        checked = validate_artifacts(tmp_path)
        assert not checked.ok
        assert any(check.name == "verification" and not check.ok for check in checked.checks)

    def test_reading_a_foreign_schema_is_a_refusal(self, report, tmp_path) -> None:
        write_verification(report, tmp_path, plots=False)
        path = tmp_path / ARTIFACT_NAMES["verification"]
        path.write_text(json.dumps({"schema": "other/2", "passes": []}), encoding="utf-8")
        with pytest.raises(PlanningError, match="is not"):
            read_verification(path)
        with pytest.raises(PlanningError, match="no verification document"):
            read_verification(tmp_path / "nowhere.json")
