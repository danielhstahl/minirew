"""Dual-sub consolidation: one virtual sub from two (or more) measured ones.

This is the step the user actually runs in MiniDSP **MSO** (ticket ``mini-lu3.5``):
measure every subwoofer at every listening position, then solve for the *relative gain*
and *relative delay* of ``SubFront``/``SubBack`` that makes the pair behave as one
virtual subwoofer, and finally equalise that merged response against the sub target under
the headroom rule.  The recorded outcome of the vendored rig is in
``tests/fixtures/expected.json`` (``expected.mso``): relative sub trims of **-9.30 dB /
-5.09 dB** (so 4.21 dB of front-vs-back balance), a **11.78 ms** ``SubBack`` delay, and
three PEQ sections per sub output, every one of them a cut exactly **6.0 dB** deep.

    from minirew.optimizer import consolidate_subs

    result = consolidate_subs(measurements, target=harman_target())
    result.settings                # per-sub gain + delay, normalised to "no boost"
    result.relative_delay_ms       # second sub minus first: feeds delay.SubMerge
    result.peq                     # the joint PEQ of the merged pair (a PeqPlan)
    result.cost                    # how much search that cost: evaluations and milliseconds
    print(result.summary())

What "behave as one sub" means, precisely
-----------------------------------------
Two subwoofers at different places cannot be made identical: at any seat their pressures
arrive with a frequency-dependent relative phase, and no single delay fixes that over a
band.  So the objective is not "make them equal", it is the three things the ticket names
and that a pair actually needs:

* **maximise the in-room low-frequency energy**, scored as the deficit against a ceiling
  that is both reachable and candidate-independent: for each seat, the level every
  subwoofer would deliver if each carried the group's own RMS level there and every arrival
  was in phase - i.e. the one virtual sub.  A pair that cancels itself sits below it, a
  pair that over-drives sits above it, and the term is squared so both cost.
* **minimise the position-to-position variance**: the variance across the seats of the
  level at each frequency, which is what "the bass is different in every chair" means
  numerically.
* **keep the pair a pair**: the variance of the subwoofers' own contribution levels, so the
  search cannot buy a smoother curve by turning one subwoofer down and letting the other
  do all the work.

Each seat's own mean level is taken out before scoring, because the pair's absolute level
is an output trim and not a sub-to-sub decision (the same split the PEQ fitter makes, see
:attr:`~minirew.optimizer.peq.FitMetrics.trim_hint_db`); what is left - the shape - is what
the subwoofers' relative gain and delay can actually move.  What the search found on the
level axis is reported as :attr:`SubConsolidation.pair_trim_db`.

:func:`consolidate_subs` therefore minimises

    J(gain, delay) = mean seats, freqs of (shape(level) - shape(aim))^2
                     + variance_weight * mean freqs of var_seats(level)
                     + balance_weight  * mean seats, freqs of var_subs(contribution)

with ``aim = 10*log10(n_subs * mean_sub |H_sub,seat|^2) + target_shape`` (§2 of
``docs/optimizer-multisub.md``).  Everything is in the caller's own dB units: no absolute
SPL is needed, and the answer does not depend on the sweep level.

Deterministic, and it says what it cost
---------------------------------------
The search is a bounded coordinate/grid search: a coarse full-range grid per free
subwoofer, then :attr:`~SearchOptions.refine_passes` shrinking refinements around the
incumbent.  No randomness, no wall-clock cutoff, no dependence on dictionary order - the
same inputs give the same numbers on every machine, which is what makes the recorded-fixture
test in ``tests/test_optimizer_multisub.py`` meaningful.  What it spent is reported in
:data:`SubConsolidation.cost` (candidate points, band grid, milliseconds) rather than
hidden, so the benchmark case can gate on it.
"""

from __future__ import annotations

import math
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Final

import numpy as np

from ..errors import PlanningError
from ..impulse import ImpulseResponse
from ..merge import average_responses, coherence, magnitude_spread_db
from ..transfer import TransferFunction, ir_to_transfer, transfer_from_spectrum
from ..util import format_table
from .peq import FitOptions, PeqLimits, PeqPlan, fit_peq

#: A single gain or delay, or a column of them: the search hands both forms to the same
#: helpers - one candidate, or a whole candidate grid at once.
Drives = Sequence[float] | np.ndarray

__all__ = [
    "DEFAULT_BAND_HZ",
    "DEFAULT_BALANCE_WEIGHT",
    "DEFAULT_DELAY_BOUND_MS",
    "DEFAULT_GAIN_BOUND_DB",
    "DEFAULT_NULL_FLOOR_DB",
    "DEFAULT_VARIANCE_WEIGHT",
    "MSO_SECTION_CUT_DB",
    "MSO_SECTIONS_PER_SUB",
    "PLAN_SCHEMA",
    "HeadroomRule",
    "SearchCost",
    "SearchOptions",
    "SubArray",
    "SubConsolidation",
    "SubMeasurement",
    "SubSetting",
    "SyntheticRoom",
    "SyntheticSub",
    "consolidate_subs",
    "synthetic_sub_room",
]

#: Schema tag of a consolidation's JSON form (``mini-lu3.6`` embeds it in the plan).
PLAN_SCHEMA: Final = "minirew-multisub/1"

#: The band a sub pair is consolidated over: below the crossover, above the room's floor.
DEFAULT_BAND_HZ: Final = (20.0, 150.0)
#: The ticket's bound: +/- 20 ms of relative delay.
DEFAULT_DELAY_BOUND_MS: Final = 20.0
#: The ticket's bound: +/- 12 dB of relative gain.
DEFAULT_GAIN_BOUND_DB: Final = 12.0
#: Levels this far below the loudest reading stop counting (a null is not a phase error).
DEFAULT_NULL_FLOOR_DB: Final = 50.0
#: What one dB^2 of seat-to-seat variance is worth, in dB^2 of level error.
DEFAULT_VARIANCE_WEIGHT: Final = 1.0
#: What one dB^2 of subwoofer-to-subwoofer imbalance is worth, in dB^2 of level error.
DEFAULT_BALANCE_WEIGHT: Final = 1.0
#: MSO config 1 floors the section size here, which is what leaves head-room for the subs.
MSO_SECTION_CUT_DB: Final = 6.0
#: ... and it spent exactly this many sections per sub output on the reference rig.
MSO_SECTIONS_PER_SUB: Final = 3
#: Sample rate delays are quantised to (the Flex HT's only rate).
DEFAULT_SAMPLE_RATE_HZ: Final = 48_000
#: Speed of sound, m/s (the same figure the delay module uses).
SPEED_OF_SOUND_M_S: Final = 343.0


# =====================================================================================
# inputs
# =====================================================================================


def _complex_on_grid(source: Any, freqs: Any, grid: np.ndarray, *, what: str) -> np.ndarray:
    """``source`` as a complex response on ``grid``.

    Accepted, in the order tried: a complex array plus its ``freqs``, a
    :class:`~minirew.transfer.TransferFunction`, an
    :class:`~minirew.impulse.ImpulseResponse` (FFT'd here), or anything with
    ``freqs``/``magnitude_db``.  Phase is unwrapped before interpolation, see
    :func:`_as_complex`.
    """
    grid = np.asarray(grid, dtype=float)

    def from_pair(f: np.ndarray, complex_values: np.ndarray) -> np.ndarray:
        order = np.argsort(f)
        f, values = np.asarray(f, float)[order], np.asarray(complex_values, complex)[order]
        real = np.interp(grid, f, values.real)
        imag = np.interp(grid, f, values.imag)
        return real + 1j * imag

    if isinstance(source, ImpulseResponse):
        tf = ir_to_transfer(source.h, source.samplerate, group_delay=False)
        return from_pair(tf.freqs, _as_complex(tf))
    if isinstance(source, TransferFunction):
        return from_pair(source.freqs, _as_complex(source))
    own = getattr(source, "freqs", None)
    if own is not None and hasattr(source, "magnitude_db"):
        return from_pair(own, _as_complex(source))
    if freqs is None:
        raise PlanningError(
            f"{what}: a bare response needs its frequency grid (pass freqs= or a "
            "TransferFunction/ImpulseResponse)"
        )
    return from_pair(freqs, np.asarray(source, dtype=complex))


def _as_complex(tf: TransferFunction) -> np.ndarray:
    """A transfer function's magnitude/phase as a complex response (phase unwrapped)."""
    magnitude = np.asarray(tf.magnitude_db, dtype=float)
    linear = 10.0 ** (magnitude / 20.0)
    if tf.phase_deg is None:
        return linear
    # Unwrap in radians and stay there: a wrapped phase interpolated across a +/-180 degree
    # jump invents a delay that was never in the measurement, which is exactly the error
    # this module is asked to measure.
    phase = np.unwrap(np.deg2rad(np.asarray(tf.phase_deg, dtype=float)))
    return linear * np.exp(1j * phase)


@dataclass(frozen=True)
class SubMeasurement:
    """One subwoofer measured at one listening position."""

    #: Which subwoofer this is (``SubFront``, ``SubBack``, ...).
    sub: str
    #: Which listening position it was measured at (``seat-1``, ...).
    position: str
    #: The response: complex samples, a TransferFunction or an ImpulseResponse.
    response: Any
    #: Frequency grid of :attr:`response` when it is a bare array.
    freqs: np.ndarray | None = None

    def __post_init__(self) -> None:
        if not str(self.sub):
            raise PlanningError("a SubMeasurement needs the subwoofer it belongs to")
        if not str(self.position):
            raise PlanningError("a SubMeasurement needs the listening position it was taken at")
        if self.freqs is not None:
            object.__setattr__(self, "freqs", np.asarray(self.freqs, dtype=float))

    @classmethod
    def parse(cls, entry: Any) -> SubMeasurement:
        """One measurement from a mapping, a sequence or an existing ``SubMeasurement``."""
        if isinstance(entry, SubMeasurement):
            return entry
        from ..util import as_mapping

        data = as_mapping(entry)
        missing = [key for key in ("sub", "position", "response") if key not in data]
        if missing:
            raise PlanningError(f"a sub measurement needs {', '.join(missing)}")
        return cls(
            sub=str(data["sub"]),
            position=str(data["position"]),
            response=data["response"],
            freqs=data.get("freqs"),
        )

    def spectrum(self, grid: np.ndarray) -> np.ndarray:
        """The measurement as complex samples on ``grid``."""
        return _complex_on_grid(
            self.response, self.freqs, grid, what=f"{self.sub} at {self.position}"
        )


@dataclass(frozen=True)
class SubArray:
    """Every subwoofer measured at every listening position, stacked for the search.

    Rows are ordered, and the order is the module's only reliance on input order:
    :attr:`subs` and :attr:`positions` are sorted, so shuffling the input list cannot
    change the answer.  Accepted input shapes and refusals: ``docs/optimizer-multisub.md``
    §1.
    """

    measurements: tuple[SubMeasurement, ...]
    #: Frequencies the stack is sampled at (Hz, log spaced inside the band).
    grid: np.ndarray
    #: ``(sub, position, frequency)`` complex stack.
    stack: np.ndarray
    subs: tuple[str, ...]
    positions: tuple[str, ...]

    @classmethod
    def from_measurements(
        cls,
        measurements: Iterable[Any],
        *,
        band_hz: tuple[float, float] = DEFAULT_BAND_HZ,
        points_per_octave: float = 24.0,
        grid: np.ndarray | None = None,
    ) -> SubArray:
        items = [SubMeasurement.parse(entry) for entry in measurements]
        if not items:
            raise PlanningError("consolidate_subs needs at least one subwoofer measurement")
        subs = sorted({item.sub for item in items})
        positions = sorted({item.position for item in items})
        seen = [(item.sub, item.position) for item in items]
        duplicates = sorted({key for key in seen if seen.count(key) > 1})
        if duplicates:
            raise PlanningError(
                "one subwoofer was measured twice at the same position: "
                f"{[' at '.join(key) for key in duplicates]}; merge the repeats before consolidating"
            )
        missing = [
            f"{sub} at {position}"
            for sub in subs
            for position in positions
            if (sub, position) not in seen
        ]
        if missing:
            raise PlanningError(
                "every subwoofer has to be measured at every position; missing: "
                + ", ".join(missing)
            )
        low, high = float(band_hz[0]), float(band_hz[1])
        if not 0.0 < low < high:
            raise PlanningError(f"band_hz must satisfy 0 < low < high, got {band_hz!r}")
        if grid is None:
            octaves = math.log2(high / low) * float(points_per_octave)
            grid = np.geomspace(low, high, max(8, int(octaves) + 1))
        grid = np.asarray(grid, dtype=float)
        order = {(item.sub, item.position): item for item in items}
        stack = np.empty((len(subs), len(positions), grid.size), dtype=complex)
        for i, sub in enumerate(subs):
            for j, position in enumerate(positions):
                stack[i, j] = order[(sub, position)].spectrum(grid)
        if not np.all(np.isfinite(stack.real)) or not np.all(np.isfinite(stack.imag)):
            raise PlanningError("a subwoofer measurement is not finite over the search band")
        return cls(
            measurements=tuple(items),
            grid=grid,
            stack=stack,
            subs=tuple(subs),
            positions=tuple(positions),
        )

    @property
    def index_of(self) -> dict[str, int]:
        """Subwoofer name to row in :attr:`stack`."""
        return {name: i for i, name in enumerate(self.subs)}

    def summary(self) -> str:
        return (
            f"{len(self.subs)} subs x {len(self.positions)} positions x {self.grid.size} "
            f"points, {self.grid[0]:.1f}-{self.grid[-1]:.1f} Hz"
        )


# =====================================================================================
# the objective
# =====================================================================================


@dataclass(frozen=True)
class SearchOptions:
    """The bounds, the grid and the weights of one consolidation search.

    Every number here is a knob with a documented meaning (``docs/optimizer-multisub.md``
    §2-§3): the bounds are the ticket's, the steps are the search's, and
    :attr:`variance_weight` is the exchange rate between the two halves of the objective.
    """

    #: Band the pair is consolidated over - below the crossover, above the room's floor.
    band_hz: tuple[float, float] = DEFAULT_BAND_HZ
    #: Density of the search grid, log-spaced points per octave.
    points_per_octave: float = 24.0
    #: Relative delay is searched in ``+/-`` this many milliseconds (the ticket's bound).
    delay_bound_ms: float = DEFAULT_DELAY_BOUND_MS
    #: Relative gain is searched in ``+/-`` this many decibels (the ticket's bound).
    gain_bound_db: float = DEFAULT_GAIN_BOUND_DB
    #: Coarse pass steps; the coarse grid spans the whole bound at this spacing.
    coarse_delay_step_ms: float = 1.0
    coarse_gain_step_db: float = 1.0
    #: Shrinking refinements after the coarse pass; each divides the previous step.
    refine_passes: int = 4
    refine_divisions: int = 4
    #: How many times the whole schedule is swept (more than one helps a 3+ sub room).
    coordinate_sweeps: int = 1
    #: What 1 dB^2 of seat-to-seat variance costs, in dB^2 of level error.
    variance_weight: float = DEFAULT_VARIANCE_WEIGHT
    #: What 1 dB^2 of subwoofer-to-subwoofer *imbalance* costs.  This is the term that
    #: keeps a pair a pair: without it the smoothest sum is the one where the nearer
    #: subwoofer does all the work, so the search pays for an imbalance with in-room energy
    #: and gets a single subwoofer with a spare.  Zero turns the level axes into a
    #: shape-only decision, which is what MSO's own gain stage does *not* do.
    balance_weight: float = DEFAULT_BALANCE_WEIGHT
    #: Readings this far below the loudest one are treated as nulls and stop scoring.
    null_floor_db: float = DEFAULT_NULL_FLOOR_DB
    #: Sample rate the returned delays are quantised to.
    sample_rate_hz: int = DEFAULT_SAMPLE_RATE_HZ
    #: The user's target shape (curve, array on the band grid, or a constant), if any.
    target: Any = None

    def __post_init__(self) -> None:
        low, high = float(self.band_hz[0]), float(self.band_hz[1])
        if not 0.0 < low < high:
            raise PlanningError(f"band_hz must satisfy 0 < low < high, got {self.band_hz!r}")
        object.__setattr__(self, "band_hz", (low, high))
        if float(self.points_per_octave) <= 0.0:
            raise PlanningError("points_per_octave must be above 0")
        if min(float(self.delay_bound_ms), float(self.gain_bound_db)) <= 0.0:
            raise PlanningError("the delay and gain bounds must be above 0")
        if min(float(self.coarse_delay_step_ms), float(self.coarse_gain_step_db)) <= 0.0:
            raise PlanningError("the coarse steps must be above 0")
        if int(self.refine_passes) < 0 or int(self.refine_divisions) < 2:
            raise PlanningError("refine_passes must not be negative and refine_divisions >= 2")
        if int(self.coordinate_sweeps) < 1:
            raise PlanningError("coordinate_sweeps must be at least 1")
        if float(self.variance_weight) < 0.0 or float(self.balance_weight) < 0.0:
            raise PlanningError("variance_weight and balance_weight must not be negative")
        if float(self.null_floor_db) <= 0.0:
            raise PlanningError("null_floor_db must be above 0")

    @property
    def delay_step_ms(self) -> float:
        """The step the finest refinement reaches: ``coarse / divisions**refine_passes``."""
        return float(self.coarse_delay_step_ms) / float(self.refine_divisions) ** int(
            self.refine_passes
        )

    @property
    def gain_step_db(self) -> float:
        """The gain equivalent of :attr:`delay_step_ms`."""
        return float(self.coarse_gain_step_db) / float(self.refine_divisions) ** int(
            self.refine_passes
        )

    def to_json_dict(self) -> dict[str, Any]:
        from dataclasses import asdict

        out = asdict(self)
        out["band_hz"] = [self.band_hz[0], self.band_hz[1]]
        out["target"] = _describe_target(self.target)
        out["final_delay_step_ms"] = self.delay_step_ms
        out["final_gain_step_db"] = self.gain_step_db
        return out


def _describe_target(target: Any) -> Any:
    """A target shape as something JSON can hold."""
    if target is None:
        return None
    name = getattr(target, "name", None)
    if name:
        return str(name)
    if isinstance(target, (int, float)):
        return float(target)
    return type(target).__name__


def _shape_on_grid(target: Any, grid: np.ndarray) -> np.ndarray:
    """The target's *shape* on ``grid``, mean-removed: a shaping, never an absolute level.

    Taking the in-band mean out is what lets a consolidated pair be aimed at a Harman-style
    curve without the caller having to say what SPL that curve is worth at -12 dBFS.
    """
    if target is None:
        return np.zeros_like(grid)
    evaluate = getattr(target, "evaluate", None)
    if callable(evaluate):
        values = np.asarray(evaluate(grid), dtype=float).reshape(-1)
    elif hasattr(target, "freqs") and hasattr(target, "magnitude_db"):
        from ..calibration import interpolate_log

        values = interpolate_log(
            grid,
            np.asarray(target.freqs, dtype=float),
            np.asarray(target.magnitude_db, dtype=float),
            extrapolate="edge",
        )
    else:
        array = np.asarray(target, dtype=float).reshape(-1)
        if array.size == 1:
            values = np.full(grid.size, float(array[0]))
        elif array.size == grid.size:
            values = array
        else:
            raise PlanningError(
                f"the target has {array.size} points and the search grid has {grid.size}; "
                "pass a curve, an array on the search grid, or a single level"
            )
    return values - float(np.mean(values))


@dataclass(frozen=True)
class _Objective:
    """The three scored terms, on the measurement stack (docs/optimizer-multisub.md §2)."""

    #: ``(sub, seat, frequency)`` complex responses as measured.
    stack: np.ndarray
    #: ``(frequency,)`` grid the responses are sampled on.
    grid: np.ndarray
    #: ``(seat, frequency)`` aim: the reachable ceiling plus the target shape (§2.1).
    aim: np.ndarray
    #: :attr:`aim` with each seat's own mean level removed (§2.1: the pair's level is a
    #: trim, not a sub-to-sub decision, so only its *shape* is scored).
    aim_shape: np.ndarray
    #: ``(sub, seat, frequency)`` level of each subwoofer as measured, dB (§2.3).
    sub_levels: np.ndarray
    #: Levels below this stop scoring (a null is not a phase error, §2.4).
    floor_db: float
    #: What 1 dB^2 of seat-to-seat variance is worth.
    variance_weight: float
    #: What 1 dB^2 of subwoofer-to-subwoofer imbalance is worth.
    balance_weight: float = DEFAULT_BALANCE_WEIGHT

    @classmethod
    def build(
        cls,
        stack: np.ndarray,
        grid: np.ndarray,
        *,
        target: Any = None,
        variance_weight: float = DEFAULT_VARIANCE_WEIGHT,
        balance_weight: float = DEFAULT_BALANCE_WEIGHT,
        null_floor_db: float = DEFAULT_NULL_FLOOR_DB,
    ) -> _Objective:
        magnitude = np.abs(stack)
        loudest = 20.0 * np.log10(max(float(magnitude.max()), 1e-30))
        floor = loudest - float(null_floor_db)
        shape = _shape_on_grid(target, grid)
        # The ceiling: what each seat would receive if every subwoofer delivered the
        # group's own RMS level at that seat and every arrival was in phase - i.e. the one
        # virtual sub this module is asked to build (``docs/optimizer-multisub.md`` §2.1).
        # Candidate-independent on purpose: a
        # target that moved with the candidate could not lose the search.  The RMS (energy)
        # mean is what makes a balanced pair the reachable maximum: for two subwoofers the
        # ceiling is sqrt(2(a^2+b^2)) against a sum of a+b, and the two agree only when
        # a == b.
        power = np.abs(stack) ** 2
        ceiling = 10.0 * np.log10(stack.shape[0] * power.mean(axis=0) + 1e-30)
        aim = np.maximum(ceiling + shape[None, :], floor)
        return cls(
            stack=stack,
            grid=grid,
            aim=aim,
            aim_shape=aim - aim.mean(axis=-1, keepdims=True),
            floor_db=float(floor),
            variance_weight=float(variance_weight),
            balance_weight=float(balance_weight),
            sub_levels=np.maximum(20.0 * np.log10(np.maximum(np.abs(stack), 1e-15)), float(floor)),
        )

    def level(self, gains_db: Drives, delays_ms: Drives) -> np.ndarray:
        """``(seat, frequency)`` dB level of the sum with these gains and delays."""
        return self._levels(self.contributions(gains_db, delays_ms))

    def contributions(self, gains_db: Drives, delays_ms: Drives) -> np.ndarray:
        """The per-sub contributions with the candidate applied, ``(sub, seat, freq)``."""
        weights = _weights(gains_db, delays_ms, self.grid)
        return self.stack * weights[:, None, :]

    def _levels(self, contributions: np.ndarray) -> np.ndarray:
        summed = contributions.sum(axis=0)
        return np.maximum(20.0 * np.log10(np.maximum(np.abs(summed), 1e-15)), self.floor_db)

    def imbalance_db2(self, contributions: np.ndarray) -> float:
        """Mean squared spread of the subwoofers' own contribution levels, dB^2.

        A pair where one sub does all the work is zero for this term only when the other
        has been turned down to nothing, so this is the term that stops the search "solving"
        a hard room by silencing a subwoofer.
        """
        return float(np.mean(np.var(self._sub_levels(contributions), axis=0)))

    def _sub_levels(self, contributions: np.ndarray) -> np.ndarray:
        return np.maximum(20.0 * np.log10(np.maximum(np.abs(contributions), 1e-15)), self.floor_db)

    def score(self, level: np.ndarray, contributions: np.ndarray | None = None) -> float:
        """``J`` for a ``(seat, frequency)`` level grid (and its per-sub contributions)."""
        error = self._centred(level) - self.aim_shape
        value = float(np.mean(error**2) + self.variance_weight * np.mean(np.var(level, axis=0)))
        if contributions is not None:
            value += self.balance_weight * self.imbalance_db2(contributions)
        return value

    def _centred(self, level: np.ndarray) -> np.ndarray:
        """``level`` with each seat's own in-band mean removed."""
        return level - level.mean(axis=-1, keepdims=True)

    def mean_deficit_db(self, level: np.ndarray) -> float:
        """How far the realised level sits below the ceiling, dB (negative = below)."""
        return float(np.mean(self.aim - level))

    def parts(self, level: np.ndarray) -> tuple[float, float]:
        """The two scored terms as RMS dB: ``(shape error, seat-to-seat spread)``."""
        error = self._centred(level) - self.aim_shape
        return (
            float(np.sqrt(np.mean(error**2))),
            float(np.sqrt(np.mean(np.var(level, axis=0)))),
        )

    def table(
        self,
        fixed: np.ndarray,
        free: np.ndarray,
        gains_db: np.ndarray,
        delays_ms: np.ndarray,
        *,
        fixed_levels: np.ndarray | None = None,
        free_levels: np.ndarray | None = None,
    ) -> np.ndarray:
        """``J`` over a ``(gain, delay)`` candidate grid for one free subwoofer.

        ``fixed`` is everything the other subwoofers already contribute, ``free`` the
        response of the sub being searched (their dB levels come along in
        ``fixed_levels``/``free_levels`` for the imbalance term).  Vectorised over the whole
        grid in one go, which is why a full +/-20 ms x +/-12 dB coarse pass costs milliseconds.
        """
        weights = _weights(gains_db, delays_ms, self.grid, outer=True)  # (i, j, f)
        summed = fixed[None, None, :, :] + weights[:, :, None, :] * free[None, None, :, :]
        level = np.maximum(20.0 * np.log10(np.maximum(np.abs(summed), 1e-15)), self.floor_db)
        error = level - level.mean(axis=-1, keepdims=True) - self.aim_shape[None, None, :, :]
        variance = np.var(level, axis=2)
        value = np.mean(error**2, axis=(2, 3)) + self.variance_weight * np.mean(variance, axis=2)
        if self.balance_weight and fixed_levels is not None and free_levels is not None:
            raised = np.maximum(
                free_levels[None] + np.asarray(gains_db, float)[:, None, None], self.floor_db
            )
            others = np.repeat(fixed_levels[None], gains_db.size, axis=0)
            every = np.concatenate([others, raised[:, None]], axis=1)  # (i, sub, seat, freq)
            value = value + self.balance_weight * np.var(every, axis=1).mean(axis=(1, 2))[:, None]
        return value


def _weights(
    gains_db: Drives,
    delays_ms: Drives,
    grid: np.ndarray,
    *,
    outer: bool = False,
) -> np.ndarray:
    """``10**(g/20) * exp(-j 2 pi f d)`` for a list of gains and delays.

    ``outer=False`` pairs the lists element by element (one candidate per row); ``outer=True``
    crosses them into a ``(gain, delay)`` candidate grid.
    """
    gains = np.asarray(gains_db, dtype=float)
    delays = np.asarray(delays_ms, dtype=float) * 1e-3
    if outer:
        magnitude = 10.0 ** (gains[:, None, None] / 20.0)
        phase = np.exp(-2j * np.pi * np.outer(delays, grid))  # (j, f)
        return magnitude * phase[None, :, :]
    magnitude = 10.0 ** (gains[:, None] / 20.0)
    return magnitude * np.exp(-2j * np.pi * delays[:, None] * grid[None, :])


# =====================================================================================
# the search
# =====================================================================================


@dataclass(frozen=True)
class SearchCost:
    """What the search spent, because a free number is an unbounded one."""

    #: Candidate ``(gain, delay)`` points scored.
    evaluations: int
    #: Refinement passes run (the coarse pass counts as one).
    passes: int
    #: Coordinate sweeps over the free subwoofers.
    sweeps: int
    #: ``(gain points, delay points)`` of the coarse pass.
    coarse_grid: tuple[int, int]
    #: Frequencies the objective is scored at.
    band_points: int
    #: Listening positions and subwoofers in the stack.
    positions: int
    subwoofers: int
    #: Wall-clock milliseconds, measured with the caller's timer.
    time_ms: float
    #: The step the finest refinement reached.
    final_delay_step_ms: float
    final_gain_step_db: float

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "evaluations": self.evaluations,
            "passes": self.passes,
            "sweeps": self.sweeps,
            "coarse_grid": [self.coarse_grid[0], self.coarse_grid[1]],
            "band_points": self.band_points,
            "positions": self.positions,
            "subwoofers": self.subwoofers,
            "time_ms": round(self.time_ms, 3),
            "final_delay_step_ms": self.final_delay_step_ms,
            "final_gain_step_db": self.final_gain_step_db,
        }

    def summary(self) -> str:
        return (
            f"{self.evaluations} candidates over {self.passes} passes "
            f"(coarse {self.coarse_grid[0]}x{self.coarse_grid[1]}, "
            f"{self.positions} seats, {self.band_points} points) in {self.time_ms:.1f} ms"
        )


def _axis(center: float, step: float, span: float, bound: float) -> np.ndarray:
    """Values from ``center`` out to +/-``span`` (clamped to +/-``bound``) at ``step``.

    Anchored on ``center`` rather than on zero, so every refinement pass is a symmetric
    stencil around the incumbent and the same inputs always walk the same points.
    """
    step = max(float(step), 1e-9)
    low = max(-float(bound), center - span)
    high = min(float(bound), center + span)
    low_count = int(math.floor((center - low) / step + 1e-9))
    high_count = int(math.floor((high - center) / step + 1e-9))
    return center + step * np.arange(-low_count, high_count + 1)


def _search(
    objective: _Objective,
    options: SearchOptions,
    *,
    reference: int,
    timer: Any = time.perf_counter,
) -> tuple[np.ndarray, np.ndarray, SearchCost]:
    """Coordinate/grid search for one subwoofer's relative gain and delay.

    Each pass scores a full 2-D ``(gain, delay)`` grid per free subwoofer while the others
    are held at the incumbent: the first pass spans the whole bound at the coarse step, and
    every later pass shrinks to one coarse step around the incumbent with the step divided
    by :attr:`SearchOptions.refine_divisions`.  For two subwoofers that is one exact 2-D
    search plus its refinements; for three or more it is coordinate descent, swept
    :attr:`~SearchOptions.coordinate_sweeps` times.  The schedule and its cost are
    ``docs/optimizer-multisub.md`` §3.
    """
    started = timer()
    count = objective.stack.shape[0]
    free = [index for index in range(count) if index != reference]
    gains = np.zeros(count)
    delays = np.zeros(count)
    # One seat cannot score a variance, so the gain axis has nothing to lean on: the search
    # says so and solves the delay only instead of inventing a balance.
    search_gain = objective.stack.shape[1] >= 2
    coarse_delay = float(options.coarse_delay_step_ms)
    coarse_gain = float(options.coarse_gain_step_db)
    sweeps = int(options.coordinate_sweeps) if len(free) > 1 else 1
    evaluations = 0
    passes = 0
    coarse_shape = (0, 0)
    for sweep in range(sweeps):
        step_delay, step_gain = coarse_delay, coarse_gain
        for refinement in range(int(options.refine_passes) + 1):
            if refinement:
                passes += 1
            if refinement == 0:
                span_delay, span_gain = (
                    (float(options.delay_bound_ms), float(options.gain_bound_db))
                    if sweep == 0
                    else (3.0 * coarse_delay, 3.0 * coarse_gain)
                )
            else:
                step_delay /= float(options.refine_divisions)
                step_gain /= float(options.refine_divisions)
                span_delay, span_gain = step_delay, step_gain
            levels = objective.sub_levels + gains[:, None, None]
            for index in free:
                contributions = objective.contributions(gains, delays)
                fixed = contributions.sum(axis=0) - contributions[index]
                gain_axis = (
                    _axis(gains[index], step_gain, span_gain, options.gain_bound_db)
                    if search_gain
                    else np.array([gains[index]])
                )
                delay_axis = _axis(delays[index], step_delay, span_delay, options.delay_bound_ms)
                table = objective.table(
                    fixed,
                    objective.stack[index],
                    gain_axis,
                    delay_axis,
                    fixed_levels=np.delete(levels, index, axis=0),
                    free_levels=objective.sub_levels[index],
                )
                evaluations += int(table.size)
                if refinement == 0 and sweep == 0:
                    coarse_shape = (gain_axis.size, delay_axis.size)
                best = int(np.argmin(table))  # first minimum wins: deterministic by rule
                row, column = np.unravel_index(best, table.shape)
                gains[index] = gain_axis[row]
                delays[index] = delay_axis[column]
    cost = SearchCost(
        evaluations=evaluations,
        passes=passes,
        sweeps=sweeps,
        coarse_grid=coarse_shape,
        band_points=int(objective.grid.size),
        positions=int(objective.stack.shape[1]),
        subwoofers=count,
        time_ms=(timer() - started) * 1e3,
        final_delay_step_ms=step_delay,
        final_gain_step_db=step_gain,
    )
    return gains, delays, cost


# =====================================================================================
# the head-room rule and the joint PEQ
# =====================================================================================


@dataclass(frozen=True)
class HeadroomRule:
    """What the merged pair's PEQ is allowed to do (``docs/optimizer-multisub.md`` §4).

    The recorded export is three sections per sub output, every one of them a cut exactly
    6.0 dB deep (``expected.mso.peq_cut_depth_db``, ``expected.peq.sub_active_sections``)
    and nothing in the cascade boosts.  A section capped at 6 dB is the floor on PEQ size
    that keeps the subs' head-room: a 12 dB cut is a 12 dB smaller signal, and three of
    them stacked is the difference between playing a 30 Hz note and limiting on it.
    """

    #: Deepest cut one section may apply (the recorded 6.0 dB "floor" on section size).
    section_cut_db: float = MSO_SECTION_CUT_DB
    #: Sections the merged pair may spend (the reference rig spent three per sub output).
    sections: int = MSO_SECTIONS_PER_SUB
    #: Boost spends head-room; the recorded rule never boosts.
    allow_boost: bool = False
    #: A section worth less than this at its own centre is not worth a slot.
    min_section_db: float = 0.5
    #: Summed cut the merged pair may spend; the default is ``sections x section_cut_db``.
    max_total_cut_db: float = 3 * MSO_SECTION_CUT_DB
    #: Stop once the merged curve is this close to the aim.
    tolerance_db: float = 1.0
    #: Cap on one section's Q, as the PEQ fitter's own policy does.
    max_q: float = 6.0

    def __post_init__(self) -> None:
        if float(self.section_cut_db) <= 0.0:
            raise PlanningError("section_cut_db must be above 0 dB")
        if int(self.sections) < 0:
            raise PlanningError("sections must not be negative")
        if float(self.min_section_db) < 0.0:
            raise PlanningError("min_section_db must not be negative")
        if float(self.max_total_cut_db) <= 0.0:
            raise PlanningError("max_total_cut_db must be above 0 dB")

    @classmethod
    def recorded(cls) -> HeadroomRule:
        """The vendored rig's rule, spelled out from ``tests/fixtures/expected.json``."""
        return cls(
            section_cut_db=MSO_SECTION_CUT_DB,
            sections=MSO_SECTIONS_PER_SUB,
            allow_boost=False,
            max_total_cut_db=MSO_SECTIONS_PER_SUB * MSO_SECTION_CUT_DB,
        )

    def to_peq_limits(self, band_hz: tuple[float, float], *, sample_rate_hz: int | None = None):
        """The :class:`~minirew.optimizer.peq.PeqLimits` this rule means to the fitter."""
        return PeqLimits.default(
            "subwoofer",
            band_hz=band_hz,
            max_filters=int(self.sections),
            min_gain_db=-abs(float(self.section_cut_db)),
            max_gain_db=abs(float(self.section_cut_db)) if self.allow_boost else 12.0,
            cut_only=not self.allow_boost,
            max_total_cut_db=float(self.max_total_cut_db),
            max_total_gain_db=float(self.max_total_cut_db) if self.allow_boost else 18.0,
            tolerance_db=float(self.tolerance_db),
            max_q=float(self.max_q),
            sample_rate_hz=int(sample_rate_hz or DEFAULT_SAMPLE_RATE_HZ),
        )

    def to_fit_options(self) -> FitOptions:
        """Fit options: the rule's floor on section size, and no smoothing surprises."""
        return FitOptions(
            min_filter_gain_db=float(self.min_section_db),
            boost_penalty=0.0 if not self.allow_boost else 0.05,
        )

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "section_cut_db": self.section_cut_db,
            "sections": self.sections,
            "allow_boost": self.allow_boost,
            "min_section_db": self.min_section_db,
            "max_total_cut_db": self.max_total_cut_db,
            "tolerance_db": self.tolerance_db,
        }


# =====================================================================================
# the answer
# =====================================================================================


@dataclass(frozen=True)
class SubSetting:
    """What one subwoofer's output has to do: a relative gain and a relative delay.

    Both are *relative to the reference sub*, and the gains are given in the head-room
    form: the largest is 0 dB and every other sub is a cut
    (``docs/optimizer-multisub.md`` §5.1).  The common-mode level the
    normalisation took out is :attr:`SubConsolidation.pair_trim_db`, not a per-sub figure,
    because it is one trim on the merged pair rather than a sub-to-sub decision.
    """

    sub: str
    #: Relative gain in dB (0 dB for the loudest-needed sub, negative for the others).
    gain_db: float
    #: Relative delay in milliseconds (0 ms on the reference sub).
    delay_ms: float
    #: :attr:`delay_ms` rounded to whole samples, which is all a Flex HT can store.
    delay_samples: int
    #: Whether this is the sub everything else is measured against.
    is_reference: bool = False

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "sub": self.sub,
            "gain_db": round(self.gain_db, 3),
            "delay_ms": round(self.delay_ms, 4),
            "delay_samples": self.delay_samples,
            "reference": self.is_reference,
        }

    def summary(self) -> str:
        return (
            f"{self.sub}: {self.gain_db:+.2f} dB, {self.delay_ms:+.4f} ms "
            f"({self.delay_samples} samples)" + ("  [reference]" if self.is_reference else "")
        )


@dataclass(frozen=True)
class ConsolidationMetrics:
    """What the consolidation achieved, in the units a report and a diff want."""

    #: Band the objective was scored over.
    band_hz: tuple[float, float]
    #: J as measured (every sub at 0 dB / 0 ms) and as solved, in dB^2.
    objective_before_db2: float
    objective_after_db2: float
    #: RMS level error against the coherent ceiling, before and after, dB.
    level_error_before_db: float
    level_error_after_db: float
    #: RMS seat-to-seat spread, before and after, dB.
    spread_before_db: float
    spread_after_db: float
    #: Mean magnitude-squared coherence of the merged pair across the seats (None for one seat).
    mean_coherence: float | None
    #: Listening positions and frequencies the numbers are averages over.
    positions: int
    band_points: int

    @property
    def improvement_db2(self) -> float:
        """How much of the objective the answer removed (dB^2, positive is good)."""
        return self.objective_before_db2 - self.objective_after_db2

    @property
    def spread_reduction_db(self) -> float:
        """How much more even the pair is across the seats now, dB."""
        return self.spread_before_db - self.spread_after_db

    def to_json_dict(self) -> dict[str, Any]:
        from dataclasses import asdict

        out = asdict(self)
        out["band_hz"] = [self.band_hz[0], self.band_hz[1]]
        out["improvement_db2"] = self.improvement_db2
        out["spread_reduction_db"] = self.spread_reduction_db
        return out


@dataclass(frozen=True)
class SubConsolidation:
    """The solved pair: the settings, the merged response they produce, and the joint PEQ."""

    #: ``minirew-multisub/1`` - the tag a plan JSON is stamped with.
    schema: str = PLAN_SCHEMA
    #: The subwoofers, in the order the settings are reported in.
    subs: tuple[str, ...] = ()
    #: The sub the gains and delays are relative to.
    reference: str = ""
    positions: tuple[str, ...] = ()
    band_hz: tuple[float, float] = DEFAULT_BAND_HZ
    #: Per-sub gain and delay, no-boost form (see :class:`SubSetting`).
    settings: tuple[SubSetting, ...] = ()
    #: Common-mode level the no-boost normalisation took back out, dB (>= 0).
    gain_shift_db: float = 0.0
    #: Extra gain the merged pair needs to sit on the aim, dB (negative = too loud).
    pair_trim_db: float = 0.0
    #: The spatial average of the merged pair after the settings are applied.
    combined: TransferFunction | None = None
    #: The merged pair at each listening position.
    per_position: dict[str, TransferFunction] = field(default_factory=dict)
    #: Per-frequency coherence of the merged pair across the seats.
    coherence: np.ndarray | None = None
    #: Per-frequency seat-to-seat spread of the merged pair, dB.
    spread_db: np.ndarray | None = None
    metrics: ConsolidationMetrics | None = None
    cost: SearchCost | None = None
    options: SearchOptions = SearchOptions()
    headroom: HeadroomRule | None = None
    #: The joint PEQ of the merged pair (``None`` when it was not asked for).
    peq: PeqPlan | None = None
    #: Every decision and caveat, in plain English (``docs/optimizer-multisub.md`` §6).
    notes: tuple[str, ...] = ()

    # -- the two figures everything else is quoted against ---------------------

    def setting(self, sub: str) -> SubSetting:
        """One subwoofer's setting by name."""
        for item in self.settings:
            if item.sub == str(sub):
                return item
        raise PlanningError(f"{sub!r} is not one of {', '.join(self.subs)}")

    @property
    def relative_gain_db(self) -> float | None:
        """Second sub minus first sub, dB (``None`` for anything but a pair)."""
        if len(self.settings) != 2:
            return None
        return self.settings[1].gain_db - self.settings[0].gain_db

    @property
    def relative_delay_ms(self) -> float | None:
        """Second sub minus first sub, ms (``None`` for anything but a pair)."""
        if len(self.settings) != 2:
            return None
        return self.settings[1].delay_ms - self.settings[0].delay_ms

    def gains_as_cuts_db(self) -> dict[str, float]:
        """The settings as the reference rig spells them: relative cuts, largest at 0 dB."""
        return {item.sub: round(item.gain_db, 2) for item in self.settings}

    def to_sub_merge(self, front: str | None = None, rear: str | None = None):
        """The answer as :class:`minirew.delay.SubMerge`, ready for the delay plan.

        ``relative_delay_ms`` is what the delay module adds to the rear output on top of
        the front one, so the pair keeps the relative timing this module solved for and
        the pair's absolute offset stays the time-alignment step's decision
        (``docs/optimizer-multisub.md`` §5.3).
        """
        from ..delay import SubMerge

        names = list(self.subs)
        defaults = [
            "SubFront" if "SubFront" in names else names[0],
            "SubBack" if "SubBack" in names else names[-1],
        ]
        front_name = str(front or defaults[0])
        rear_name = str(rear or (defaults[1] if defaults[1] != defaults[0] else names[-1]))
        return SubMerge(
            front=front_name,
            rear=rear_name,
            relative_delay_ms=self.setting(rear_name).delay_ms - self.setting(front_name).delay_ms,
        )

    # -- reporting ------------------------------------------------------------

    def summary(self) -> str:
        rows = [
            [
                item.sub,
                f"{item.gain_db:+.2f}",
                f"{item.delay_ms:+.4f}",
                str(item.delay_samples),
                "reference" if item.is_reference else "",
            ]
            for item in self.settings
        ]
        table = format_table(
            ["sub", "gain dB", "delay ms", "samples", "note"], rows, align="<<>><<"
        )
        metrics = self.metrics
        headline = (
            f"merged sub ({len(self.subs)} subs, {len(self.positions)} seats, "
            f"{self.band_hz[0]:.0f}-{self.band_hz[1]:.0f} Hz)"
        )
        if metrics is not None:
            coherence = "n/a" if metrics.mean_coherence is None else f"{metrics.mean_coherence:.2f}"
            headline += (
                f"\nJ {metrics.objective_before_db2:.2f} -> {metrics.objective_after_db2:.2f} dB^2"
                f" | level error {metrics.level_error_before_db:.2f} -> "
                f"{metrics.level_error_after_db:.2f} dB"
                f" | spread {metrics.spread_before_db:.2f} -> {metrics.spread_after_db:.2f} dB"
                f" | coherence {coherence}"
                f"\npair trim {self.pair_trim_db:+.2f} dB"
            )
        if self.cost is not None:
            headline += f"\ncost: {self.cost.summary()}"
        if self.peq is not None:
            plan = self.peq
            headline += (
                f"\nPEQ: {len(plan.filters)} sections, {plan.metrics.total_cut_db:.1f} dB of cut, "
                f"{plan.metrics.rms_before_db:.2f} -> {plan.metrics.rms_after_db:.2f} dB RMS"
                f", trim hint {plan.metrics.trim_hint_db:+.2f} dB"
            )
        return f"{headline}\n{table}"

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "subs": list(self.subs),
            "reference": self.reference,
            "positions": list(self.positions),
            "band_hz": [self.band_hz[0], self.band_hz[1]],
            "settings": [item.to_json_dict() for item in self.settings],
            "relative_gain_db": None
            if self.relative_gain_db is None
            else round(self.relative_gain_db, 3),
            "relative_delay_ms": (
                None if self.relative_delay_ms is None else round(self.relative_delay_ms, 4)
            ),
            "gain_shift_db": round(self.gain_shift_db, 3),
            "pair_trim_db": round(self.pair_trim_db, 3),
            "combined": None if self.combined is None else self.combined.summary(),
            "mean_coherence": None if self.metrics is None else self.metrics.mean_coherence,
            "metrics": None if self.metrics is None else self.metrics.to_json_dict(),
            "cost": None if self.cost is None else self.cost.to_json_dict(),
            "options": self.options.to_json_dict(),
            "headroom": None if self.headroom is None else self.headroom.to_json_dict(),
            "peq": None if self.peq is None else self.peq.to_json_dict(),
            "notes": list(self.notes),
        }


# =====================================================================================
# the entry point
# =====================================================================================


def consolidate_subs(
    measurements: Iterable[Any],
    *,
    target: Any = None,
    reference: str | None = None,
    options: SearchOptions | None = None,
    band_hz: tuple[float, float] | None = None,
    variance_weight: float | None = None,
    headroom: HeadroomRule | None = None,
    with_peq: bool = True,
    merge_method: str = "complex",
    timer: Any = time.perf_counter,
) -> SubConsolidation:
    """Solve a sub pair (or trio) for relative gain + delay, then EQ it as one sub.

    ``measurements`` is anything :meth:`SubMeasurement.parse` accepts - a
    :class:`SubMeasurement`, a mapping with ``sub``/``position``/``response``, or a plain
    ``(sub, position, complex samples, freqs)`` sequence - and every subwoofer has to have
    been measured at every position.  ``target`` is an optional *shaping* (a
    :class:`~minirew.target.TargetCurve`, an array on the search grid, or a level): its
    in-band mean is removed, so it shapes the answer and never sets its level.

    The reference sub defaults to the loudest measured one, which is the sub the relative
    figures are quoted against; pass ``reference=`` to pin another.
    """
    opts = options or SearchOptions()
    if band_hz is not None:
        opts = replace(opts, band_hz=(float(band_hz[0]), float(band_hz[1])))
    if variance_weight is not None:
        opts = replace(opts, variance_weight=float(variance_weight))
    if target is not None:
        opts = replace(opts, target=target)

    array = SubArray.from_measurements(
        measurements, band_hz=opts.band_hz, points_per_octave=opts.points_per_octave
    )
    objective = _Objective.build(
        array.stack,
        array.grid,
        target=opts.target,
        variance_weight=opts.variance_weight,
        balance_weight=opts.balance_weight,
        null_floor_db=opts.null_floor_db,
    )
    notes: list[str] = []

    loudness = np.abs(array.stack).mean(axis=(1, 2))
    if reference is None:
        ref_index = int(np.argmax(loudness))
        notes.append(
            f"{array.subs[ref_index]} is the loudest measured sub, so it is the 0 dB / 0 ms "
            "reference; every other figure is relative to it"
        )
    else:
        if str(reference) not in array.subs:
            raise PlanningError(
                f"reference {reference!r} is not one of the measured subs: {', '.join(array.subs)}"
            )
        ref_index = array.index_of[str(reference)]
    if len(array.positions) < 2:
        notes.append(
            "one listening position: the seat-to-seat term is inert, so the search solved the "
            "relative delay only and left the relative gain at 0 dB - measure at two seats or "
            "more to get a balance"
        )

    gains, delays, cost = _search(objective, opts, reference=ref_index, timer=timer)

    flat = np.zeros(len(array.subs))
    level_before = objective.level(flat, flat)
    level_after = objective.level(gains, delays)
    contributions = objective.contributions(gains, delays)
    error_before, spread_before = objective.parts(level_before)
    error_after, spread_after = objective.parts(level_after)
    # The normalisation the recorded rig uses: MSO never boosts, so a solution that raises
    # one subwoofer is re-stated as cutting the others, and what is left over is a trim on
    # the pair (``docs/optimizer-multisub.md`` §5.2).
    shift = float(np.max(gains))
    if shift > 1e-9:
        notes.append(
            f"the sum wanted {shift:+.2f} dB of boost on {array.subs[int(np.argmax(gains))]}, "
            f"which is not free: it is stated as a cut on the others and a {shift:+.2f} dB "
            "trim on the merged pair"
        )
    # An answer that landed on the edge of the box is the search telling you the box is
    # too small, which is worth saying out loud: a sub pair 25 ms apart is not exotic.
    saturated = [
        f"{array.subs[i]}: delay {delays[i]:+.2f} ms"
        for i in range(len(array.subs))
        if abs(float(delays[i])) >= float(opts.delay_bound_ms) - 1e-9
    ] + [
        f"{array.subs[i]}: gain {gains[i]:+.2f} dB"
        for i in range(len(array.subs))
        if abs(float(gains[i])) >= float(opts.gain_bound_db) - 1e-9
    ]
    if saturated:
        notes.append(
            "the answer sits on the edge of the search box ("
            + "; ".join(saturated)
            + f"), so the bound (delay +/-{opts.delay_bound_ms:g} ms, gain "
            f"+/-{opts.gain_bound_db:g} dB) is what decided it: widen it before trusting this"
        )
    pair_trim = objective.mean_deficit_db(level_after) + shift
    settings = tuple(
        SubSetting(
            sub=name,
            gain_db=float(gains[i] - shift),
            delay_ms=float(delays[i]),
            delay_samples=int(round(float(delays[i]) * 1e-3 * opts.sample_rate_hz)),
            is_reference=i == ref_index,
        )
        for i, name in enumerate(array.subs)
    )

    summed = contributions.sum(axis=0)
    per_position = {
        position: transfer_from_spectrum(array.grid, summed[j], samplerate=opts.sample_rate_hz)
        for j, position in enumerate(array.positions)
    }
    responses = list(per_position.values())
    merged = average_responses(
        responses,
        freqs=array.grid,
        method=merge_method,
        meta={"channel": "Sub (merged)", "merged": len(responses), "method": merge_method},
    )
    merged_coherence = coherence(responses, array.grid) if len(responses) > 1 else None
    merged_spread = magnitude_spread_db(responses, array.grid) if len(responses) > 1 else None
    mean_coherence = None if merged_coherence is None else float(np.mean(merged_coherence))
    if mean_coherence is not None and mean_coherence < 0.5:
        notes.append(
            f"the merged pair is only {mean_coherence:.2f} coherent across the seats: the "
            "seats disagree more than the subwoofers agree, so add seats or move the pair "
            "before trusting the balance"
        )

    metrics = ConsolidationMetrics(
        band_hz=opts.band_hz,
        objective_before_db2=objective.score(level_before, objective.contributions(flat, flat)),
        objective_after_db2=objective.score(level_after, contributions),
        level_error_before_db=error_before,
        level_error_after_db=error_after,
        spread_before_db=spread_before,
        spread_after_db=spread_after,
        mean_coherence=mean_coherence,
        positions=len(array.positions),
        band_points=int(array.grid.size),
    )

    rule = headroom if headroom is not None else HeadroomRule.recorded()
    plan: PeqPlan | None = None
    if with_peq:
        # What the EQ is fitted against: the *shape* the user asked for, anchored at the
        # level the merged pair actually delivers.  The ceiling the search aimed at is not
        # used here on purpose - it is above what any pair can reach in a reflective room,
        # and a cut-only EQ fitted against a curve it can never reach would do nothing at
        # all.  The pair's level is a trim, so the anchor is a level, not a filter
        # (``docs/optimizer-multisub.md`` §4.2).
        shape = _shape_on_grid(opts.target, array.grid)
        merged_level = 10.0 * np.log10(
            np.maximum(np.abs(contributions.sum(axis=0)) ** 2, 1e-30).mean(axis=0)
        )
        anchor = float(np.mean(merged_level))
        aim = anchor + shape
        plan = fit_peq(
            "Sub (merged)",
            merged,
            aim,
            channel_class="subwoofer",
            band_hz=opts.band_hz,
            limits=rule.to_peq_limits(opts.band_hz, sample_rate_hz=opts.sample_rate_hz),
            options=rule.to_fit_options(),
        )
        notes.extend(plan.notes)
        notes.append(
            f"joint PEQ: {len(plan.filters)} of {rule.sections} sections, "
            f"{plan.metrics.total_cut_db:.1f} dB of cut against a "
            f"{rule.section_cut_db:g} dB per-section cap"
            + (", within tolerance" if plan.metrics.within_tolerance else "")
        )

    return SubConsolidation(
        subs=array.subs,
        reference=array.subs[ref_index],
        positions=array.positions,
        band_hz=opts.band_hz,
        settings=settings,
        gain_shift_db=shift,
        pair_trim_db=pair_trim,
        combined=merged,
        per_position=per_position,
        coherence=merged_coherence,
        spread_db=merged_spread,
        metrics=metrics,
        cost=cost,
        options=opts,
        headroom=rule if with_peq else None,
        peq=plan,
        notes=tuple(notes),
    )


# =====================================================================================
# the reference synthetic room (what the tests and the benchmark measure themselves on)
# =====================================================================================


@dataclass(frozen=True)
class SyntheticSub:
    """One subwoofer of :func:`synthetic_sub_room`: where it is, how loud, how late."""

    name: str
    #: ``(x, y, z)`` in the room, metres.
    position_m: tuple[float, float, float]
    #: Relative acoustic output at 1 m, dB (a bigger cabinet or a hotter amp is positive).
    sensitivity_db: float = 0.0
    #: The sub's own low-frequency group delay, ms - what an alignment filter or a
    #: lower tuning costs, and the part of a real sub's timing a first-arrival rule misses.
    extra_delay_ms: float = 0.0


@dataclass(frozen=True)
class SyntheticRoom:
    """The synthetic room and the truth it was built with.

    :attr:`measurements` is what a user would hand :func:`consolidate_subs`;
    :attr:`truth_gain_db` / :attr:`truth_delay_ms` are the relative figures that make the
    subwoofers behave as one sub - balance their acoustic contributions and align their
    arrivals - computed from the geometry, not from the solver.
    """

    measurements: tuple[SubMeasurement, ...]
    #: ``(sub, position, frequency)`` complex responses, for callers that want the raw stack.
    stack: np.ndarray
    #: Frequencies of :attr:`stack`, Hz.
    freqs: np.ndarray
    subs: tuple[str, ...]
    positions: tuple[str, ...]
    #: Mean arrival time over the seats, ms, from the geometry alone (path length / c).
    path_delay_ms: dict[str, float]
    #: ... and including each sub's own :attr:`SyntheticSub.extra_delay_ms`.
    arrival_ms: dict[str, float]
    #: Relative gain that equalises each subwoofer's contribution, dB against the first one.
    truth_gain_db: dict[str, float]
    #: Relative delay that aligns the pair, ms of each sub against the first one.
    truth_delay_ms: dict[str, float]
    #: The reference the truths are quoted against (the first sub, alphabetically).
    reference: str

    def to_measurements(self) -> list[SubMeasurement]:
        return list(self.measurements)


def synthetic_sub_room(
    subs: Sequence[Any],
    seats: Sequence[Sequence[float]],
    *,
    band_hz: tuple[float, float] = DEFAULT_BAND_HZ,
    points_per_octave: float = 24.0,
    freqs: np.ndarray | None = None,
    room_size_m: tuple[float, float, float] | None = (7.0, 5.0, 2.6),
    spreading_db_per_m: float = 0.0,
    wall_loss_db: float = 6.0,
    reflections: bool = True,
    null_floor_db: float = DEFAULT_NULL_FLOOR_DB,
) -> SyntheticRoom:
    """A two-or-more-sub room with a *known* optimum, for tests and for the benchmark.

    The model is a direct path plus one bounce off each of the four walls, each with a
    spherical 20 dB/decade spreading loss (plus ``spreading_db_per_m`` of excess) and its
    delay from the speed of sound, so the
    seats disagree with each other the way a real listening area does.  It is deliberately
    not a modal solver: a modal room at 20-150 Hz makes *no* relative delay correct, which
    is true, unhelpful, and a poor fixture for a recovery test - see
    ``docs/optimizer-multisub.md`` §5.

    The truth the fixture knows is the physical one, and neither half of it comes from the
    solver: ``truth_delay_ms`` is minus each subwoofer's arrival difference against the
    reference (so the arrivals coincide), and ``truth_gain_db`` is the gain that puts every
    subwoofer's own contribution at the same level as every other's (so the pair carries
    the bass together instead of leaning on the nearer one).
    """
    items = [entry if isinstance(entry, SyntheticSub) else SyntheticSub(**entry) for entry in subs]
    if not items:
        raise PlanningError("synthetic_sub_room needs at least one subwoofer")
    names = sorted(item.name for item in items)
    if len(set(names)) != len(names):
        raise PlanningError("synthetic_sub_room needs distinct subwoofer names")
    if not seats:
        raise PlanningError("synthetic_sub_room needs at least one listening position")
    grid = np.asarray(
        freqs
        if freqs is not None
        else np.geomspace(
            band_hz[0],
            band_hz[1],
            max(8, int(math.log2(band_hz[1] / band_hz[0]) * points_per_octave) + 1),
        ),
        dtype=float,
    )
    seat_names = [f"seat-{index + 1}" for index in range(len(seats))]
    stack = np.empty((len(names), len(seats), grid.size), dtype=complex)
    by_name = {item.name: item for item in items}
    path_ms: dict[str, float] = {}
    for i, name in enumerate(names):
        sub = by_name[name]
        paths = []
        for j, seat in enumerate(seats):
            point = np.asarray(seat, dtype=float)
            h = _path_response(grid, sub.position_m, point, spreading_db_per_m)
            if reflections and room_size_m is not None:
                for image, loss in _wall_images(sub.position_m, room_size_m, wall_loss_db):
                    h = h + _path_response(
                        grid, image, point, spreading_db_per_m, extra_loss_db=loss
                    )
            stack[i, j] = h
            paths.append(
                float(np.linalg.norm(point - np.asarray(sub.position_m)) / SPEED_OF_SOUND_M_S * 1e3)
            )
        stack[i] *= 10.0 ** (sub.sensitivity_db / 20.0) * np.exp(
            -2j * np.pi * grid * (sub.extra_delay_ms * 1e-3)
        )
        path_ms[name] = float(np.mean(paths))
    arrival_ms = {name: path_ms[name] + by_name[name].extra_delay_ms for name in names}
    reference = names[0]
    # The balance the "one virtual sub" rule asks for: every subwoofer contributing at the
    # same level.  Mean over seats and band of each subwoofer's own level, floored exactly
    # the way the objective floors it, so this is the same quantity the search is scored on.
    floor = 20.0 * np.log10(max(float(np.abs(stack).max()), 1e-30)) - float(null_floor_db)
    own_level = np.maximum(20.0 * np.log10(np.maximum(np.abs(stack), 1e-15)), floor)
    share = float(np.mean(own_level))
    truth_gain_db = {name: share - float(np.mean(own_level[i])) for i, name in enumerate(names)}
    truth_delay_ms = {name: -(arrival_ms[name] - arrival_ms[reference]) for name in names}
    measurements = tuple(
        SubMeasurement(sub=names[i], position=seat_names[j], response=stack[i, j], freqs=grid)
        for i in range(len(names))
        for j in range(len(seats))
    )
    return SyntheticRoom(
        measurements=measurements,
        stack=stack,
        freqs=grid,
        subs=tuple(names),
        positions=tuple(seat_names),
        path_delay_ms=path_ms,
        arrival_ms=arrival_ms,
        truth_gain_db=truth_gain_db,
        truth_delay_ms=truth_delay_ms,
        reference=reference,
    )


def _path_response(
    grid: np.ndarray,
    source: tuple[float, float, float],
    seat: np.ndarray,
    spreading_db_per_m: float,
    *,
    extra_loss_db: float = 0.0,
) -> np.ndarray:
    """Spherical spreading (20 dB per decade of distance) plus an optional excess, and the
    delay the distance costs at :data:`SPEED_OF_SOUND_M_S`.
    """
    distance = float(np.linalg.norm(seat - np.asarray(source, dtype=float)))
    if distance <= 0.0:
        distance = 1e-3
    loss = 20.0 * math.log10(distance) + spreading_db_per_m * distance + extra_loss_db
    return (10.0 ** (-loss / 20.0)) * np.exp(-2j * np.pi * grid * (distance / SPEED_OF_SOUND_M_S))


def _wall_images(
    source: tuple[float, float, float], room_size_m: tuple[float, float, float], loss_db: float
) -> list[tuple[tuple[float, float, float], float]]:
    """First-order image sources in the four walls (floor and ceiling are not bounces here)."""
    lx, ly, _lz = (float(v) for v in room_size_m)
    x, y, z = (float(v) for v in source)
    return [
        ((-x, y, z), loss_db),
        ((2.0 * lx - x, y, z), loss_db),
        ((x, -y, z), loss_db),
        ((x, 2.0 * ly - y, z), loss_db),
    ]
