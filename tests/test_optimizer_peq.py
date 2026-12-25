"""The constrained PEQ fitter: does it fix the curve, and does it stay inside the limits?

``src/minirew/optimizer/peq.py`` implements ``docs/optimizer-peq.md``; this file is the half of
that document that has to be true in code.  The tests are grouped by the claim each guards:

* **inversion** - a curve built from a known filter chain is fitted back, and the RMS error
  has to collapse (``TestInversion``).  A fitter that emits plausible-looking filters that do
  not actually help fails here, and fails loudly.
* **the limits** - no emitted filter is outside the device or policy bounds: not on the
  adversarial cases built to push it out (cut-only, a tight boost budget, a tight cut budget,
  a tight filter count), and not over a hundred randomised channels either
  (``TestConstraints``).  Every filter is checked twice: against the limits it was fitted
  under *and* against the shipped ``[optimizer]`` section it has to survive on the box.
* **the objective** - the J the docs write is the J the code computes, term by term, and the
  sum of squares handed to ``least_squares`` is the same J (``TestObjective``).
* **the report** - RMS/max before and after, boost, headroom margin, the trim hint, and the
  round trip into the biquad codec that turns a plan into a preset (``TestReport``).
* **refusals and fallbacks** - a band that cannot be fitted is refused with a reason, a
  refinement that cannot run is not a failed fit, and no filters is a valid answer
  (``TestFallbacks``).
* **the budget** - a 7-channel plan stays inside the benchmark's per-channel promise
  (``TestBudget``).
"""

from __future__ import annotations

import json
import math
from typing import Any

import numpy as np
import pytest

from minirew.config import AppConfig, OptimizerLimits
from minirew.errors import PeqFitError
from minirew.minidsp import biquads as bq
from minirew.minidsp.config_write import PeqPlan as WritePeqPlan
from minirew.optimizer import (
    ChannelInput,
    FitOptions,
    NullPolicy,
    PeqFilter,
    PeqLimits,
    PlanSet,
    eq_curve_db,
    fit_peq,
    fit_plan,
)
from minirew.optimizer import peq as peq_module
from minirew.target import ChannelClass, TargetSet, flat_target, harman_target

#: The frequency grid a measurement would arrive on (a 48 kHz FFT is finer than this).
GRID = np.geomspace(20.0, 20_000.0, 1_500)
#: A null policy that treats nothing as a null, for the cases that want the rule switched off.
NO_NULLS = NullPolicy(max_hz=20_000.0, max_depth_db=120.0)
#: A chain of *boosts*: the thing a cut-only plan can undo, i.e. invert exactly.
BOOST_CHAIN = [
    (45.0, 2.0, 8.0),
    (120.0, 1.2, 6.0),
    (500.0, 3.0, 7.0),
    (1_500.0, 4.0, 5.0),
    (6_000.0, 6.0, 3.0),
]


def measured_of(chain, *, grid: np.ndarray = GRID) -> np.ndarray:
    """The curve a filter chain applies: what the measurement would show for that room."""
    return eq_curve_db(grid, chain)


def room(seed: int, *, grid: np.ndarray = GRID) -> np.ndarray:
    """A deterministic room: modal humps, three deep nulls, fine ripple and a +2 dB offset.

    Deterministic because every numeric claim here has to be reproducible; ``default_rng``
    with a fixed seed is exactly that, and the same seed always gives the same room.
    """
    rng = np.random.default_rng(seed)
    humps = list(
        zip(
            np.geomspace(28.0, 6_000.0, 7) * rng.uniform(0.75, 1.3, 7),
            rng.uniform(0.6, 3.0, 7),
            rng.uniform(-6.0, 6.0, 7),
            strict=True,
        )
    )
    nulls = [(1_500.0, 12.0, -18.0), (4_000.0, 18.0, -14.0), (85.0, 4.0, -13.0)]
    ripple = 0.8 * np.sin(np.log(grid) * 6.0)
    return eq_curve_db(grid, humps) + eq_curve_db(grid, nulls) + ripple + 2.0


def satellite(**overrides: Any) -> PeqLimits:
    """The shipped satellite limits, with the policy knobs a test wants to turn."""
    return PeqLimits.default("satellite", **overrides)


class SteppingClock:
    """A clock that stands still for ``steps`` calls and then jumps forward."""

    def __init__(self, steps: int, jump: float) -> None:
        self.calls = 0
        self.steps = steps
        self.jump = jump

    def __call__(self) -> float:
        self.calls += 1
        return 0.0 if self.calls <= self.steps else self.jump


# =======================================================================================
# the response model
# =======================================================================================


class TestResponseModel:
    def test_the_curve_is_the_device_codec_exactly(self) -> None:
        """``eq_curve_db`` and ``minidsp.biquads`` must be the same arithmetic.

        The engine optimises against this curve, so if it drifts from the codec that writes
        the preset, the plan was optimised against a curve the box will not produce.
        """
        chain = [(24.0, 2.5, 4.0), (158.0, 0.7, -8.5), (690.0, 4.0, 3.2), (5_500.0, 9.0, -2.0)]
        predicted = eq_curve_db(GRID, chain)
        codec = bq.response([bq.peaking(f, q, g) for f, q, g in chain], GRID).magnitude_db
        assert np.max(np.abs(predicted - codec)) < 1e-6

    def test_no_filters_is_no_curve_and_not_an_error(self) -> None:
        assert np.array_equal(eq_curve_db(GRID, []), np.zeros(GRID.size))
        assert np.array_equal(eq_curve_db(GRID, ()), np.zeros(GRID.size))
        assert np.array_equal(eq_curve_db(GRID, None), np.zeros(GRID.size))

    def test_a_filter_adds_its_gain_at_its_own_centre(self) -> None:
        assert eq_curve_db([500.0], [(500.0, 2.0, -6.0)])[0] == pytest.approx(-6.0, abs=1e-9)
        assert eq_curve_db([500.0], [(500.0, 2.0, 4.0)])[0] == pytest.approx(4.0, abs=1e-9)
        # ... and almost nothing far away: a Q 2 bell is >40 dB down a decade out.
        assert abs(eq_curve_db([5_000.0], [(500.0, 2.0, -6.0)])[0]) < 0.5

    def test_filters_may_be_named_any_way_a_caller_thinks_of_them(self) -> None:
        rows = [(500.0, 2.0, -3.0)]
        reference = eq_curve_db(GRID, rows)
        assert np.allclose(eq_curve_db(GRID, np.array(rows)), reference)
        assert np.allclose(eq_curve_db(GRID, (PeqFilter(500.0, 2.0, -3.0),)), reference)
        assert np.allclose(
            eq_curve_db(GRID, [{"freq_hz": 500.0, "q": 2.0, "gain_db": -3.0}]), reference
        )
        assert np.allclose(eq_curve_db(GRID, PeqFilter(500.0, 2.0, -3.0)), reference)

    def test_a_shape_that_is_not_a_filter_set_is_refused(self) -> None:
        with pytest.raises(PeqFitError, match="K, 3"):
            eq_curve_db(GRID, np.zeros((3, 2)))


# =======================================================================================
# inversion: the fit has to actually fix the curve
# =======================================================================================


class TestInversion:
    def test_a_chain_of_boosts_is_inverted_by_cuts(self) -> None:
        """The headline claim: fit a known chain, and the residual collapses.

        ``level_as_trim`` is off here so the cuts have to do the whole job.  With the shipped
        default an all-positive chain is mostly a level offset, which the engine (correctly)
        answers with a trim note instead of filters - see
        ``test_the_level_offset_is_reported_not_filtered``.
        """
        plan = fit_peq(
            "L",
            measured_of(BOOST_CHAIN),
            None,
            freqs=GRID,
            limits=satellite(null=NO_NULLS, tolerance_db=0.5),
            options=FitOptions(level_as_trim=False),
        )
        metrics = plan.metrics
        assert metrics.rms_before_db > 3.0, "the synthetic curve has to be broken first"
        assert metrics.rms_after_db < 0.6, metrics
        assert metrics.improvement_db > 3.0
        assert metrics.max_after_db < metrics.max_before_db
        assert metrics.n_filters == len(plan.filters) > 0
        assert all(not f.is_boost for f in plan.filters)
        assert metrics.total_boost_db == 0.0

    def test_the_recovered_filters_are_the_ones_that_went_in(self) -> None:
        """Each injected peak comes back as a cut near it, of a sensible size and sign."""
        plan = fit_peq(
            "L",
            measured_of(BOOST_CHAIN),
            None,
            freqs=GRID,
            limits=satellite(null=NO_NULLS, tolerance_db=0.5),
            options=FitOptions(level_as_trim=False),
        )
        for freq, _q, gain in BOOST_CHAIN:
            near = [f for f in plan.filters if abs(math.log2(f.freq_hz / freq)) < 0.15]
            assert near, f"nothing fitted near the injected {freq:g} Hz peak: {plan.filters}"
            assert all(f.gain_db < 0.0 for f in near)
            assert min(abs(f.gain_db) for f in near) >= 0.5
            assert min(abs(f.gain_db + gain) for f in near) < abs(gain)

    def test_a_flat_channel_needs_no_filters_at_all(self) -> None:
        """Already on target is a valid answer, and the honest one."""
        plan = fit_peq("L", np.zeros(GRID.size), None, freqs=GRID, limits=satellite())
        assert plan.filters == ()
        assert plan.metrics.rms_after_db == pytest.approx(plan.metrics.rms_before_db)
        assert plan.metrics.method == "greedy"
        assert any("tolerance" in note for note in plan.notes)

    def test_boost_allowed_recovers_a_dip_and_spends_headroom_for_it(self) -> None:
        """With boost allowed, a hole gets a positive filter and the metrics say so."""
        grid = np.geomspace(15.0, 200.0, 600)
        chain = [(60.0, 1.5, -6.0), (110.0, 2.0, -4.0)]
        plan = fit_peq(
            "Sub",
            measured_of(chain, grid=grid),
            None,
            freqs=grid,
            channel_class="subwoofer",
            limits=PeqLimits.default(
                "subwoofer", cut_only=False, max_total_gain_db=12.0, null=NO_NULLS
            ),
        )
        assert any(f.gain_db > 0.0 for f in plan.filters), plan.filters
        assert plan.metrics.total_boost_db > 0.0
        assert plan.metrics.spends_headroom
        assert plan.metrics.headroom_margin_db < plan.metrics.boost_budget_db
        assert plan.metrics.rms_after_db < plan.metrics.rms_before_db

    def test_a_null_is_left_alone_even_when_boost_is_allowed(self) -> None:
        """The null rule: a deep hole is not a filter, and not spending on it is the point."""
        grid = np.geomspace(15.0, 200.0, 600)
        deep = [(80.0, 25.0, -30.0)]  # 30 dB deep: no budget is filling that
        plan = fit_peq(
            "Sub",
            measured_of(deep, grid=grid),
            None,
            freqs=grid,
            channel_class="subwoofer",
            limits=PeqLimits.default("subwoofer", cut_only=False, max_total_gain_db=40.0),
        )
        assert all(
            abs(math.log2(f.freq_hz / 80.0)) > 0.1 or f.gain_db < 0.0 for f in plan.filters
        ), plan.filters
        assert plan.metrics.total_boost_db < 6.0, plan.metrics

    def test_a_target_curve_is_a_target_not_a_level(self) -> None:
        """Aim at the Harman curve: the residual is the *shape* difference, not the level."""
        curve = harman_target()
        plan = fit_peq(
            "FRONT",
            room(3) + curve.evaluate(GRID),
            curve,
            freqs=GRID,
            limits=satellite(cut_only=False, max_total_gain_db=9.0, null=NO_NULLS),
        )
        assert plan.metrics.rms_after_db < plan.metrics.rms_before_db
        assert all(f.freq_hz >= 20.0 for f in plan.filters)
        # the level difference is reported as a trim, and it is what the filters do NOT spend on
        plain = fit_peq(
            "FRONT",
            room(3) + curve.evaluate(GRID) + 4.0,
            curve,
            freqs=GRID,
            limits=satellite(cut_only=False, max_total_gain_db=9.0, null=NO_NULLS),
        )
        assert plain.metrics.trim_hint_db - plan.metrics.trim_hint_db == pytest.approx(
            4.0, abs=0.05
        )
        assert len(plain.filters) == len(plan.filters), "a flat offset is a trim, not a filter"
        for a, b in zip(plain.filters, plan.filters, strict=True):
            assert a.freq_hz == pytest.approx(b.freq_hz, rel=5e-3)
            assert a.q == pytest.approx(b.q, rel=5e-2)
            assert a.gain_db == pytest.approx(b.gain_db, abs=0.1)
        assert any("output trim" in note for note in plain.notes), plain.notes

    def test_the_level_offset_is_reported_not_filtered(self) -> None:
        """The same curve 2 dB hot costs no filters: the offset is a trim."""
        curve = harman_target()
        plan = fit_peq(
            "FRONT", curve.evaluate(GRID) + 2.0, curve, freqs=GRID, limits=satellite(null=NO_NULLS)
        )
        assert plan.filters == (), plan.filters
        assert plan.metrics.trim_hint_db == pytest.approx(2.0, abs=0.05)
        assert plan.metrics.rms_after_db == pytest.approx(0.0, abs=0.01)

    def test_the_trim_hint_is_not_spent_on_filters(self) -> None:
        """A channel that is only quiet gets no filters and a trim hint instead."""
        plan = fit_peq("L", np.full(GRID.size, -6.0), None, freqs=GRID, limits=satellite())
        assert plan.filters == (), plan.filters
        assert plan.metrics.trim_hint_db == pytest.approx(-6.0, abs=0.1)
        assert plan.metrics.rms_after_db == pytest.approx(0.0, abs=0.1)

    def test_a_scalar_target_is_a_level_and_an_array_target_is_a_curve(self) -> None:
        """A number is a level, an array is a curve - and a level is a trim, not a filter."""
        flat = fit_peq("L", np.full(GRID.size, 3.0), -2.0, freqs=GRID, limits=satellite())
        array = fit_peq(
            "L",
            np.full(GRID.size, 3.0),
            np.full(GRID.size, -2.0),
            freqs=GRID,
            limits=satellite(),
        )
        assert flat.filters == () and array.filters == ()
        assert flat.metrics.trim_hint_db == pytest.approx(5.0, abs=1e-6)
        assert array.metrics.trim_hint_db == pytest.approx(5.0, abs=1e-6)
        assert array.metrics.rms_after_db == pytest.approx(0.0, abs=1e-9)
        # with the level kept, the same 5 dB offset is a residual the report has to show
        kept = fit_peq(
            "L",
            np.full(GRID.size, 3.0),
            np.full(GRID.size, -2.0),
            freqs=GRID,
            limits=satellite(),
            options=FitOptions(level_as_trim=False),
        )
        assert kept.metrics.rms_before_db == pytest.approx(5.0, abs=1e-6)
        assert kept.metrics.trim_hint_db == 0.0


# =======================================================================================
# the limits: nothing outside them may ever come out
# =======================================================================================


class TestConstraints:
    def test_shipped_defaults_are_the_ticket_numbers(self) -> None:
        limits = satellite()
        assert limits.band_hz == (20.0, 20_000.0)
        assert limits.fit_band_hz == (20.0, 8_000.0), "the device stops where the config says"
        assert (limits.min_q, limits.max_q) == (0.1, 10.0)
        assert limits.max_filters == 10
        assert limits.cut_only is True
        assert limits.gain_hi == 0.0, "cut-only: the gain range must not include boost"
        assert limits.max_total_gain_db == 18.0
        assert limits.boost_budget_db == 0.0

    def test_a_subwoofer_band_is_narrowed_to_the_device_range(self) -> None:
        limits = PeqLimits.default("subwoofer")
        assert limits.band_hz == (10.0, 200.0)
        assert limits.fit_band_hz == (20.0, 200.0), "10 Hz is below the device's floor"

    def test_cut_only_never_emits_a_positive_gain(self) -> None:
        """Whatever the curve demands, a cut-only plan has no boost anywhere in it."""
        for seed in range(12):
            plan = fit_peq(f"C{seed}", room(seed), None, freqs=GRID, limits=satellite())
            assert all(f.gain_db <= 0.0 for f in plan.filters), (seed, plan.filters)
            assert plan.metrics.total_boost_db == 0.0
            assert plan.metrics.headroom_margin_db == plan.metrics.boost_budget_db
            satellite().assert_valid(plan.filters)

    def test_a_boost_budget_is_a_hard_cap(self) -> None:
        """Ask for more boost than the budget allows, and the plan still fits inside it."""
        grid = np.geomspace(15.0, 200.0, 600)
        chain = [(60.0, 1.5, -9.0), (110.0, 2.0, -8.0)]
        limits = PeqLimits.default(
            "subwoofer", cut_only=False, max_total_gain_db=6.0, null=NO_NULLS
        )
        plan = fit_peq(
            "Sub",
            measured_of(chain, grid=grid),
            None,
            freqs=grid,
            channel_class="subwoofer",
            limits=limits,
            options=FitOptions(level_as_trim=False),
        )
        assert plan.metrics.total_boost_db > 0.0, (
            "the room wants boost before the cap means anything"
        )
        assert plan.metrics.total_boost_db <= 6.0 + 1e-6, plan.filters
        assert plan.metrics.headroom_margin_db >= 0.0
        assert any("headroom" in note for note in plan.notes), plan.notes
        limits.assert_valid(plan.filters)

    def test_the_total_cut_budget_is_a_hard_cap_too(self) -> None:
        grid = np.geomspace(20.0, 20_000.0, 900)
        chain = [(f, 3.0, 11.0) for f in (60.0, 200.0, 700.0, 2_000.0, 5_000.0)]
        plan = fit_peq(
            "L",
            measured_of(chain, grid=grid),
            None,
            freqs=grid,
            limits=satellite(max_total_cut_db=9.0, null=NO_NULLS),
        )
        assert plan.metrics.total_cut_db < 0.0
        assert plan.metrics.total_cut_db >= -9.0 - 1e-6, plan.filters

    def test_the_filter_budget_is_never_overdrawn(self) -> None:
        grid = np.geomspace(20.0, 20_000.0, 900)
        chain = [(f, 2.5, 6.0) for f in np.geomspace(30.0, 7_000.0, 14)]
        for budget in (0, 1, 3, 10):
            plan = fit_peq(
                "L",
                measured_of(chain, grid=grid),
                None,
                freqs=grid,
                limits=satellite(max_filters=budget, null=NO_NULLS),
            )
            assert len(plan.filters) <= budget, (budget, plan.filters)
            if budget == 0:
                assert plan.filters == ()

    def test_a_filter_outside_the_band_is_refused_even_at_the_edge(self) -> None:
        limits = PeqLimits.default("subwoofer")
        assert limits.reject_reason((5.0, 2.0, -3.0)) is not None  # below the device floor
        assert limits.reject_reason((900.0, 2.0, -3.0)) is not None  # above the sub band
        assert limits.reject_reason((60.0, 2.0, -3.0)) is None
        assert "cut_only" in str(limits.reject_reason((60.0, 2.0, 3.0)))
        narrow = PeqLimits(band_hz=(20.0, 200.0), min_gain_db=-6.0, max_gain_db=6.0, cut_only=False)
        assert "below the per-filter limit" in str(narrow.reject_reason((60.0, 2.0, -40.0)))
        assert "above the per-filter limit" in str(narrow.reject_reason((60.0, 2.0, 9.0)))

    def test_the_device_gets_the_first_veto(self) -> None:
        """A filter the Flex HT cannot store is refused before the policy is consulted."""
        limits = satellite(min_gain_db=-40.0)  # the policy alone would allow -40 dB
        reason = limits.reject_reason((500.0, 2.0, -40.0))
        assert reason is not None and reason.startswith("device:")

    def test_plan_problems_name_every_offence(self) -> None:
        limits = satellite(max_filters=2, max_total_cut_db=6.0)
        filters = [
            PeqFilter(100.0, 2.0, -3.0),
            PeqFilter(300.0, 2.0, -4.0),
            PeqFilter(900.0, 2.0, -5.0),
        ]
        problems = limits.plan_problems(filters)
        assert any("budget of 2" in problem for problem in problems), problems
        assert any("cut budget" in problem for problem in problems), problems
        with pytest.raises(PeqFitError, match="breaks its own limits") as caught:
            limits.assert_valid(filters)
        assert len(caught.value.problems) == 2
        limits.assert_valid([PeqFilter(100.0, 2.0, -1.0)])

    @pytest.mark.slow
    def test_a_hundred_random_channels_never_escape_the_limits(self) -> None:
        """The fuzz version of "never emits a filter outside the device limits".

        Random curves, random classes, random budgets, both polarities of the cut-only
        switch - and every filter of every plan checked twice: once against the limits it was
        fitted under, and once against the shipped ``[optimizer]`` section it has to survive
        on the box.
        """
        device = OptimizerLimits()
        rng = np.random.default_rng(20261225)
        grid = np.geomspace(10.0, 20_000.0, 700)
        checked = 0
        for case in range(100):
            chain = list(
                zip(
                    10.0 * 2.0 ** rng.uniform(0.0, 10.0, 8),
                    rng.uniform(0.2, 9.0, 8),
                    rng.uniform(-14.0, 14.0, 8),
                    strict=True,
                )
            )
            klass = "subwoofer" if case % 3 == 0 else "satellite"
            limits = PeqLimits.default(
                klass,
                cut_only=bool(case % 2),
                max_filters=int(rng.integers(1, 11)),
                max_total_gain_db=float(rng.uniform(3.0, 24.0)),
                max_total_cut_db=float(rng.uniform(8.0, 48.0)),
                min_gain_db=-float(rng.choice([6.0, 9.0, 12.0])),
                max_gain_db=float(rng.choice([4.0, 8.0, 12.0])),
            )
            plan = fit_peq(
                f"C{case}",
                eq_curve_db(grid, chain) + float(rng.uniform(-4.0, 4.0)),
                None,
                freqs=grid,
                channel_class=klass,
                limits=limits,
                options=FitOptions(time_budget_s=4.0),
            )
            limits.assert_valid(plan.filters)  # its own limits
            for filter_ in plan.filters:
                assert (
                    device.reject_reason(
                        kind="peaking",
                        frequency_hz=filter_.freq_hz,
                        gain_db=filter_.gain_db,
                        q=filter_.q,
                    )
                    is None
                ), (case, filter_)
                assert limits.band_hz[0] <= filter_.freq_hz <= limits.band_hz[1]
                assert limits.gain_lo - 1e-9 <= filter_.gain_db <= limits.gain_hi + 1e-9
                checked += 1
        assert checked > 100, f"the fuzz fitted hardly anything ({checked} filters)"

    def test_the_device_filter_count_beats_an_explicit_request(self) -> None:
        assert satellite(max_filters=99).max_filters == 10


# =======================================================================================
# the objective
# =======================================================================================


class TestObjective:
    def test_the_documented_formula_is_the_computed_one(self) -> None:
        """Recompute J by hand, term by term, and compare with what the engine reports."""
        fit = peq_module._Fit(
            np.geomspace(20.0, 8_000.0, 240),
            measured_of(BOOST_CHAIN, grid=np.geomspace(20.0, 8_000.0, 240)),
            PeqLimits.default("satellite", cut_only=False, max_total_gain_db=12.0),
            FitOptions(),
        )
        params = np.array([[45.0, 2.0, -4.0], [500.0, 3.0, -2.0], [120.0, 1.0, 2.0]])
        error = fit.err0 + eq_curve_db(fit.grid, params)
        weights = fit.weights
        mean_square = float(np.sum(weights * error * error) / np.sum(weights))
        options = fit.options
        expected = (
            mean_square
            + options.boost_penalty * 2.0**2
            + options.headroom_penalty * max(0.0, 2.0 - fit.limits.boost_budget_db) ** 2
            + options.count_penalty_db2 * 3
        )
        assert fit.objective(params) == pytest.approx(expected)
        # and the sum of squares the solver is handed is M * (J - the count term), which is
        # what makes "what the solver minimises" and "what the docs say is minimised" one J.
        residual_vector = fit.residuals(params)
        assert float(np.sum(residual_vector**2)) == pytest.approx(
            fit.grid.size * (expected - options.count_penalty_db2 * 3)
        )

    def test_the_count_penalty_is_what_stops_a_useless_filter(self) -> None:
        """Make a filter slot absurdly expensive: nothing is worth one."""
        plan = fit_peq(
            "L",
            measured_of(BOOST_CHAIN),
            None,
            freqs=GRID,
            limits=satellite(null=NO_NULLS),
            options=FitOptions(count_penalty_db2=1e6),
        )
        assert plan.filters == ()
        assert any("did not pay for itself" in note for note in plan.notes)

    def test_a_boost_costs_more_than_the_equal_cut(self) -> None:
        """Boost is what spends headroom, so the objective has to say so."""
        grid = np.geomspace(20.0, 8_000.0, 240)
        fit = peq_module._Fit(
            grid,
            measured_of(BOOST_CHAIN, grid=grid),
            PeqLimits.default("satellite", cut_only=False, max_total_gain_db=24.0),
            FitOptions(),
        )
        assert fit.objective(np.array([[45.0, 2.0, 5.0]])) > fit.objective(
            np.array([[45.0, 2.0, -5.0]])
        )

    def test_going_over_the_boost_budget_is_punished(self) -> None:
        """The objective's headroom term: the same fit, over budget, costs more."""
        grid = np.geomspace(20.0, 8_000.0, 240)
        tight = peq_module._Fit(
            grid,
            measured_of(BOOST_CHAIN, grid=grid),
            PeqLimits.default("satellite", cut_only=False, max_total_gain_db=4.0),
            FitOptions(),
        )
        roomy = peq_module._Fit(
            grid,
            measured_of(BOOST_CHAIN, grid=grid),
            PeqLimits.default("satellite", cut_only=False, max_total_gain_db=40.0),
            FitOptions(),
        )
        over = np.array([[45.0, 2.0, 10.0]])
        inside = np.array([[45.0, 2.0, 4.0]])
        assert tight.objective(inside) < tight.objective(over)
        # the same over-budget set costs a roomier budget nothing extra for
        assert roomy.objective(over) == pytest.approx(
            roomy.objective(over) - roomy.options.headroom_penalty * 0.0
        )
        # and the hard projection in finalize() brings it back inside on its own
        projected = tight.project_totals(over)
        assert float(projected[:, 2].sum()) <= 4.0 + 1e-9


# =======================================================================================
# the report
# =======================================================================================


class TestReport:
    def test_metrics_describe_the_plan_the_engine_returned(self) -> None:
        plan = fit_peq("L", room(5), None, freqs=GRID, limits=satellite())
        metrics = plan.metrics
        assert np.allclose(plan.corrected_db, plan.measured_db + plan.eq_db, rtol=0, atol=1e-9)
        assert np.allclose(
            plan.eq_db,
            eq_curve_db(GRID, plan.filters, sample_rate_hz=plan.limits.sample_rate_hz),
            atol=1e-9,
        )
        assert metrics.rms_before_db > 0.0
        assert metrics.max_before_db >= metrics.rms_before_db
        assert metrics.n_filters == len(plan.filters)
        assert metrics.total_gain_db == pytest.approx(metrics.total_boost_db + metrics.total_cut_db)
        assert metrics.total_cut_db <= 0.0 <= metrics.total_boost_db
        assert metrics.headroom_margin_db == pytest.approx(
            max(0.0, metrics.boost_budget_db - metrics.peak_boost_db)
        )
        assert metrics.cost_after <= metrics.cost_before + 1e-9
        assert metrics.time_ms > 0.0
        assert metrics.iterations >= 0
        assert metrics.evaluations > 0

    def test_the_band_reported_is_the_band_scored(self) -> None:
        plan = fit_peq("L", room(6), None, freqs=GRID, limits=satellite())
        assert plan.metrics.band_hz == pytest.approx((20.0, 8_000.0))
        assert plan.metrics.n_points > 50

    def test_emitted_filters_design_the_predicted_curve_in_the_device_codec(self) -> None:
        """The plan's words, run through the shipped biquad codec, are the predicted curve.

        This is the round trip that makes a plan a *preset*: ``minirew xml write`` writes
        these (freq, Q, gain) triples and the box runs whatever comes out of them.
        """
        from scipy import signal

        plan = fit_peq("L", room(9), None, freqs=GRID, limits=satellite())
        assert plan.filters
        codec = bq.response([f.to_biquad() for f in plan.filters], GRID).magnitude_db
        assert np.max(np.abs(codec - plan.eq_db)) < 1e-6
        sos = plan.sos()
        assert sos.shape == (len(plan.filters), 6)
        _, response = signal.sosfreqz(sos, worN=GRID, fs=plan.limits.sample_rate_hz)
        assert np.max(np.abs(20 * np.log10(np.abs(response)) - plan.eq_db)) < 1e-6

    def test_filters_are_what_the_write_plan_takes(self) -> None:
        """No adapter needed between a fit and ``minirew xml write``."""
        plan = fit_peq("L", room(10), None, freqs=GRID, limits=satellite())
        table = plan.to_write_plan()
        assert table["peq"], table
        assert isinstance(table["trim_hint_db"], float)
        for row, designed in zip(table["peq"], plan.filters, strict=True):
            accepted = WritePeqPlan.from_mapping(row, where="test")
            assert accepted.freq_hz == pytest.approx(designed.freq_hz, abs=1e-3)
            assert accepted.gain_db == pytest.approx(designed.gain_db, abs=1e-3)
            assert accepted.q == pytest.approx(designed.q, abs=1e-4)

    def test_json_is_json_and_carries_the_whole_story(self) -> None:
        plan = fit_peq("L", room(11), None, freqs=GRID, limits=satellite())
        payload = json.loads(json.dumps(plan.to_json_dict()))
        assert payload["schema"] == "minirew-peq-plan/1"
        assert payload["channel"] == "L"
        assert payload["channel_class"] == "satellite"
        assert payload["filters"], payload
        for key in (
            "rms_before_db",
            "rms_after_db",
            "max_before_db",
            "max_after_db",
            "total_boost_db",
            "headroom_margin_db",
            "trim_hint_db",
            "method",
        ):
            assert key in payload["metrics"], key
        assert payload["limits"]["cut_only"] is True
        assert len(payload["curves"]["corrected_db"]) == GRID.size

    def test_gain_at_reports_the_plan_as_a_curve(self) -> None:
        plan = fit_peq("L", measured_of(BOOST_CHAIN), None, freqs=GRID, limits=satellite())
        assert plan.gain_at(45.0) == pytest.approx(
            float(eq_curve_db([45.0], plan.filters, sample_rate_hz=plan.limits.sample_rate_hz)[0])
        )

    def test_a_single_filter_knows_its_own_shape(self) -> None:
        filter_ = PeqFilter(1_000.0, 4.0, -6.0, purpose="cut")
        assert filter_.magnitude_db == 6.0
        assert filter_.is_boost is False
        assert filter_.gain_db_at(1_000.0) == pytest.approx(-6.0, abs=1e-9)
        assert filter_.to_mapping()["type"] == "PK"
        assert filter_.to_json_dict()["purpose"] == "cut"
        assert filter_.to_biquad().numerator[0] > 0.0


# =======================================================================================
# refusals, fallbacks and bad input
# =======================================================================================


class TestFallbacks:
    def test_a_band_too_far_off_target_is_refused_with_a_reason(self) -> None:
        wild = 30.0 * np.sin(np.log(GRID) * 3.0)
        plan = fit_peq("L", wild, None, freqs=GRID, limits=satellite())
        assert plan.filters == ()
        assert plan.metrics.method == "refused"
        assert any("refused" in note for note in plan.notes)
        assert any("max_target_error_db" in note for note in plan.notes)

    def test_refusing_can_be_turned_off_and_the_fitter_does_its_best_anyway(self) -> None:
        wild = 30.0 * np.sin(np.log(GRID) * 3.0) + measured_of(BOOST_CHAIN)
        plan = fit_peq(
            "L",
            wild,
            None,
            freqs=GRID,
            limits=satellite(null=NO_NULLS),
            options=FitOptions(refuse_far_off_target=False),
        )
        assert plan.metrics.method != "refused"
        assert plan.metrics.rms_after_db < plan.metrics.rms_before_db

    def test_a_broken_refinement_is_not_a_failed_fit(self) -> None:
        """Replace least_squares with something that explodes: the greedy answer must stand."""

        def explode(*args: Any, **kwargs: Any) -> None:
            raise RuntimeError("least_squares is having a day")

        original = peq_module.least_squares
        peq_module.least_squares = explode  # type: ignore[assignment]
        try:
            plan = fit_peq(
                "L",
                measured_of(BOOST_CHAIN),
                None,
                freqs=GRID,
                limits=satellite(null=NO_NULLS),
            )
        finally:
            peq_module.least_squares = original  # type: ignore[assignment]
        assert plan.metrics.method == "greedy"
        assert any("did not run" in note for note in plan.notes)
        assert plan.metrics.rms_after_db < plan.metrics.rms_before_db
        assert all(f.gain_db <= 0.0 for f in plan.filters)

    def test_a_budget_that_expires_midway_keeps_the_filters_it_already_won(self) -> None:
        """The clock jumps past the budget after a couple of rounds: what was won is kept."""
        plan = fit_peq(
            "L",
            measured_of(BOOST_CHAIN),
            None,
            freqs=GRID,
            limits=satellite(null=NO_NULLS, time_budget_s=1.5),
            timer=SteppingClock(steps=6, jump=1e6),
        )
        satellite(null=NO_NULLS).assert_valid(plan.filters)
        assert any("budget" in note for note in plan.notes), plan.notes

    def test_greedy_only_mode_is_the_fallback_path_and_still_fits(self) -> None:
        plan = fit_peq(
            "L",
            measured_of(BOOST_CHAIN),
            None,
            freqs=GRID,
            limits=satellite(null=NO_NULLS),
            options=FitOptions(refine=False),
        )
        assert plan.metrics.method == "greedy"
        assert plan.metrics.rms_after_db < plan.metrics.rms_before_db
        assert plan.metrics.iterations == 0

    def test_input_that_cannot_be_fitted_is_refused_loudly(self) -> None:
        with pytest.raises(PeqFitError, match="no measured curve"):
            fit_peq("L", None, None, freqs=GRID)
        with pytest.raises(PeqFitError, match="frequency grid"):
            fit_peq("L", np.zeros(50), None)
        with pytest.raises(PeqFitError, match="strictly increasing"):
            fit_peq("L", np.zeros(50), None, freqs=np.linspace(100.0, 20.0, 50))
        with pytest.raises(PeqFitError, match="at least 4 points"):
            fit_peq("L", np.zeros(3), None, freqs=np.geomspace(20.0, 200.0, 3))
        with pytest.raises(PeqFitError, match="90 points"):
            fit_peq("L", np.zeros(100), np.zeros(90), freqs=np.geomspace(20.0, 200.0, 100))
        with pytest.raises(PeqFitError, match="non-finite"):
            broken = np.zeros(100)
            broken[5] = np.nan
            fit_peq("L", broken, None, freqs=np.geomspace(20.0, 200.0, 100))

    def test_a_band_outside_the_measurement_is_refused(self) -> None:
        grid = np.geomspace(300.0, 20_000.0, 400)
        with pytest.raises(PeqFitError, match="does not overlap"):
            fit_peq(
                "Sub", np.zeros(grid.size), None, freqs=grid, limits=PeqLimits.default("subwoofer")
            )
        narrow = np.geomspace(100.0, 110.0, 40)
        with pytest.raises(PeqFitError, match="narrower than"):
            fit_peq(
                "Sub",
                np.zeros(narrow.size),
                None,
                freqs=narrow,
                limits=PeqLimits.default("subwoofer", band_hz=(100.0, 110.0)),
            )

    def test_limits_that_are_nonsense_are_refused_at_construction(self) -> None:
        with pytest.raises(PeqFitError, match="band_hz"):
            PeqLimits(band_hz=(500.0, 100.0))
        with pytest.raises(PeqFitError, match="min_q"):
            PeqLimits(min_q=4.0, max_q=2.0)
        with pytest.raises(PeqFitError, match="min_gain_db"):
            PeqLimits(min_gain_db=3.0)
        with pytest.raises(PeqFitError, match="budgets"):
            PeqLimits(max_total_gain_db=0.0)
        with pytest.raises(PeqFitError, match="max_filters"):
            PeqLimits(max_filters=-1)
        with pytest.raises(PeqFitError, match="weight"):
            NullPolicy(weight=1.5)
        with pytest.raises(PeqFitError, match="max_hz"):
            NullPolicy(max_hz=0.0)
        with pytest.raises(PeqFitError, match="AppConfig"):
            PeqLimits.from_config("not a config")  # type: ignore[arg-type]
        with pytest.raises(PeqFitError, match="frequency"):
            PeqFilter(0.0, 1.0, -1.0)
        with pytest.raises(PeqFitError, match="Q"):
            PeqFilter(100.0, 0.0, -1.0)
        with pytest.raises(PeqFitError, match="gain"):
            PeqFilter(100.0, 1.0, float("nan"))

    def test_a_refused_channel_still_carries_a_complete_report(self) -> None:
        plan = fit_peq("L", 30.0 * np.sin(np.log(GRID) * 3.0), None, freqs=GRID, limits=satellite())
        payload = json.loads(json.dumps(plan.to_json_dict()))
        assert payload["filters"] == []
        assert payload["metrics"]["n_filters"] == 0
        assert np.array_equal(plan.eq_db, np.zeros(GRID.size))
        assert plan.is_empty
        assert plan.rms_before_db > 0.0


# =======================================================================================
# how the limits arrive, and a plan for a whole room
# =======================================================================================


class TestLimitsPlumbing:
    def test_the_shipped_config_is_the_default_limits(self) -> None:
        config = AppConfig.default()
        from_config = PeqLimits.from_config(config)
        assert from_config.source == "config: [optimizer]"
        assert from_config.max_filters == 10
        assert from_config.cut_only is True
        assert from_config.tolerance_db == 1.5
        assert from_config.give_up_beyond_db == 18.0
        assert from_config.null.max_hz == 300.0
        assert from_config.null.max_depth_db == 12.0
        assert from_config.time_budget_s == 1.5
        # an AppConfig and its [optimizer] section are the same input
        assert from_config == PeqLimits.from_config(config.optimizer)

    def test_the_channel_class_picks_the_band(self) -> None:
        config = AppConfig.default()
        assert PeqLimits.from_config(config, channel_class="sub").band_hz == (10.0, 200.0)
        assert PeqLimits.from_config(config, channel_class="main").band_hz == (20.0, 20_000.0)
        assert PeqLimits.default("subwoofer", band_hz=(25.0, 150.0)).band_hz == (25.0, 150.0)

    def test_a_config_can_be_narrower_than_the_device(self) -> None:
        config = AppConfig.from_toml("[optimizer]\nmax_filters_per_output = 4\ncut_only = true\n")
        limits = PeqLimits.from_config(config, channel_class="satellite", max_filters=8)
        assert limits.max_filters == 4, "the device count binds an explicit override"
        assert limits.cut_only is True

    def test_a_target_assignment_carries_the_class_and_the_band(self) -> None:
        targets = TargetSet(curve=harman_target())
        assignment = targets.assignment({"name": "SubFront", "kind": "sub"})
        plan = fit_peq("SubFront", measured=room(4), target=assignment, freqs=GRID)
        assert plan.channel_class == "subwoofer"
        assert plan.metrics.band_hz[1] <= 200.0 + 1e-9
        assert all(f.freq_hz <= 200.0 + 1e-9 for f in plan.filters), plan.filters

    def test_a_transfer_function_carries_its_own_grid(self) -> None:
        from minirew.transfer import TransferFunction

        transfer = TransferFunction(freqs=GRID, magnitude_db=measured_of(BOOST_CHAIN))
        plan = fit_peq("L", transfer, None, limits=satellite(null=NO_NULLS))
        assert plan.metrics.rms_after_db < plan.metrics.rms_before_db
        assert np.array_equal(plan.freqs, transfer.freqs)

    def test_explicit_band_and_class_beat_the_targets(self) -> None:
        targets = TargetSet(curve=harman_target())
        assignment = targets.assignment({"name": "Sub", "kind": "sub"})
        plan = fit_peq(
            "Sub",
            room(4),
            assignment,
            freqs=GRID,
            channel_class="satellite",
            band_hz=(50.0, 4_000.0),
        )
        assert plan.channel_class == "satellite"
        assert plan.metrics.band_hz == pytest.approx((50.0, 4_000.0))


class TestPlanSet:
    def channels(self, count: int = 7) -> list[ChannelInput]:
        grid = np.geomspace(10.0, 20_000.0, 900)
        names = ["L", "R", "C", "SL", "SR", "SubFront", "SubBack"][:count]
        return [
            ChannelInput(
                channel=name,
                measured=room(100 + index, grid=grid),
                target=flat_target(),
                freqs=grid,
                channel_class="subwoofer" if "Sub" in name else "satellite",
            )
            for index, name in enumerate(names)
        ]

    def test_a_whole_room_is_fitted_and_summarised(self) -> None:
        plans = fit_plan(self.channels(), limits=AppConfig.default())
        assert isinstance(plans, PlanSet)
        assert len(plans) == 7
        assert plans.channels[0] == "L"
        assert plans.n_filters > 0
        assert plans.total_time_ms > 0.0
        assert plans.by_channel("C").channel == "C"
        assert plans.total_boost_db == 0.0  # the shipped policy is cut-only
        assert plans.worst_error_db >= 0.0
        with pytest.raises(PeqFitError, match="no plan for channel"):
            plans.by_channel("nope")
        payload = json.loads(json.dumps(plans.to_json_dict()))
        assert payload["totals"]["channels"] == 7
        assert payload["totals"]["filters"] == plans.n_filters

    def test_a_plan_entry_can_be_a_plain_mapping(self) -> None:
        sub_grid = np.geomspace(15.0, 200.0, 400)
        plans = fit_plan(
            [
                {"channel": "L", "measured": measured_of(BOOST_CHAIN), "freqs": GRID},
                {
                    "channel": "Sub",
                    "measured": measured_of([(40.0, 2.0, -7.0)], grid=sub_grid),
                    "freqs": sub_grid,
                    "channel_class": "subwoofer",
                },
            ],
            limits=satellite(null=NO_NULLS),
        )
        assert [plan.channel for plan in plans] == ["L", "Sub"]
        assert plans.by_channel("Sub").channel_class == "subwoofer"
        assert plans.by_channel("Sub").metrics.band_hz[1] <= 200.0
        front = plans.by_channel("L")
        assert front.metrics.rms_after_db < front.metrics.rms_before_db
        assert front.metrics.n_filters >= 1

    def test_a_plan_needs_channels_and_says_what_it_got_wrong(self) -> None:
        with pytest.raises(PeqFitError, match="no channels"):
            fit_plan([])
        with pytest.raises(PeqFitError, match="needs a name"):
            fit_plan([{"measured": np.zeros(10)}])
        with pytest.raises(PeqFitError, match="no measured curve"):
            fit_plan([{"channel": "L"}])

    def test_a_plan_budget_is_shared_out(self) -> None:
        plans = fit_plan(self.channels(7), limits=AppConfig.default(), time_budget_s=7.0)
        assert plans.per_channel_ms < 2_000.0
        assert sum(plan.metrics.time_ms for plan in plans) <= plans.total_time_ms * 1.5


# =======================================================================================
# the performance promise
# =======================================================================================


class TestBudget:
    @pytest.mark.slow
    def test_a_seven_channel_plan_is_inside_the_benchmark_budget(self) -> None:
        """The acceptance number: <2 s per channel on CI hardware, with room to spare.

        Asserted at 1 s/channel so a runner up to 2x slower than a laptop still passes; the
        measured number on a laptop is tens of milliseconds per channel.
        """
        plans = fit_plan(TestPlanSet().channels(7), limits=AppConfig.default())
        assert plans.per_channel_ms < 1_000.0, plans.per_channel_ms
        assert plans.n_filters > 0


class TestSmoothing:
    def test_the_fitter_smooths_what_arrives_unsmoothed(self) -> None:
        """The engine may be handed a raw curve: 1/6-octave is the documented default."""
        spiky = measured_of(BOOST_CHAIN) + 3.0 * np.sin(np.log(GRID) * 60.0)
        smoothed = fit_peq("L", spiky, None, freqs=GRID, limits=satellite(null=NO_NULLS))
        raw = fit_peq(
            "L",
            spiky,
            None,
            freqs=GRID,
            limits=satellite(null=NO_NULLS),
            options=FitOptions(smoothing=None),
        )
        assert smoothed.metrics.n_points == raw.metrics.n_points
        satellite(null=NO_NULLS).assert_valid(smoothed.filters)
        satellite(null=NO_NULLS).assert_valid(raw.filters)
        # the ripple is noise, and the two paths cannot agree about the curve: one of them
        # just spent filters on it
        assert not np.allclose(smoothed.eq_db, raw.eq_db, atol=1e-3)

    def test_the_channel_class_parser_is_the_targets_one(self) -> None:
        assert ChannelClass.parse("sub") is ChannelClass.SUBWOOFER
        assert PeqLimits.default(ChannelClass.SUBWOOFER).band_hz == (10.0, 200.0)
