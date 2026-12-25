"""Closed-loop verification: put the plan in the path, measure again, and decide what next.

Everything before this module stops at a *prediction*.  :func:`minirew.optimizer.fit_peq`
says "these biquads take the curve to within X dB", and
:func:`minirew.report.plan_from_session` publishes that claim - but a prediction is not a
measurement, and the honest end of the pipeline is the room measured **with the EQ actually
in the path**.  This module is that step, and the loop around it:

1. **apply** - the plan's PEQ, trims and delays go into the device (or, in CI, into the
   simulated world: :func:`apply_plan_to_rooms` folds the emitted biquads into the fake
   room's paths exactly as the Flex HT would);
2. **re-measure** - the same sweep set, through :class:`ReMeasurer` callbacks (§5): the fake
   world, a real backend, or a directory the operator measured by hand after importing the
   plan;
3. **score** - the true before/after error against the target, on the 1/6-octave smoothed
   curve: in-band RMS, worst deviation per octave band, and the level offset an EQ cannot
   remove (:class:`ResidualError`, §2 and §3);
4. **decide** - accept, refine (one more optimiser pass seeded with the *measured post-EQ
   response*), or stop - including the stop that matters most: the residual is a null, i.e.
   non-minimum-phase, and no EQ you can legally write will fill it (§7);
5. **iterate** up to N passes inside a wall-clock budget, rolling back a pass that made the
   room worse (§8);
6. **report** - ``verification.json`` + ``verification.md`` + one before/after figure per
   channel, written next to the plan's own artefacts so the claim and the check live in the
   same directory (§9).

Two conventions do most of the work and both exist so that a number here means what the
reader thinks it means:

* **the aim is the target, not the target shifted to fit.** ``before`` and ``after`` are both
  scored against the plain target curve, so "the plan removed 6.1 dB of error" is the
  headline it looks like.  Each row also splits its residual into the part PEQ can act on
  (``shape_rms_db``, the curve with its in-band mean removed - the same quantity the fitter
  optimises) and the part only a trim can act on (``level_db``), because a channel that is
  flat and 8 dB quiet is not an EQ problem.
* **a refinement is an increment on what the device already holds.** Pass 2 is fitted on the
  post-EQ measurement, so its filters are what is *still* missing: composing means appending
  them to pass 1's biquads and adding its trim hint to pass 1's trim, inside the slots and
  the headroom the output has left.  That is what an operator does at the box, and it is what
  :func:`refine_plan` writes out as one ordinary plan.

The public surface is :func:`verify_session` (what ``minirew verify --session DIR`` calls),
:func:`verify_and_iterate` (the loop), :func:`verify_once` (one pass) and the pieces below
them, which are usable on their own - a caller with its own way of re-measuring can pass it
as ``remeasure=`` and get the same report.

.. code-block:: python

    from minirew.verify import FakeWorldReMeasurer, verify_session

    report = verify_session(
        "runs/run-2026-12-25T10-00-00",
        remeasure=FakeWorldReMeasurer(rig=rig, root="runs"),
        out="out/",
    )
    print(report.summary())

Sections, in file order: §1 options, §2 octave bands and :class:`ResidualError`, §3 the null
audit, §4 plan units and the curves they score, §5 re-measuring, §6 one pass, §7 the
decision, §8 the loop, §9 artefacts, §10 entry points.
"""

from __future__ import annotations

import json
import math
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

import numpy as np
from scipy.signal import find_peaks, peak_prominences, peak_widths

from .audio_io import PathSpec, SimulatedRoom
from .bassmgmt import CrossoverPolicy
from .config import AppConfig, load_config
from .errors import MinirewError, PlanningError
from .merge import merge_measurements
from .minidsp.config_write import WriteLimits
from .optimizer import fit_peq
from .optimizer.peq import CHANNEL_BANDS, PeqFilter, eq_curve_db, eq_response
from .plots import VERIFY_TRACES as _VERIFY_PANELS
from .plots import is_available as plots_available
from .plots import response_figure_svg
from .report import (
    ARTIFACT_NAMES,
    OptimizerPlan,
    decimate,
    plan_from_session,
    write_artifacts,
)
from .session import Job, MeasurementStore
from .transfer import normalize_smoothing, smooth_fractional_octave
from .util import format_table, iso_now

__all__ = [
    "DECISIONS",
    "VERDICTS",
    "VERIFICATION_SCHEMA",
    "BandDeviation",
    "ChannelVerification",
    "FakeWorldReMeasurer",
    "NullAudit",
    "NullDip",
    "PlanUnit",
    "ResidualError",
    "SessionReMeasurer",
    "VerificationPass",
    "VerificationReport",
    "VerifyOptions",
    "apply_plan_to_rooms",
    "audit_nulls",
    "closed_loop",
    "decide",
    "eq_impulse",
    "pass_key",
    "octave_bands",
    "read_verification",
    "refine_plan",
    "render_verification_html",
    "render_verification_markdown",
    "OCTAVE_BAND_CENTRES_HZ",
    "plan_row_response",
    "predicted_unit_curves",
    "residual_error",
    "verify_once",
    "verify_session",
    "write_verification",
]

#: Schema tag of ``verification.json`` (the same tag the plan store's own history uses).
VERIFICATION_SCHEMA = "minirew-plan-verification/1"

#: The default smoothing the score is read at - the band the plan is fitted on too.
DEFAULT_SMOOTHING = "1/6"
#: Default wall-clock budget for a whole loop, seconds.  One pass through a fake room is a
#: few seconds; this is the "stop the operator waiting" bound, not a tuning target.
DEFAULT_BUDGET_S = 120.0
#: Default ceiling on the number of plans the loop may produce (1 = plan only, no refinement).
DEFAULT_MAX_PASSES = 3
#: A pass that buys less than this is a plateau, not progress (dB of RMS error).
DEFAULT_MIN_GAIN_DB = 0.25
#: How far off the target level a channel may be and still count as "on level" (dB).
DEFAULT_LEVEL_TOLERANCE_DB = 3.0
#: A dip this far below the target is deep enough to be a candidate null (dB).
DEFAULT_NULL_MIN_DEPTH_DB = 6.0
#: A dip narrower than this many octaves is a notch, not a mode (see ``docs/optimizer-peq.md``).
MIN_NULL_WIDTH_OCT = 1.0 / 3.0
#: Share of the residual energy that unfillable dips must own for the verdict to be "nulls".
NULL_SHARE = 0.4
#: Multi-sub pairs are scored shape-only (``docs/optimizer-multisub.md`` §2).
PAIR_SCORE = "shape"

#: Why a loop stopped.  Every one of these is stated in the report, in words.
DECISION_ACCEPT = "accept"
DECISION_REFINE = "refine"
DECISION_STOP_NULLS = "stop-nulls"
DECISION_STOP_PLATEAU = "stop-plateau"
DECISION_STOP_ROLLED_BACK = "rolled-back"
DECISION_STOP_PASS_LIMIT = "stop-pass-limit"
DECISION_STOP_BUDGET = "stop-budget"
DECISION_STOP_NO_SLOTS = "stop-no-slots"
DECISION_STOP_NOT_MEASURED = "stop-not-measured"
DECISIONS: tuple[str, ...] = (
    DECISION_ACCEPT,
    DECISION_REFINE,
    DECISION_STOP_NULLS,
    DECISION_STOP_PLATEAU,
    DECISION_STOP_ROLLED_BACK,
    DECISION_STOP_PASS_LIMIT,
    DECISION_STOP_BUDGET,
    DECISION_STOP_NO_SLOTS,
    DECISION_STOP_NOT_MEASURED,
)
#: What a channel's residual amounts to.
VERDICT_IN_TOLERANCE = "in-tolerance"
VERDICT_RESIDUAL = "residual"
VERDICT_NULLS = "null-limited"
VERDICT_NOT_MEASURED = "not-measured"
VERDICTS: tuple[str, ...] = (
    VERDICT_IN_TOLERANCE,
    VERDICT_RESIDUAL,
    VERDICT_NULLS,
    VERDICT_NOT_MEASURED,
)
#: One-line explanation per decision, as the report states it.
DECISION_TEXT: dict[str, str] = {
    DECISION_ACCEPT: "every channel is inside the tolerance: the plan is verified",
    DECISION_REFINE: "the residual is equalisable and another pass has slots, budget and "
    "something to gain",
    DECISION_STOP_NULLS: "stopped: the residual is a null (non-minimum-phase), which no "
    "filter set can fill - only the plan's cuts around it",
    DECISION_STOP_PLATEAU: "stopped: the last pass bought less than the plateau threshold, "
    "so another would buy less still",
    DECISION_STOP_ROLLED_BACK: "rolled back: this pass measured worse than the one before "
    "it, so the better plan is the one written out",
    DECISION_STOP_PASS_LIMIT: "stopped at the pass limit",
    DECISION_STOP_BUDGET: "stopped: the loop ran out of its wall-clock budget",
    DECISION_STOP_NO_SLOTS: "stopped: every channel that is still off target has no PEQ "
    "slots left to spend",
    DECISION_STOP_NOT_MEASURED: "not verified: nothing re-measured, so the plan is a "
    "prediction and says so",
}

#: The octave-band centres a deviation is reported against (IEC 61260 preferred numbers).
OCTAVE_CENTRES_HZ: tuple[float, ...] = (
    16.0,
    20.0,
    25.0,
    31.5,
    40.0,
    50.0,
    63.0,
    80.0,
    100.0,
    125.0,
    160.0,
    200.0,
    250.0,
    315.0,
    400.0,
    500.0,
    630.0,
    800.0,
    1000.0,
    1250.0,
    1600.0,
    2000.0,
    2500.0,
    3150.0,
    4000.0,
    5000.0,
    6300.0,
    8000.0,
    10000.0,
    12500.0,
    16000.0,
    20000.0,
)


# =====================================================================================
# §1 options
# =====================================================================================


@dataclass(frozen=True)
class VerifyOptions:
    """What "good enough" means, and how hard the loop is allowed to work for it.

    Nothing here is a new user-facing setting: every default is either taken from the
    ``[optimizer]`` section the plan was fitted under (:attr:`tolerance_db` and the null
    rule, via :meth:`from_config`) or is a loop-control number a caller passes explicitly
    (``docs/adr/0003-scope-and-settings-budget.md`` Decision 3).

    The two tolerances split the way the residual does: :attr:`tolerance_db` is the 1/6-oct
    in-band RMS, :attr:`band_max_db` is the worst octave band, and a channel inside both is
    "as flat as this plan promises".  :attr:`level_tolerance_db` is the trim's contract and
    is reported rather than chased by PEQ.
    """

    #: Smoothing band the score is read at (the plan's own band by default).
    smoothing: str = DEFAULT_SMOOTHING
    #: How many plans the loop may produce, including the first (``1`` = verify, never refine).
    max_passes: int = DEFAULT_MAX_PASSES
    #: Wall-clock budget for the whole loop, seconds (re-measurement included).
    budget_s: float = DEFAULT_BUDGET_S
    #: Acceptance: in-band 1/6-oct RMS error, dB.  ``None`` = ``[optimizer] target_tolerance_db``.
    tolerance_db: float | None = None
    #: Acceptance: worst octave band's max deviation, dB.  ``None`` = :func:`default_band_max`.
    band_max_db: float | None = None
    #: How far a channel's in-band mean may sit off target and still be "on level".
    level_tolerance_db: float = DEFAULT_LEVEL_TOLERANCE_DB
    #: A pass that buys less than this (dB) is a plateau.
    min_gain_db: float = DEFAULT_MIN_GAIN_DB
    #: Dips shallower than this are not offered as nulls (they are ordinary error).
    null_min_depth_db: float = DEFAULT_NULL_MIN_DEPTH_DB
    #: Above this frequency a dip is a null wherever it sits (``[optimizer] null_max_hz``).
    null_max_hz: float = 300.0
    #: Deeper than this a dip is a null wherever it sits (``[optimizer] null_max_depth_db``).
    null_max_depth_db: float = 12.0
    #: Refine the level trim as well as the PEQ (add the pass's trim hint to the output gain).
    refine_level: bool = True
    #: The policy the plan was fitted under (``[optimizer] cut_only``): a dip that needs boost
    #: is a different verdict when the policy forbids spending headroom on it.
    cut_only: bool = True

    @classmethod
    def from_config(cls, config: AppConfig | Any | None = None, **overrides: Any) -> VerifyOptions:
        """The options a config implies: its ``[optimizer]`` tolerance and null rule, plus overrides."""
        options = cls()
        if config is not None:
            optimizer = getattr(config, "optimizer", None)
            if optimizer is not None:
                options = cls(
                    smoothing=DEFAULT_SMOOTHING,
                    max_passes=DEFAULT_MAX_PASSES,
                    budget_s=DEFAULT_BUDGET_S,
                    tolerance_db=float(optimizer.target_tolerance_db),
                    band_max_db=None,
                    level_tolerance_db=DEFAULT_LEVEL_TOLERANCE_DB,
                    min_gain_db=DEFAULT_MIN_GAIN_DB,
                    null_min_depth_db=DEFAULT_NULL_MIN_DEPTH_DB,
                    null_max_hz=float(optimizer.null_max_hz),
                    null_max_depth_db=float(optimizer.null_max_depth_db),
                    cut_only=bool(optimizer.cut_only),
                )
        unknown = set(overrides) - set(cls.__dataclass_fields__)
        if unknown:
            raise PlanningError(f"unknown verify options: {', '.join(sorted(unknown))}")
        return replace(options, **overrides) if overrides else options

    # -- resolved numbers ----------------------------------------------------

    @property
    def accept_rms_db(self) -> float:
        """The accepted in-band RMS error, dB (the config's tolerance unless overridden)."""
        return 1.5 if self.tolerance_db is None else float(self.tolerance_db)

    @property
    def accept_band_max_db(self) -> float:
        """The accepted worst-octave-band deviation, dB.

        Four times the RMS tolerance, and stated rather than guessed: an octave band that is
        6 dB off while the RMS says 1.5 is a narrow problem the RMS has averaged away, and
        that is exactly the case a listener hears as "the EQ did nothing there".
        """
        return self.accept_rms_db * 4.0 if self.band_max_db is None else float(self.band_max_db)

    def within(self, error: ResidualError, *, level_db: float | None = None) -> bool:
        """Is one measured error inside every acceptance bound that applies to it?

        Shape numbers only, plus the delivered-level error from the SPL frame: a measured
        curve and a target curve do not share a level reference - the curve is in the
        capture's frame, the curve is the shape the trims are trying to hit - so a raw
        comparison of the two would be a difference of units dressed up as an error.
        """
        level = abs(level_db) if level_db is not None else abs(error.level_db)
        return (
            error.shape_rms_db <= self.accept_rms_db + 1e-9
            and error.worst_shape_band_max_db <= self.accept_band_max_db + 1e-9
            and level <= self.level_tolerance_db + 1e-9
        )

    def to_json_dict(self) -> dict[str, Any]:
        out = asdict(self)
        out["accept_rms_db"] = self.accept_rms_db
        out["accept_band_max_db"] = self.accept_band_max_db
        return out


# =====================================================================================
# §2 the score: 1/6-octave RMS and max deviation per octave band
# =====================================================================================


@dataclass(frozen=True)
class BandDeviation:
    """One octave band's share of a channel's residual.

    ``max_db`` is the ticket's "max deviation per octave band" - the number a tolerance is
    written against - while ``mean_db`` says which way the band is off (a band that is
    uniformly 3 dB low is a level or crossover problem, not a PEQ problem) and ``rms_db``
    says how much of the channel's total error this band owns.
    """

    centre_hz: float
    low_hz: float
    high_hz: float
    n_points: int
    mean_db: float
    rms_db: float
    max_db: float
    #: The same max, measured with the band's own mean removed (the PEQ's share).
    shape_max_db: float
    shape_rms_db: float

    @property
    def width_oct(self) -> float:
        return math.log2(self.high_hz / self.low_hz) if self.low_hz > 0 else 1.0

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "centre_hz": round(self.centre_hz, 3),
            "band_hz": [round(self.low_hz, 3), round(self.high_hz, 3)],
            "n_points": self.n_points,
            "mean_db": round(self.mean_db, 3),
            "rms_db": round(self.rms_db, 3),
            "max_db": round(self.max_db, 3),
            "shape_max_db": round(self.shape_max_db, 3),
            "shape_rms_db": round(self.shape_rms_db, 3),
        }


@dataclass(frozen=True)
class ResidualError:
    """How far one measured curve is from the target, in the units the decision needs.

    Two views of the same residual, because they answer different questions:

    * the **raw** one (``rms_db``, ``peak_db``, ``level_db``, ``bands``) is the error against
      the target as measured - what an operator hears, level and all;
    * the **shape** one (``shape_rms_db``, ``shape_peak_db``, ``shape_level_db``) has the
      in-band mean taken out first, which is exactly what an output trim can put right, and
      is therefore the quantity PEQ is judged on.  It is also what
      :meth:`minirew.optimizer.peq.FitMetrics` reports, so a verification number and a plan
      number can be put in the same table honestly.
    """

    band_hz: tuple[float, float]
    smoothing: str | None
    n_points: int
    rms_db: float
    peak_db: float
    peak_hz: float
    #: In-band mean of the residual: the level a trim owes, dB (positive = too loud).
    level_db: float
    shape_rms_db: float
    shape_peak_db: float
    #: The in-band mean removed from the shape view is ``level_db`` by construction; kept
    #: next to it so a caller that only reads shape numbers can still see the level.
    shape_level_db: float
    bands: tuple[BandDeviation, ...] = ()

    @property
    def worst_band(self) -> BandDeviation | None:
        return max(self.bands, key=lambda band: band.max_db, default=None)

    @property
    def worst_band_max_db(self) -> float:
        band = self.worst_band
        return 0.0 if band is None else band.max_db

    @property
    def worst_shape_band_max_db(self) -> float:
        if not self.bands:
            return 0.0
        return max(band.shape_max_db for band in self.bands)

    def improvement_db(self, other: ResidualError, *, shape_only: bool = True) -> float:
        """How much error ``other`` has removed from this one (dB, positive is better)."""
        mine = self.shape_rms_db if shape_only else self.rms_db
        theirs = other.shape_rms_db if shape_only else other.rms_db
        return mine - theirs

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "band_hz": [round(self.band_hz[0], 3), round(self.band_hz[1], 3)],
            "smoothing": self.smoothing,
            "n_points": self.n_points,
            "rms_db": round(self.rms_db, 3),
            "peak_db": round(self.peak_db, 3),
            "peak_hz": round(self.peak_hz, 3),
            "level_db": round(self.level_db, 3),
            "shape_rms_db": round(self.shape_rms_db, 3),
            "shape_peak_db": round(self.shape_peak_db, 3),
            "worst_band": self.worst_band.centre_hz if self.worst_band else None,
            "worst_band_max_db": round(self.worst_band_max_db, 3),
            "worst_shape_band_max_db": round(self.worst_shape_band_max_db, 3),
            "bands": [band.to_json_dict() for band in self.bands],
        }


#: The 1/1-octave centres: every third entry of the third-octave series, so the bands tile -
#: ``centre * sqrt(2)`` is exactly the next band's lower edge.
OCTAVE_BAND_CENTRES_HZ: tuple[float, ...] = OCTAVE_CENTRES_HZ[::3]


def octave_bands(
    band_hz: tuple[float, float], *, centres: Sequence[float] | None = None
) -> tuple[tuple[float, float, float], ...]:
    """``(centre, low, high)`` for every octave band whose centre is inside ``band_hz``.

    These are true 1/1-octave bands (``centre / sqrt(2)`` to ``centre * sqrt(2)``) taken from
    the IEC preferred series, so they tile: a curve's deviation is counted in exactly one
    band and "worst octave band" is a real statement about the curve. The end bands are
    clipped to ``band_hz``, which is what keeps a sub's 20-150 Hz band inside its passband.
    """
    low, high = float(min(band_hz)), float(max(band_hz))
    series = OCTAVE_BAND_CENTRES_HZ if centres is None else tuple(centres)
    inside = [float(centre) for centre in series if low <= float(centre) <= high]
    if not inside:  # a band narrower than one octave: keep whoever overlaps it
        inside = [
            float(centre)
            for centre in series
            if float(centre) * math.sqrt(2.0) > low and float(centre) / math.sqrt(2.0) < high
        ]
    return tuple(
        (
            centre,
            max(centre / math.sqrt(2.0), low),
            min(centre * math.sqrt(2.0), high),
        )
        for centre in inside
    )


def _band_rows(
    grid: np.ndarray, residual: np.ndarray, band_hz: tuple[float, float]
) -> tuple[BandDeviation, ...]:
    """One :class:`BandDeviation` per octave band with at least two grid points in it."""
    rows: list[BandDeviation] = []
    for centre, low, high in octave_bands(band_hz):
        sel = (grid >= low - 1e-9) & (grid <= high + 1e-9)
        values = residual[sel]
        if values.size < 2:
            continue
        mean = float(np.mean(values))
        shaped = values - float(np.mean(values))
        rows.append(
            BandDeviation(
                centre_hz=centre,
                low_hz=low,
                high_hz=high,
                n_points=int(values.size),
                mean_db=mean,
                rms_db=float(np.sqrt(np.mean(values**2))),
                max_db=float(np.max(np.abs(values))),
                shape_max_db=float(np.max(np.abs(shaped))),
                shape_rms_db=float(np.sqrt(np.mean(shaped**2))),
            )
        )
    return tuple(rows)


def residual_error(
    freqs: Iterable[float],
    curve_db: Iterable[float],
    aim_db: Iterable[float],
    *,
    band_hz: tuple[float, float] | None = None,
    smoothing: str | int | None = DEFAULT_SMOOTHING,
    with_bands: bool = True,
    smoothing_label: str | None = None,
) -> ResidualError:
    """Score a measured curve against a target: 1/6-oct RMS, worst octave band, level.

    ``curve_db`` is smoothed first (default 1/6 octave) because that is the resolution a
    room correction is judged at and the resolution the fitter worked at; ``aim_db`` is
    assumed already smooth (a target curve is).  The band defaults to the overlap of the
    two curves, which is what makes this usable on a bare pair of arrays.
    """
    grid = np.asarray(list(freqs), dtype=float).reshape(-1)
    curve = np.asarray(list(curve_db), dtype=float).reshape(-1)
    aim = np.asarray(list(aim_db), dtype=float).reshape(-1)
    if not grid.size == curve.size == aim.size:
        raise PlanningError(
            f"residual_error needs equal-length curves, got {grid.size}/{curve.size}/{aim.size}"
        )
    if grid.size == 0:
        raise PlanningError("residual_error was given an empty curve")
    low = float(grid[0]) if band_hz is None else float(band_hz[0])
    high = float(grid[-1]) if band_hz is None else float(band_hz[1])
    low, high = max(low, float(grid[0])), min(high, float(grid[-1]))
    if not low < high:
        raise PlanningError(f"band {low:g}-{high:g} Hz has nothing to score")
    band = (low, high)
    smoothed = curve
    if smoothing is not None:
        fraction = normalize_smoothing(smoothing) or 6
        smoothed = smooth_fractional_octave(grid, curve, fraction)
    residual = smoothed - aim
    sel = (grid >= low - 1e-9) & (grid <= high + 1e-9)
    values = residual[sel]
    grid_sel = grid[sel]
    mean = float(np.mean(values))
    shaped = values - mean
    peak_index = int(np.argmax(np.abs(values)))
    return ResidualError(
        band_hz=band,
        smoothing=(
            smoothing_label
            if smoothing_label is not None
            else (None if smoothing is None else str(normalize_smoothing(smoothing) or smoothing))
        ),
        n_points=int(values.size),
        rms_db=float(np.sqrt(np.mean(values**2))),
        peak_db=float(np.abs(values[peak_index])),
        peak_hz=float(grid_sel[peak_index]),
        level_db=mean,
        shape_rms_db=float(np.sqrt(np.mean(shaped**2))),
        shape_peak_db=float(np.max(np.abs(shaped))),
        shape_level_db=0.0,
        bands=_band_rows(grid_sel, values, band) if with_bands else (),
    )


# =====================================================================================
# §3 the null audit: which part of the residual EQ cannot remove
# =====================================================================================


@dataclass(frozen=True)
class NullDip:
    """One dip in the residual, and whether any legal filter set could fill it.

    ``physical`` is the honest word for "non-minimum-phase in practice": the dip is too
    narrow, too high or too deep for *any* stable, bounded-gain filter to fill, so it is
    destructive interference - a null - rather than a room mode.  A dip that is only
    ``not fillable`` because the policy forbids boost (``cut_only``) is a different
    statement: it could be filled, this plan is not allowed to spend the headroom.
    """

    freq_hz: float
    depth_db: float
    width_oct: float
    implied_q: float
    needs_boost: bool
    fillable: bool
    why: str
    physical: bool = False

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "freq_hz": round(self.freq_hz, 2),
            "depth_db": round(self.depth_db, 2),
            "width_oct": round(self.width_oct, 3),
            "implied_q": round(self.implied_q, 2),
            "needs_boost": self.needs_boost,
            "fillable": self.fillable,
            "non_minimum_phase": self.physical,
            "why": self.why,
        }


@dataclass(frozen=True)
class NullAudit:
    """What the residual is made of: ordinary error, or nulls that will not move.

    ``unfillable_db`` is the RMS of the residual inside the regions of the dips that could
    not be filled, so ``unfillable_db / rms_db`` is the share of the channel's remaining
    error that another pass would be chasing in vain.  Above :data:`NULL_SHARE` the verdict
    is "null-limited", and the report says so in as many words.
    """

    rms_db: float
    dips: tuple[NullDip, ...] = ()
    unfillable_db: float = 0.0
    explanation: tuple[str, ...] = ()

    @property
    def unfillable(self) -> tuple[NullDip, ...]:
        return tuple(dip for dip in self.dips if not dip.fillable)

    @property
    def share(self) -> float:
        """Share of the residual energy the unfillable dips own (0..1)."""
        if self.rms_db <= 1e-9:
            return 0.0
        return min(1.0, self.unfillable_db / self.rms_db)

    @property
    def dominant(self) -> bool:
        return bool(self.unfillable) and self.share >= NULL_SHARE

    @property
    def non_minimum_phase(self) -> bool:
        return any(dip.physical for dip in self.unfillable)

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "rms_db": round(self.rms_db, 3),
            "unfillable_db": round(self.unfillable_db, 3),
            "share": round(self.share, 3),
            "dominant": self.dominant,
            "non_minimum_phase": self.non_minimum_phase,
            "dips": [dip.to_json_dict() for dip in self.dips],
            "explanation": list(self.explanation),
        }


def audit_nulls(
    freqs: Iterable[float],
    residual_db: Iterable[float],
    *,
    band_hz: tuple[float, float],
    min_depth_db: float = DEFAULT_NULL_MIN_DEPTH_DB,
    null_max_hz: float = 300.0,
    null_max_depth_db: float = 12.0,
    boost_available_db: float = 0.0,
    cut_only: bool = True,
) -> NullAudit:
    """Find the residual's dips and say, dip by dip, whether EQ can fill it.

    Valleys come from ``scipy.signal.find_peaks`` on the negated residual with the same
    half-prominence width arithmetic :mod:`minirew.optimizer.peq` uses for candidate
    detection, so the audit and the fitter disagree about a dip only if one of them is
    wrong.  Classification then follows the rule the fitter already obeys
    (``docs/optimizer-peq.md`` §3, :class:`~minirew.optimizer.peq.NullPolicy`) plus two
    things only a *measured* residual can show: how much boost is still budgeted, and how
    narrow the hole actually is.

    The residual passed in is the raw one (measured minus target), because a null is a null
    whether or not the channel is also 5 dB quiet.
    """
    grid = np.asarray(list(freqs), dtype=float).reshape(-1)
    residual = np.asarray(list(residual_db), dtype=float).reshape(-1)
    if grid.size < 5:
        return NullAudit(rms_db=0.0)
    low, high = float(band_hz[0]), float(band_hz[1])
    sel = (grid >= low - 1e-9) & (grid <= high + 1e-9)
    values = residual[sel]
    band_grid = grid[sel]
    if values.size < 5:
        return NullAudit(rms_db=0.0)
    rms = float(np.sqrt(np.mean(values**2)))
    prominence = max(0.75, min_depth_db / 2.0)
    index, properties = find_peaks(-values, prominence=prominence)
    if index.size == 0:
        return NullAudit(rms_db=rms)
    prom_data = peak_prominences(-values, index)
    widths, _, _, _ = peak_widths(-values, index, rel_height=0.5, prominence_data=prom_data)
    dips: list[NullDip] = []
    regions: list[tuple[float, float]] = []
    for position, width in zip(index, widths, strict=True):
        depth = float(-values[position])
        if depth < min_depth_db:
            continue
        centre = float(band_grid[position])
        left = _grid_at(band_grid, position - float(width) / 2.0)
        right = _grid_at(band_grid, position + float(width) / 2.0)
        width_hz = max(right - left, centre * 1e-6)
        width_oct = math.log2(max(right, left * 1.001) / max(left, 1e-6))
        needs_boost = values[position] < 0.0
        dip = _classify(
            centre,
            depth,
            width_oct,
            width_hz,
            needs_boost=needs_boost,
            boost_available_db=boost_available_db,
            cut_only=cut_only,
            null_max_hz=null_max_hz,
            null_max_depth_db=null_max_depth_db,
        )
        dips.append(dip)
        if not dip.fillable:
            regions.append((left, right))
    unfillable_db = _region_rms(band_grid, values, regions)
    return NullAudit(
        rms_db=rms,
        dips=tuple(dips),
        unfillable_db=unfillable_db,
        explanation=_audit_text(tuple(dips), rms=rms, unfillable_db=unfillable_db),
    )


def _grid_at(grid: np.ndarray, position: float) -> float:
    """Frequency at a fractional index of ``grid`` (linear in Hz between neighbours)."""
    position = float(min(max(position, 0.0), grid.size - 1))
    low = int(math.floor(position))
    high = int(min(low + 1, grid.size - 1))
    return float(grid[low] + (grid[high] - grid[low]) * (position - low))


def _region_rms(
    grid: np.ndarray, values: np.ndarray, regions: Sequence[tuple[float, float]]
) -> float:
    """RMS of the residual inside the union of ``regions`` (0.0 when there are none)."""
    if not regions:
        return 0.0
    keep = np.zeros(grid.size, dtype=bool)
    for low, high in regions:
        keep |= (grid >= low) & (grid <= high)
    if not keep.any():
        return 0.0
    return float(np.sqrt(np.mean(values[keep] ** 2)))


def _classify(
    freq_hz: float,
    depth_db: float,
    width_oct: float,
    width_hz: float,
    *,
    needs_boost: bool,
    boost_available_db: float,
    cut_only: bool,
    null_max_hz: float,
    null_max_depth_db: float,
) -> NullDip:
    """One dip, judged.  Order matters: the physical reasons are stated before the policy one.

    A narrow hole needs a high-Q boost to fill; the fitter's own ceiling is Q 10
    (``docs/optimizer-peq.md`` §3) and a filter narrower than that rings rather than fills,
    so "narrower than a third of an octave" is the line.  Above ``null_max_hz`` a dip is a
    seat-specific cancellation; deeper than ``null_max_depth_db`` it is out of reach of any
    filter with the gain the device stores.  Only after those does the budget get a say.
    """
    implied_q = freq_hz / width_hz if width_hz > 0 else 0.0

    def dip(*, fillable: bool, why: str = "", physical: bool = False) -> NullDip:
        return NullDip(
            freq_hz=freq_hz,
            depth_db=depth_db,
            width_oct=width_oct,
            implied_q=implied_q,
            needs_boost=needs_boost,
            fillable=fillable,
            why=why,
            physical=physical,
        )

    if not needs_boost:
        return dip(fillable=True, why="a dip above the target: cutting around it works")
    if width_oct < MIN_NULL_WIDTH_OCT:
        return dip(
            fillable=False,
            physical=True,
            why=f"{width_oct:.2f} octave wide (Q {implied_q:.1f}): filling it needs a notch that "
            "rings instead of flattening - a null, not a mode",
        )
    if freq_hz > null_max_hz:
        return dip(
            fillable=False,
            physical=True,
            why=f"{freq_hz:g} Hz is above the {null_max_hz:g} Hz null line: it moves with the seat, "
            "so EQ there corrects one seat and wrongs the next",
        )
    if depth_db > null_max_depth_db:
        return dip(
            fillable=False,
            physical=True,
            why=f"{depth_db:.1f} dB deep: past the {null_max_depth_db:g} dB line where any filter "
            "that reaches it costs more than it buys",
        )
    if cut_only:
        return dip(
            fillable=False,
            why=f"needs +{depth_db:.1f} dB of boost and the policy is cut-only, so this plan may "
            "not spend headroom on it",
        )
    if depth_db > boost_available_db:
        return dip(
            fillable=False,
            why=f"needs +{depth_db:.1f} dB of boost and only {boost_available_db:.1f} dB of the "
            "headroom budget is left unspent",
        )
    return dip(fillable=True)


def _audit_text(dips: Sequence[NullDip], *, rms: float, unfillable_db: float) -> tuple[str, ...]:
    """The audit in the sentences the report prints (one per unfillable dip, then the share)."""
    lines = [
        f"{dip.freq_hz:g} Hz, {dip.depth_db:.1f} dB below target: {dip.why}"
        for dip in dips
        if not dip.fillable
    ]
    if lines:
        share = 1.0 if rms <= 1e-9 else min(1.0, unfillable_db / rms)
        lines.append(
            f"{unfillable_db:.2f} of {rms:.2f} dB RMS residual ({share:.0%}) sits in dips no "
            + (
                " - the residual is non-minimum-phase"
                if any(dip.physical and not dip.fillable for dip in dips)
                else ""
            )
        )
    return tuple(lines)


# =====================================================================================
# §4 plan units: what a row of the verification report is
# =====================================================================================


@dataclass(frozen=True)
class PlanUnit:
    """One thing the verification scores: a channel, or a consolidated sub pair.

    A leg of a merged pair is scored as the pair, because that is what the pair's joint PEQ
    shapes (``H1*F + H2*F = (H1+H2)*F``), and the pair's absolute level is the trim's
    business - which is why its score is shape-only, the same convention as the multi-sub
    solve and the validation corpus's honesty check.
    """

    name: str
    channels: tuple[str, ...]
    output: int
    channel_class: str
    band_hz: tuple[float, float]
    #: Always ``"shape"``: the level of a measured curve and of a target curve are two
    #: different frames, so every row is scored with the in-band mean taken out first.
    score: str = PAIR_SCORE
    assignment: Any = field(default=None, repr=False)

    @property
    def shape_only(self) -> bool:
        return self.score == PAIR_SCORE

    @property
    def is_pair(self) -> bool:
        return len(self.channels) > 1

    def aim(self, grid: Iterable[float]) -> np.ndarray:
        """The target curve this unit was fitted against, on ``grid`` (no trims folded in)."""
        freqs = np.asarray(list(grid), dtype=float)
        curve = getattr(self.assignment, "curve", None)
        if curve is None:
            return np.zeros(freqs.size)
        return np.asarray(curve.on_grid(freqs).magnitude_db, dtype=float)

    def gain_db(self, plan: OptimizerPlan) -> float:
        """The level the plan puts in this unit's path (a pair's is the mean of its legs')."""
        gains = [
            float(entry.gain_db)
            for entry in (plan.by_channel(name) for name in self.channels)
            if entry.gain_db is not None
        ]
        return sum(gains) / len(gains) if gains else 0.0

    def filters(self, plan: OptimizerPlan) -> tuple[PeqFilter, ...]:
        """The filters in this unit's path (a pair shares one list, by construction)."""
        return plan.by_channel(self.channels[0]).filters

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "unit": self.name,
            "channels": list(self.channels),
            "output": self.output,
            "class": self.channel_class,
            "band_hz": [round(self.band_hz[0], 3), round(self.band_hz[1], 3)],
            "score": self.score,
        }


def units_of(plan: OptimizerPlan, *, config: AppConfig, rig: Any) -> tuple[PlanUnit, ...]:
    """One :class:`PlanUnit` per plan row, with sub pairs folded into a single unit."""
    policy = CrossoverPolicy.from_config(config)
    target_set = config.target.target_set(crossover_hz=policy.satellite_hz)
    specs = {channel.name: channel for channel in rig.channels}
    pair = _sub_pair(plan)
    units: list[PlanUnit] = []
    seen: set[str] = set()
    for entry in plan.channels:
        if entry.channel in seen:
            continue
        legs = pair.get(entry.channel, (entry.channel,))
        seen.update(legs)
        spec = specs.get(legs[0])
        assignment = target_set.assignment(spec, kind=spec.kind) if spec is not None else None
        band = (entry.metrics or {}).get("band_hz")
        if band is None:
            # No fit means no fit band: fall back to what the crossover leaves the channel
            # with, and failing even that to its class band.  A row with nothing to score
            # scores the whole range and says so in the plan, which beats a crash.
            band = (
                assignment.band_hz
                if assignment is not None
                else CHANNEL_BANDS.get(entry.channel_class, CHANNEL_BANDS["satellite"])
            )
        units.append(
            PlanUnit(
                name="+".join(legs),
                channels=tuple(legs),
                output=entry.output,
                channel_class=entry.channel_class,
                band_hz=(float(band[0]), float(band[1])),
                score=PAIR_SCORE,
                assignment=assignment,
            )
        )
    return tuple(units)


def _sub_pair(plan: OptimizerPlan) -> dict[str, tuple[str, ...]]:
    """Every sub leg mapped to the group of channels whose acoustic sum it shares."""
    if plan.multisub is None:
        return {}
    subs = tuple(entry.channel for entry in plan.channels if entry.channel_class == "subwoofer")
    if len(subs) < 2:
        return {}
    return dict.fromkeys(subs, subs)


def complex_mean(entries: Sequence[Any]) -> Any:
    """Acoustic mean of transfer functions (magnitude and phase), as one TransferFunction.

    The multi-sub convention the plan and the corpus both use: the pair is treated as one
    virtual sub carrying the mean of its legs, with the halving absorbed by the trim.
    """
    from .transfer import TransferFunction

    if len(entries) == 1:
        return entries[0]
    grid = entries[0].freqs
    total = np.zeros(grid.size, dtype=complex)
    for transfer in entries:
        magnitude = 10.0 ** (np.asarray(transfer.magnitude_db, dtype=float) / 20.0)
        phase = np.radians(
            np.asarray(
                transfer.phase_deg if transfer.phase_deg is not None else np.zeros_like(magnitude)
            )
        )
        total += magnitude * np.exp(1j * phase)
    total /= float(len(entries))
    return TransferFunction(
        freqs=grid,
        magnitude_db=20.0 * np.log10(np.maximum(np.abs(total), 1e-12)),
        phase_deg=np.degrees(np.angle(total)),
        samplerate=entries[0].samplerate,
    )


def _channel_transfers(store: MeasurementStore) -> dict[str, Any]:
    """Every measured channel in ``store``, merged over its seats and *not* smoothed."""
    states = store.load_state()
    by_channel: dict[str, list[Any]] = {}
    for state in states.values():
        if state.status == "done":
            by_channel.setdefault(state.channel, []).append(state.position)
    out: dict[str, Any] = {}
    for channel, positions in by_channel.items():
        items = [store.load_measurement(Job(channel, position)) for position in sorted(positions)]
        out[channel] = merge_measurements(items, smoothing=None).transfer
    return out


def plan_row_response(transfer: Any, entry: Any, *, samplerate: int) -> Any:
    """A measured transfer with one plan row in its path: its PEQ, its trim, its delay.

    Complex on purpose. A trim and a PEQ only change magnitude, but a *delay* changes the
    phase, and a consolidated sub pair sums two delayed legs - so the pair's shape depends on
    what each leg's delay is, not on their average.
    """
    from .transfer import TransferFunction

    freqs = np.asarray(transfer.freqs, dtype=float)
    response = eq_response(freqs, getattr(entry, "filters", ()), sample_rate_hz=samplerate)
    gain_db = float(getattr(entry, "gain_db", 0.0) or 0.0)
    if gain_db:
        response = response * 10.0 ** (gain_db / 20.0)
    delay = int(getattr(entry, "delay_samples", 0) or 0)
    if delay:
        response = response * np.exp(-2j * np.pi * freqs * delay / samplerate)
    phase = getattr(transfer, "phase_deg", None)
    h = 10.0 ** (np.asarray(transfer.magnitude_db, dtype=float) / 20.0) * np.exp(
        1j * np.radians(np.zeros(freqs.size) if phase is None else np.asarray(phase, dtype=float))
    )
    h = h * response
    return TransferFunction(
        freqs=freqs,
        magnitude_db=20.0 * np.log10(np.maximum(np.abs(h), 1e-12)),
        phase_deg=np.degrees(np.angle(h)),
        samplerate=samplerate,
    )


def _merge_per_unit(
    transfers: Mapping[str, Any],
    units: Sequence[PlanUnit],
    *,
    smoothing: str | None,
    run_id: str = "",
    leg_transform: Callable[[str, Any], Any] | None = None,
) -> dict[str, Any]:
    """One merged curve per unit out of ``transfers`` (optionally transformed leg by leg)."""
    out: dict[str, Any] = {}
    for unit in units:
        legs = []
        for channel in unit.channels:
            transfer = transfers.get(channel)
            if transfer is None:
                raise PlanningError(f"session {run_id} has no measurements for {channel!r}")
            legs.append(transfer if leg_transform is None else leg_transform(channel, transfer))
        merged = complex_mean(legs)
        out[unit.name] = merged if smoothing is None else merged.smoothed(smoothing)
    return out


def predicted_unit_curves(
    store: MeasurementStore | str | Path,
    units: Sequence[PlanUnit],
    plan: OptimizerPlan,
    *,
    smoothing: str = DEFAULT_SMOOTHING,
    sample_rate_hz: int = 48_000,
) -> dict[str, Any]:
    """What the plan *should* measure, unit by unit, computed from the legs it will run through.

    This is the honest prediction, and the difference matters exactly where the device sums
    things: a single channel's prediction is its curve plus its EQ and trim, but a consolidated
    sub pair is the acoustic sum of its legs after *their own* trims and delays. Scoring a
    pair against a mean-gain prediction reports the model's blindness as plan optimism - the
    loop would then "discover" a 2 dB lie in a plan that never told one.
    """
    store = _open(store)
    transfers = _channel_transfers(store)
    return _predicted_from_transfers(
        transfers,
        units,
        plan,
        smoothing=smoothing,
        sample_rate_hz=sample_rate_hz,
        run_id=store.run_id,
    )


def _predicted_from_transfers(
    transfers: Mapping[str, Any],
    units: Sequence[PlanUnit],
    plan: OptimizerPlan,
    *,
    smoothing: str | None = DEFAULT_SMOOTHING,
    sample_rate_hz: int = 48_000,
    run_id: str = "",
) -> dict[str, Any]:
    """:func:`predicted_unit_curves` with the session already read off disk."""
    return _merge_per_unit(
        transfers,
        units,
        smoothing=smoothing,
        run_id=run_id,
        leg_transform=lambda channel, transfer: plan_row_response(
            transfer, plan.by_channel(channel), samplerate=sample_rate_hz
        ),
    )


def unit_curve(
    store: MeasurementStore | str | Path, unit: PlanUnit, *, smoothing: str = DEFAULT_SMOOTHING
) -> Any:
    """The unit's merged, smoothed curve as measured in ``store`` (all its seats, all its legs)."""
    store = _open(store)
    return _merge_per_unit(
        _channel_transfers(store), [unit], smoothing=smoothing, run_id=store.run_id
    )[unit.name]


def spl_error_by_channel(store: MeasurementStore | str | Path, rig: Any) -> dict[str, float]:
    """How far each channel's *delivered* level sits off its SPL target, dB (+= too loud).

    The trims' frame, not the curve's: re-solving the gain trims on the post-EQ session gives
    the correction that is still owed with the previous trims already in the path, which is
    both the honest level verdict and exactly what :func:`refine_plan` adds to the gain.
    A session with no SPL readings yields ``{}`` and the level is then not judged.
    """
    from .spl import solve_gain_trims

    store = _open(store)
    states = store.load_state()
    readings = []
    for state in states.values():
        if state.status != "done":
            continue
        measurement = store.load_measurement(Job(state.channel, state.position))
        if measurement.spl is not None:
            readings.append(measurement.spl)
    if not readings:
        return {}
    targets = {
        channel.name: channel.spl_target_db
        for channel in rig.channels
        if getattr(channel, "spl_target_db", None) is not None
    }
    present = {reading.channel for reading in readings}
    targets = {name: value for name, value in targets.items() if name in present}
    plan = solve_gain_trims(readings, targets, center=False)
    return {trim.channel: -float(trim.requested_db) for trim in plan.trims}


def _unit_levels(levels: Mapping[str, float], units: Sequence[PlanUnit]) -> dict[str, float]:
    """Per-unit level error: a pair's is the mean of its legs' (they are one virtual sub)."""
    out: dict[str, float] = {}
    for unit in units:
        values = [levels[name] for name in unit.channels if name in levels]
        if values:
            out[unit.name] = sum(values) / len(values)
    return out


def _open(session: MeasurementStore | str | Path) -> MeasurementStore:
    """A run directory (or an open store) as a :class:`~minirew.session.MeasurementStore`."""
    if isinstance(session, MeasurementStore):
        return session
    path = Path(session)
    if not (path / MeasurementStore.MANIFEST).is_file():
        raise PlanningError(
            f"{path} is not a session: no {MeasurementStore.MANIFEST} in it (a session is one run "
            "directory, not the runs root)"
        )
    return MeasurementStore(root=path.parent, run_id=path.name)


# =====================================================================================
# §5 putting the plan in the path and measuring again
# =====================================================================================


def eq_impulse(
    filters: Sequence[PeqFilter] | Sequence[Mapping[str, Any]],
    *,
    samplerate: int,
    taps: int = 4096,
) -> np.ndarray | None:
    """Impulse response of a PEQ chain, truncated to ``taps`` samples (``None`` if empty).

    Evaluated on the FFT grid and inverted, which is the cheapest exact way to get the
    device's own biquads into a convolution: the same
    :meth:`~minirew.optimizer.peq.PeqFilter.to_biquad` coefficients the preset carries, so a
    simulated post-EQ measurement and a measured one differ by the room, not by the model.
    """
    if not filters:
        return None
    grid = np.fft.rfftfreq(taps, d=1.0 / float(samplerate))
    z = np.exp(-2j * np.pi * grid / float(samplerate))
    response = np.ones(grid.size, dtype=complex)
    for item in filters:
        section = (
            item.to_biquad(sample_rate_hz=int(samplerate))
            if hasattr(item, "to_biquad")
            else PeqFilter(
                float(item["freq_hz"]), float(item.get("q", 0.7)), float(item["gain_db"])
            ).to_biquad(sample_rate_hz=int(samplerate))
        )
        b, a = section.numerator, section.denominator
        response *= (b[0] + b[1] * z + b[2] * z * z) / (a[0] + a[1] * z + a[2] * z * z)
    return np.fft.irfft(response, n=taps)


def apply_plan_to_rooms(
    rooms: Mapping[str, SimulatedRoom], plan: OptimizerPlan, *, samplerate: int
) -> dict[str, SimulatedRoom]:
    """A copy of ``rooms`` with the plan in the path: biquads, output gain, whole-sample delay.

    That is what the Flex HT does with the plan (``docs/minidsp-xml.md`` §3-§5), so measuring
    through the result is an honest re-measurement rather than a second opinion from the
    model that made the plan: the noise floor, the deconvolution, the arrival re-lock and the
    smoothing are all still in the way, exactly as they are in a room.
    """
    # plan channels name 1-based device outputs; room path keys are 0-based playback indices.
    by_output = {entry.output - 1: entry for entry in plan.channels}
    reference = min(
        (entry.delay_samples for entry in plan.channels if entry.delay_samples is not None),
        default=0,
    )
    cache: dict[int, np.ndarray | None] = {}
    result: dict[str, SimulatedRoom] = {}
    for name, room in rooms.items():
        paths: dict[tuple[int, int], PathSpec] = {}
        for key, path in room.paths.items():
            output, _mic = key
            entry = by_output.get(output)
            taps = np.asarray(path.impulse(samplerate), dtype=float)
            if entry is not None:
                if output not in cache:
                    cache[output] = eq_impulse(entry.filters, samplerate=samplerate)
                fir = cache[output]
                if fir is not None:
                    taps = np.convolve(taps, fir)
                if entry.gain_db is not None:
                    taps = taps * 10.0 ** (float(entry.gain_db) / 20.0)
                if entry.delay_samples is not None:
                    extra = int(entry.delay_samples) - int(reference or 0)
                    if extra > 0:
                        taps = np.concatenate([np.zeros(extra), taps])
            paths[key] = PathSpec(delay_samples=float(path.delay_samples), gain_db=0.0, taps=taps)
        result[name] = SimulatedRoom(
            paths,
            samplerate=room.samplerate,
            noise_floor_dbfs=room.noise_floor_dbfs,
            capture_latency_samples=room.capture_latency_samples,
            full_scale_pa_rms=room.full_scale_pa_rms,
            seed=room.seed,
            name=room.name,
            output_bands=room.output_bands,
        )
    return result


@dataclass
class FakeWorldReMeasurer:
    """Re-measure the plan on the fake world built from the rig (the CI path).

    ``rooms`` is the world as measured the first time; ``room_factory`` builds it on demand
    from the rig, which is what the CLI does (``minirew measure --backend fake`` and this
    share :func:`minirew.fake.rooms_for`).  A test that measured a designed room passes its
    own world in - and then the loop is checking the plan against the room it was made for,
    which is the only honest meaning of "the same room, again".
    """

    rig: Any
    root: str | Path = "runs"
    run_id: str = "verify"
    rooms: Mapping[str, SimulatedRoom] | None = None
    room_factory: Callable[[Any], Mapping[str, SimulatedRoom]] | None = None
    room_kwargs: Mapping[str, Any] = field(default_factory=dict)
    _built: Mapping[str, SimulatedRoom] | None = field(default=None, repr=False, init=False)

    def __call__(self, plan: OptimizerPlan, index: int) -> MeasurementStore:
        from .fake import fake_backend_for

        rooms = self._resolve_rooms()
        applied = apply_plan_to_rooms(rooms, plan, samplerate=self.rig.samplerate)
        run_id = f"{self.run_id}-pass{index}"
        report = run_measurement_safe(
            self.rig, fake_backend_for(self.rig, rooms=applied), root=self.root, run_id=run_id
        )
        return MeasurementStore(report.root.parent, report.root.name)

    def _resolve_rooms(self) -> Mapping[str, SimulatedRoom]:
        if self.rooms is not None:
            return self.rooms
        if self._built is None:
            from .fake import rooms_for

            self._built = rooms_for(self.rig, **dict(self.room_kwargs))
        return self._built


@dataclass
class BackendReMeasurer:
    """Re-measure through a real backend, on the assumption the plan is already in the box.

    This is the operator's path: the plan's preset was loaded (or its REW text imported), so
    the next sweep set is the post-EQ one.  Nothing here can *check* that the preset went in,
    which is why the CLI asks to be told (`--preset-loaded`) rather than guessing.
    """

    rig: Any
    backend: Any = "alsa"
    root: str | Path = "runs"
    run_id: str = "verify"

    def __call__(self, plan: OptimizerPlan, index: int) -> MeasurementStore:
        run_id = f"{self.run_id}-pass{index}"
        report = run_measurement_safe(
            self.rig, self.backend, root=self.root, run_id=run_id, channel_plan=plan
        )
        return MeasurementStore(report.root.parent, report.root.name)


@dataclass
class SessionReMeasurer:
    """Operator-supplied re-measurements, in order: the Nth pass reads the Nth directory.

    What ``minirew verify --post-session`` is, as an object: the loop asks for a measurement,
    gets the directory the human measured after importing the plan, and stops politely when
    the list runs out.
    """

    sessions: Sequence[str | Path]

    def __call__(self, plan: OptimizerPlan, index: int) -> MeasurementStore | None:
        if index - 1 >= len(self.sessions):
            return None
        return _open(self.sessions[index - 1])


#: How the loop heard the room back, in the words the report prints. Which of these it is
#: changes what the verdict is evidence for, so it belongs in the document, not only in the
#: terminal: a verified simulation is not a verified room.
REMEASURE_NOTHING = "nothing: the plan was never re-measured"
REMEASURE_FAKE = "the fake world the rig implies (a simulation, not a room)"
REMEASURE_CALLER = "a caller-supplied re-measurer"


def describe_remeasure(remeasure: Any) -> str:
    """One phrase saying who did the re-measuring (``minirew verify`` prints this, too)."""
    if remeasure is None:
        return REMEASURE_NOTHING
    if isinstance(remeasure, FakeWorldReMeasurer):
        return REMEASURE_FAKE
    if isinstance(remeasure, BackendReMeasurer):
        return (
            f"the {remeasure.backend} backend, on the operator's word that the plan is in the box"
        )
    if isinstance(remeasure, SessionReMeasurer):
        return (
            f"{len(remeasure.sessions)} session(s) measured after the plan was applied"
            if remeasure.sessions
            else REMEASURE_NOTHING
        )
    return REMEASURE_CALLER


def run_measurement_safe(
    rig: Any, backend: Any, *, root: str | Path, run_id: str, **kwargs: Any
) -> Any:
    """Run a sweep set and refuse loudly if any job failed (a silent gap is not a measurement)."""
    from .session import run_measurement

    report = run_measurement(rig, backend, root=root, run_id=run_id, **kwargs)
    if not report.ok:
        raise PlanningError(
            f"the verification re-measurement {run_id!r} did not complete: {report.counts}"
        )
    return report


# =====================================================================================
# §6 one pass: score a plan against a re-measurement
# =====================================================================================


@dataclass(frozen=True)
class ChannelVerification:
    """One row of the report: a unit's before, predicted and after error, and what it means.

    ``before`` and ``after`` are both measured, both against the plain target; ``predicted``
    is what the plan claimed, scored the same way - so ``delta_db`` is the plan's optimism and
    ``improvement_db`` is the plan's delivery, and neither needs a footnote about units.
    """

    name: str
    channels: tuple[str, ...]
    output: int
    channel_class: str
    score_kind: str = "shape"
    n_filters: int = 0
    before: ResidualError = field(default=None)  # type: ignore[assignment]
    predicted: ResidualError | None = None
    after: ResidualError | None = None
    nulls: NullAudit = field(default_factory=lambda: NullAudit(rms_db=0.0))
    verdict: str = VERDICT_NOT_MEASURED
    notes: tuple[str, ...] = ()
    curves: dict[str, list[float]] = field(default_factory=dict)
    #: Delivered level error, dB SPL (positive = still too loud), measured in the same
    #: session as ``after``.  A different frame from the curve, so it arrives measured.
    level_error_db: float = 0.0

    @property
    def measured(self) -> bool:
        return self.after is not None

    @property
    def score_error(self) -> ResidualError | None:
        return self.after if self.measured else self.predicted

    @property
    def score_db(self) -> float:
        """The deciding number for this row: 1/6-oct in-band RMS of the shape error, dB."""
        error = self.score_error
        return float("nan") if error is None else error.shape_rms_db

    @property
    def predicted_db(self) -> float:
        return float("nan") if self.predicted is None else self.predicted.shape_rms_db

    @property
    def before_db(self) -> float:
        return self.before.shape_rms_db

    @property
    def delta_db(self) -> float | None:
        """Measured minus predicted (dB): the plan's optimism, positive = worse than promised."""
        return None if self.after is None else self.after.shape_rms_db - self.predicted_db

    @property
    def improvement_db(self) -> float | None:
        """Error this plan removed from this channel, as measured (dB, positive is good)."""
        return None if self.after is None else self.before_db - self.after.shape_rms_db

    @property
    def band_max_db(self) -> float:
        error = self.score_error
        return 0.0 if error is None else error.worst_shape_band_max_db

    @property
    def null_limited(self) -> bool:
        return self.verdict == VERDICT_NULLS

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "channel": self.name,
            "channels": list(self.channels),
            "output": self.output,
            "class": self.channel_class,
            "score": self.score_kind,
            "n_filters": self.n_filters,
            "verdict": self.verdict,
            "score_db": _round_or_none(self.score_db),
            "before": self.before.to_json_dict(),
            "predicted": None if self.predicted is None else self.predicted.to_json_dict(),
            "after": None if self.after is None else self.after.to_json_dict(),
            "delta_db": _round_or_none(self.delta_db),
            "improvement_db": _round_or_none(self.improvement_db),
            "level_error_db": round(self.level_error_db, 3),
            "worst_band_max_db": round(self.band_max_db, 3),
            "nulls": self.nulls.to_json_dict(),
            "notes": list(self.notes),
        }


def verify_once(
    plan: OptimizerPlan,
    *,
    before: Mapping[str, Any],
    after: Mapping[str, Any] | None = None,
    units: Sequence[PlanUnit],
    options: VerifyOptions | None = None,
    sample_rate_hz: int = 48_000,
    levels: Mapping[str, float] | None = None,
    predicted_curves: Mapping[str, Any] | None = None,
) -> tuple[ChannelVerification, ...]:
    """Score one plan: per unit, the before / predicted / after error against the target.

    ``before`` and ``after`` map unit names to measured curves (from :func:`unit_curve`);
    ``after`` missing or a unit missing from it leaves that row unmeasured, which is reported
    as such rather than filled in with the prediction.

    ``predicted_curves`` (from :func:`predicted_unit_curves`) replaces the simple
    "before + EQ + trim" prediction with one that ran the plan through each leg's own row -
    which is how a consolidated sub pair's delays get into the prediction instead of being
    charged to the plan as optimism. Without it the row falls back to the magnitude model.
    """
    options = options or VerifyOptions()
    levels = dict(levels or {})
    rows: list[ChannelVerification] = []
    for unit in units:
        reference = before.get(unit.name)
        if reference is None:
            continue
        grid = np.asarray(reference.freqs, dtype=float)
        measured_before = np.asarray(reference.magnitude_db, dtype=float)
        gain = unit.gain_db(plan)
        filters = unit.filters(plan)
        eq = eq_curve_db(grid, filters, sample_rate_hz=sample_rate_hz)
        aim = unit.aim(grid)
        band = unit.band_hz
        smoothing = options.smoothing
        before_error = residual_error(
            grid, measured_before, aim, band_hz=band, smoothing=None, smoothing_label=smoothing
        )
        predicted_curve = measured_before + eq + gain
        given = None if predicted_curves is None else predicted_curves.get(unit.name)
        if given is not None:
            predicted_curve = np.asarray(_resample(given, grid).magnitude_db, dtype=float)
        predicted = residual_error(
            grid, predicted_curve, aim, band_hz=band, smoothing=None, smoothing_label=smoothing
        )
        measured_after = after.get(unit.name) if after is not None else None
        after_error: ResidualError | None = None
        after_curve: np.ndarray | None = None
        if measured_after is not None:
            after_curve = np.asarray(_resample(measured_after, grid).magnitude_db, dtype=float)
            after_error = residual_error(
                grid, after_curve, aim, band_hz=band, smoothing=None, smoothing_label=smoothing
            )
        # The shape residual, always: the mean is the trim's business and is scored against
        # the SPL target instead, so a null audit that left it in would call a quiet channel
        # a 12 dB null and stop for the wrong reason.
        residual_after = after_curve - aim if after_curve is not None else predicted_curve - aim
        residual_after = residual_after - float(np.mean(residual_after))
        nulls = audit_nulls(
            grid,
            residual_after,
            band_hz=band,
            min_depth_db=options.null_min_depth_db,
            null_max_hz=options.null_max_hz,
            null_max_depth_db=options.null_max_depth_db,
            boost_available_db=0.0 if options.cut_only else _boost_left(plan, unit),
            cut_only=options.cut_only,
        )
        level = levels.get(unit.name)
        verdict = _row_verdict(unit, after_error, predicted, options, nulls, level=level)
        curves = decimate(
            grid,
            {
                "measured_db": list(measured_before),
                "target_db": list(aim),
                "eq_db": list(eq),
                "corrected_db": list(predicted_curve if after_curve is None else after_curve),
                "predicted_db": list(predicted_curve),
            },
        )
        rows.append(
            ChannelVerification(
                name=unit.name,
                channels=unit.channels,
                output=unit.output,
                channel_class=unit.channel_class,
                score_kind="shape",
                n_filters=len(filters),
                before=before_error,
                predicted=predicted,
                after=after_error,
                nulls=nulls,
                verdict=verdict,
                level_error_db=float(level or 0.0),
                notes=_row_notes(unit, nulls, after_error is None),
                curves=curves,
            )
        )
    return tuple(rows)


def _row_verdict(
    unit: PlanUnit,
    after: ResidualError | None,
    predicted: ResidualError,
    options: VerifyOptions,
    nulls: NullAudit,
    *,
    level: float | None = None,
) -> str:
    """One row's verdict: in tolerance, limited by nulls, or ordinary residual error."""
    if after is None:
        return VERDICT_NOT_MEASURED
    if options.within(after, level_db=level):
        return VERDICT_IN_TOLERANCE
    if nulls.dominant:
        return VERDICT_NULLS
    return VERDICT_RESIDUAL


def _row_notes(unit: PlanUnit, nulls: NullAudit, unmeasured: bool) -> tuple[str, ...]:
    notes: list[str] = []
    if unmeasured:
        notes.append("not re-measured: this row is the plan's own prediction, not a measurement")
    if unit.is_pair:
        notes.append(
            f"{'+'.join(unit.channels)} share one joint PEQ, so they are scored as the pair's "
            "sum: shape-only, exactly as the multi-sub solve scored them"
        )
    notes.append(
        "shape-only scoring: a measured curve and a target curve have no shared level "
        "reference, so the level is checked against the SPL target instead (level column)"
    )
    notes.extend(nulls.explanation)
    return tuple(notes)


def _boost_left(plan: OptimizerPlan, unit: PlanUnit) -> float:
    """Boost still budgeted for this unit's output, dB (0.0 under the shipped cut-only policy)."""
    entry = plan.by_channel(unit.channels[0])
    used = sum(max(0.0, item.gain_db) for item in entry.filters)
    budget = float((plan.limits or {}).get("max_total_gain_db", 18.0))
    return max(0.0, budget - used)


def _resample(transfer: Any, grid: np.ndarray) -> Any:
    """A curve on ``grid`` (the before grid is the ruler both moments are read against)."""
    from .transfer import TransferFunction

    freqs = np.asarray(transfer.freqs, dtype=float)
    if freqs.size == grid.size and np.allclose(freqs, grid):
        return transfer
    values = np.interp(np.log(grid), np.log(freqs), np.asarray(transfer.magnitude_db, dtype=float))
    return TransferFunction(freqs=grid, magnitude_db=values, samplerate=transfer.samplerate)


def _round_or_none(value: float | None, digits: int = 3) -> float | None:
    if value is None or not math.isfinite(value):
        return None
    return round(float(value), digits)


# =====================================================================================
# §7 the decision: accept, refine, or stop and say why
# =====================================================================================


def pass_key(rows: Sequence[ChannelVerification]) -> tuple[float, float]:
    """A pass's standing: (worst channel, mean channel) shape RMS in dB, both lower-is-better.

    The worst channel decides first because a room is judged by its worst seat-and-output,
    and the mean breaks the ties a single worst number cannot: a pass that leaves the worst
    channel alone but fixes two others is progress, and a pass that shaves the mean by
    making the problem channel worse is not.
    """
    scores = [row.score_db for row in rows if row.measured and math.isfinite(row.score_db)]
    if not scores:
        return (float("nan"), float("nan"))
    return (max(scores), sum(scores) / len(scores))


def _worse(key: tuple[float, float], than: tuple[float, float], *, eps: float = 1e-9) -> bool:
    if key[0] > than[0] + eps:
        return True
    return abs(key[0] - than[0]) <= eps and key[1] > than[1] + eps


def _better(key: tuple[float, float], than: tuple[float, float], *, eps: float = 1e-9) -> bool:
    if key[0] < than[0] - eps:
        return True
    return abs(key[0] - than[0]) <= eps and key[1] < than[1] - eps


def decide(
    rows: Sequence[ChannelVerification],
    *,
    options: VerifyOptions,
    index: int,
    elapsed_s: float,
    best: tuple[float, float] | None = None,
    previous: Mapping[str, float] | None = None,
    slots_left: bool = True,
) -> tuple[str, tuple[str, ...]]:
    """Accept, refine, or stop - with the sentence that says which and why.

    The order is the argument, and every step is a different kind of "enough":

    1. **accept** - every measured row is inside the tolerance, the band bound and the level
       bound.  Nothing else gets a say: a plan that measures flat is done, however
       interesting the residual looked one pass ago.
    2. **rolled back** - this pass measures worse than the best pass so far.  A pass is fitted
       on a measurement, and a measurement has a noise floor: the honest response is to keep
       the better plan and say which one it is, not to ship the noisier one.
    3. **stop, nulls** - every row still off target is null-limited (§3), so another pass
       would spend filters on a dip that cannot be filled.  This is the stop that has to be
       said out loud, and it is stated before the plateau so a room that is *both* is
       described by the stronger reason.
    4. **stop, plateau** - the most any improvable channel moved since the last pass is under
       :attr:`VerifyOptions.min_gain_db`.  Null-limited channels are left out of that maximum
       on purpose: a room whose worst output is a null has plateaued for a *reason*, and the
       report should name the reason rather than the symptom.
    5. **stop, no slots / pass limit / budget** - the loop's own bounds: a Flex HT output has
       ten biquads and an operator has a patience budget, and both belong in the report.
    """
    if not rows or all(row.verdict == VERDICT_NOT_MEASURED for row in rows):
        return DECISION_STOP_NOT_MEASURED, (DECISION_TEXT[DECISION_STOP_NOT_MEASURED],)
    reasons: list[str] = []
    key = pass_key(rows)
    worst = max(rows, key=lambda row: row.score_db)
    reasons.append(
        f"worst channel {worst.name} measures {worst.score_db:.2f} dB RMS against target "
        f"(tolerance {options.accept_rms_db:.2f} dB), mean across channels {key[1]:.2f} dB; "
        f"worst octave band bound {options.accept_band_max_db:.2f} dB"
    )
    measured = [row for row in rows if row.measured]
    if measured and all(row.verdict == VERDICT_IN_TOLERANCE for row in measured):
        reasons.append(DECISION_TEXT[DECISION_ACCEPT])
        return DECISION_ACCEPT, tuple(reasons)
    if best is not None and _worse(key, best):
        reasons.append(
            DECISION_TEXT[DECISION_STOP_ROLLED_BACK]
            + f": worst channel {key[0]:.2f} dB now against {best[0]:.2f} dB before"
        )
        return DECISION_STOP_ROLLED_BACK, tuple(reasons)
    behind = [row for row in measured if row.verdict != VERDICT_IN_TOLERANCE]
    if behind and all(row.null_limited for row in behind):
        for row in behind:
            reasons.append(f"{row.name}: {DECISION_TEXT[DECISION_STOP_NULLS]}")
        return DECISION_STOP_NULLS, tuple(reasons)
    # Some but not all of what is left is a null.  Every stop short of "accept" has to say so:
    # "the loop gave up" and "the room cannot be equalised further" are different advice.
    null_behind = tuple(row.name for row in behind if row.null_limited)
    null_note = (
        f"; null-limited among them, i.e. non-minimum-phase dips no legal filter can fill: "
        f"{', '.join(null_behind)}"
        if null_behind
        else ""
    )
    gains: list[float] = []
    if previous:
        for row in measured:
            if row.verdict != VERDICT_RESIDUAL:
                continue
            was = previous.get(row.name)
            if was is not None:
                gains.append(was - row.score_db)
    if gains and max(gains) < options.min_gain_db:
        reasons.append(
            DECISION_TEXT[DECISION_STOP_PLATEAU]
            + f" (the most any channel still behind moved was {max(gains):+.2f} dB)"
            + null_note
        )
        return DECISION_STOP_PLATEAU, tuple(reasons)
    if not slots_left:
        reasons.append(DECISION_TEXT[DECISION_STOP_NO_SLOTS] + null_note)
        return DECISION_STOP_NO_SLOTS, tuple(reasons)
    if index >= options.max_passes:
        reasons.append(
            DECISION_TEXT[DECISION_STOP_PASS_LIMIT]
            + f" ({index} of {options.max_passes} plans used)"
            + null_note
        )
        return DECISION_STOP_PASS_LIMIT, tuple(reasons)
    if elapsed_s >= options.budget_s:
        reasons.append(
            DECISION_TEXT[DECISION_STOP_BUDGET]
            + f" ({elapsed_s:.1f} s of {options.budget_s:g} s)"
            + null_note
        )
        return DECISION_STOP_BUDGET, tuple(reasons)
    improvable = [row.name for row in measured if row.verdict == VERDICT_RESIDUAL]
    reasons.append(DECISION_TEXT[DECISION_REFINE] + f": {', '.join(improvable) or 'nothing'}")
    return DECISION_REFINE, tuple(reasons)


def slots_left(plan: OptimizerPlan, rows: Sequence[ChannelVerification], config: AppConfig) -> bool:
    """Does any channel that is still behind have PEQ slots to spend?"""
    limit = int(config.optimizer.max_filters_per_output)
    return any(
        row.verdict == VERDICT_RESIDUAL and row.n_filters < limit for row in rows if row.measured
    )


# =====================================================================================
# §8 the loop
# =====================================================================================


def refine_plan(
    plan: OptimizerPlan,
    rows: Sequence[ChannelVerification],
    *,
    after_curves: Mapping[str, Any],
    before_curves: Mapping[str, Any],
    units: Sequence[PlanUnit],
    config: AppConfig,
    options: VerifyOptions,
    index: int,
    sample_rate_hz: int = 48_000,
    levels: Mapping[str, float] | None = None,
) -> OptimizerPlan | None:
    """One more optimiser pass, seeded with the measured post-EQ response, folded into the plan.

    Only the rows with ordinary residual error get work: a null-limited row has nothing to
    fit (the audit already said so) and an in-tolerance row has nothing to gain.  What comes
    back is an ordinary :class:`~minirew.report.OptimizerPlan` - same channels, same write
    table, same report - whose filters are pass 1's plus pass 2's, so one preset carries the
    whole correction and ``minirew report --check`` still passes on it.

    ``None`` means there is nothing to refine: no row that could be helped, or no channel
    whose help would fit inside its remaining slots.
    """
    from .minidsp.config_write import WritePlan

    levels = dict(levels or {})
    by_name = {unit.name: unit for unit in units}
    working = [
        row
        for row in rows
        if row.measured and row.verdict == VERDICT_RESIDUAL and row.name in after_curves
    ]
    if not working:
        return None
    trim_limits = WriteLimits.from_config(config)
    entries = list(plan.channels)
    by_channel = {entry.channel: position for position, entry in enumerate(entries)}
    changed: list[str] = []
    skipped: list[str] = []
    for row in working:
        unit = by_name.get(row.name)
        if unit is None:
            continue
        limit = int(config.optimizer.max_filters_per_output)
        used = len(plan.by_channel(unit.channels[0]).filters)
        if used >= limit:
            skipped.append(f"{row.name}: no PEQ slots left ({used}/{limit})")
            continue
        curve = after_curves[row.name]
        try:
            fit = fit_peq(
                row.name,
                measured=curve,
                target=unit.assignment,
                channel_class=unit.channel_class,
                band_hz=unit.band_hz,
                limits=_narrowed_config(plan, unit, config, remaining=limit - used),
            )
        except MinirewError as exc:
            skipped.append(f"{row.name}: the second pass refused ({exc})")
            continue
        hint = float(fit.metrics.trim_hint_db)
        if not fit.filters and abs(hint) < 0.05:
            skipped.append(f"{row.name}: the second pass found nothing worth a filter")
            continue
        reference = before_curves.get(row.name)
        for leg in unit.channels:
            entry = plan.by_channel(leg)
            filters = (*entry.filters, *fit.filters)
            gain = entry.gain_db
            notes = list(entry.notes)
            owed = -float(levels.get(leg, 0.0))
            if options.refine_level and gain is not None and abs(owed) >= 0.05:
                moved = gain + owed
                clamped = min(max(moved, trim_limits.trim_db[0]), trim_limits.trim_db[1])
                gain = round(clamped, 2)
                notes.append(
                    f"pass {index}: re-measured {-levels.get(leg, 0.0):+.2f} dB off the SPL target, "
                    "so the trim moves by "
                    + (
                        f"{owed:+.2f} dB"
                        if abs(clamped - moved) <= 1e-6
                        else (
                            f"{gain - moved + owed:+.2f} dB of the {owed:+.2f} dB it wanted: "
                            f"the device stops at {clamped:+.2f} dB and the rest is amplifier business"
                        )
                    )
                )
            notes.append(
                f"pass {index}: {len(fit.filters)} filter(s) added, fitted on the *measured* "
                f"post-EQ curve ({len(entry.filters)} + {len(fit.filters)} = {len(filters)} in the box)"
            )
            entries[by_channel[leg]] = replace(
                entry,
                filters=filters,
                gain_db=gain,
                notes=tuple(notes),
                metrics=_repredict(entry.metrics, row, fit, filters),
                curves=_repredict_curves(unit, reference, filters, gain) or entry.curves,
            )
        changed.append(f"{row.name} (+{len(fit.filters)} filter)")
    if not changed:
        return None
    refined = replace(
        plan,
        channels=tuple(entries),
        notes=tuple(plan.notes)
        + (
            f"pass {index}: closed-loop refinement seeded with the measured post-EQ response - "
            + "; ".join(changed)
            + (f"; skipped: {'; '.join(skipped)}" if skipped else ""),
        ),
    )
    return replace(
        refined,
        write_plan=WritePlan.from_mapping(
            refined.to_write_plan_mapping(), source=f"closed-loop pass {index}"
        ).to_mapping(),
    )


def _narrowed_config(
    plan: OptimizerPlan, unit: PlanUnit, config: AppConfig, *, remaining: int
) -> AppConfig:
    """The config a refinement pass sees: this output's *remaining* slots and headroom."""
    entry = plan.by_channel(unit.channels[0])
    boost = sum(max(0.0, item.gain_db) for item in entry.filters)
    cut = -sum(min(0.0, item.gain_db) for item in entry.filters)
    updates: dict[str, Any] = {"max_filters_per_output": max(0, int(remaining))}
    if not config.optimizer.cut_only:
        updates["max_total_gain_db"] = max(0.1, float(config.optimizer.max_total_gain_db) - boost)
    updates["max_total_cut_db"] = max(0.1, float(config.optimizer.max_total_cut_db) - cut)
    return config.model_copy(update={"optimizer": config.optimizer.model_copy(update=updates)})


def _repredict(
    metrics: Mapping[str, Any],
    row: ChannelVerification,
    fit: Any,
    filters: Sequence[PeqFilter],
) -> dict[str, Any]:
    """The composed plan's own numbers: what the whole filter list predicts, not one pass of it.

    ``rms_before_db`` stays the true before (the same measurement the verification is scored
    against), ``rms_after_db`` becomes the prediction of the *composed* filter set, and the
    fitter's per-pass detail is kept under ``last_pass`` so nothing is silently rewritten.
    """
    out = dict(metrics or {})
    before = row.before
    predicted = row.predicted
    out["n_filters"] = len(filters)
    out["total_boost_db"] = round(sum(max(0.0, item.gain_db) for item in filters), 3)
    out["total_cut_db"] = round(sum(min(0.0, item.gain_db) for item in filters), 3)
    if predicted is not None:
        out["rms_before_db"] = round(before.shape_rms_db, 3)
        out["rms_after_db"] = round(predicted.shape_rms_db, 3)
        out["max_after_db"] = round(predicted.shape_peak_db, 3)
        out["band_error_after_db"] = round(predicted.worst_shape_band_max_db, 3)
        out["improvement_db"] = round(before.shape_rms_db - predicted.shape_rms_db, 3)
        out["within_tolerance"] = bool(
            predicted.shape_rms_db <= float(out.get("tolerance_db", 1.5))
        )
    out["composed"] = True
    out["last_pass"] = {
        "filters": len(fit.filters),
        "rms_before_db": round(fit.metrics.rms_before_db, 3),
        "rms_after_db": round(fit.metrics.rms_after_db, 3),
        "trim_hint_db": round(fit.metrics.trim_hint_db, 3),
        "method": fit.metrics.method,
    }
    return out


def _repredict_curves(
    unit: PlanUnit,
    reference: Any,
    filters: Sequence[PeqFilter],
    gain: float | None,
    *,
    sample_rate_hz: int = 48_000,
) -> dict[str, list[float]] | None:
    """Re-plot a refined channel: the pre-EQ measurement, the target, the composed EQ, the result.

    Same four traces a plan's own plot carries (``minirew.report.CURVE_KEYS``), so a refined
    plan's ``report.md`` shows one figure per channel like any other plan - the only thing
    that changed is that the EQ in it is now two passes deep.
    """
    if reference is None:
        return None
    grid = np.asarray(reference.freqs, dtype=float)
    measured = np.asarray(reference.magnitude_db, dtype=float)
    eq = eq_curve_db(grid, filters, sample_rate_hz=sample_rate_hz)
    return decimate(
        grid,
        {
            "measured_db": list(measured),
            "target_db": list(unit.aim(grid)),
            "eq_db": list(eq),
            "corrected_db": list(measured + eq + float(gain or 0.0)),
        },
    )


@dataclass(frozen=True)
class VerificationPass:
    """One round of the loop: a plan, the measurement that checked it, and the decision."""

    index: int
    decision: str
    reasons: tuple[str, ...] = ()
    rows: tuple[ChannelVerification, ...] = ()
    #: The run directory this pass was measured in (``None`` = nothing was measured).
    session: str | None = None
    taken_at: str = ""
    #: Plans in the box at this pass, i.e. how deep the filter list already is.
    filters: int = 0
    #: Whether this pass is the one the report hands back as the plan to load.
    best: bool = False
    #: ``(worst channel, mean channel)`` shape RMS for this pass, dB - see :func:`pass_key`.
    key: tuple[float, float] = (float("nan"), float("nan"))

    @property
    def score_db(self) -> float:
        """Worst channel's deciding number in this pass (dB RMS against target)."""
        return max((row.score_db for row in self.rows), default=float("nan"))

    @property
    def worst_row(self) -> ChannelVerification | None:
        return max(self.rows, key=lambda row: row.score_db, default=None)

    @property
    def measured(self) -> bool:
        return any(row.measured for row in self.rows)

    @property
    def accepted(self) -> bool:
        return self.decision == DECISION_ACCEPT

    @property
    def null_limited(self) -> bool:
        return self.decision == DECISION_STOP_NULLS

    @property
    def level_db(self) -> float:
        """Worst level error left in any channel, dB (the trims' share of the residual)."""
        return max((abs(row.level_error_db) for row in self.rows), default=0.0)

    @property
    def mean_db(self) -> float:
        """Mean channel error in this pass, dB (the tie-break under the worst channel)."""
        return self.key[1]

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "pass": self.index,
            "decision": self.decision,
            "reasons": list(self.reasons),
            "session": self.session,
            "taken_at": self.taken_at,
            "filters": self.filters,
            "best": self.best,
            "worst_channel_db": _round_or_none(self.score_db),
            "mean_channel_db": _round_or_none(self.key[1]),
            "rows": [row.to_json_dict() for row in self.rows],
        }


@dataclass(frozen=True)
class VerificationReport:
    """The whole closed loop: every pass, the plan to load, and why the loop stopped.

    ``plan`` is the plan the loop *recommends* - the best-measuring pass, which is not the
    last one if a pass had to be rolled back.  Everything a reader needs to audit the claim is
    in here: the tolerance it was judged against, the sessions it measured, the per-channel
    before/predicted/after numbers, and the sentence saying why there are no more passes.
    """

    plan: OptimizerPlan
    passes: tuple[VerificationPass, ...] = ()
    decision: str = DECISION_STOP_NOT_MEASURED
    reasons: tuple[str, ...] = ()
    options: VerifyOptions = field(default_factory=VerifyOptions)
    units: tuple[PlanUnit, ...] = ()
    #: The baseline (pre-EQ) session the "before" curves came from.
    session: str = ""
    rig_name: str = ""
    #: Who re-measured, in words (:func:`describe_remeasure`): "a simulation, not a room" and
    #: "three sessions the operator measured" are not the same claim about the world.
    re_measured_by: str = REMEASURE_NOTHING
    started_at: str = ""
    elapsed_s: float = 0.0
    #: Artefacts written by :func:`write_verification`, ``{kind: path}``.
    artifacts: Mapping[str, str] = field(default_factory=dict)

    @property
    def final(self) -> VerificationPass | None:
        return self.passes[-1] if self.passes else None

    @property
    def best(self) -> VerificationPass | None:
        """The pass whose plan the report recommends: the last one that beat the last."""
        return next((entry for entry in reversed(self.passes) if entry.best), None)

    @property
    def accepted(self) -> bool:
        return self.decision == DECISION_ACCEPT

    @property
    def null_limited(self) -> bool:
        """Did a null - a dip no filter can fill - have the last word on this room?"""
        return self.decision == DECISION_STOP_NULLS or any(row.null_limited for row in self.rows)

    @property
    def rows(self) -> tuple[ChannelVerification, ...]:
        """The rows of the plan the loop recommends (the best pass, or the last one)."""
        source = self.best or self.final
        return () if source is None else source.rows

    @property
    def n_passes(self) -> int:
        return len(self.passes)

    @property
    def verdict_text(self) -> str:
        """One sentence: what happened, in the words the report leads with."""
        return {
            DECISION_ACCEPT: "verified: the room measured what the plan promised",
            DECISION_STOP_NULLS: "not fully verified: the residual is a null (non-minimum-phase) "
            "that no filter set in this budget can fill",
            DECISION_STOP_PLATEAU: "stopped at the gains plateau: another pass would cost filters "
            "and buy nothing",
            DECISION_STOP_ROLLED_BACK: "verified after rollback: a later pass measured worse, so "
            "the earlier plan is the one written out",
            DECISION_STOP_PASS_LIMIT: "stopped at the pass limit with the room still off target",
            DECISION_STOP_BUDGET: "stopped at the loop's wall-clock budget with the room still "
            "off target",
            DECISION_STOP_NO_SLOTS: "stopped: the channels still off target have no PEQ slots left",
            DECISION_STOP_NOT_MEASURED: "not verified: nothing was re-measured, so the plan is "
            "still only a prediction",
            DECISION_REFINE: "another pass was planned",
        }.get(self.decision, self.decision)

    def summary(self) -> str:
        """The paragraph a human reads: verdict, why, and what each pass cost and bought."""
        lines = [
            f"closed loop: {self.n_passes} pass(es) in {self.elapsed_s:.1f} s - {self.verdict_text}",
            f"  re-measured by {self.re_measured_by}",
        ]
        for reason in self.reasons:
            lines.append(f"  why: {reason}")
        previous: float | None = None
        best = self.best
        for entry in self.passes:
            move = "" if previous is None else f", mean {previous - entry.mean_db:+.2f} dB"
            lines.append(
                f"  pass {entry.index}: worst channel {entry.score_db:.2f} dB RMS "
                f"(mean {entry.mean_db:.2f}), {entry.filters} filter(s) in the plan{move}"
                f" -> {entry.decision}" + (" <- the plan written out" if entry is best else "")
            )
            previous = entry.mean_db
        return "\n".join(lines)

    def table(self) -> str:
        """The per-channel table of the plan the loop recommends."""
        rows = [
            [
                row.name,
                row.output,
                row.n_filters,
                f"{row.before_db:.2f}",
                "-" if row.predicted is None else f"{row.predicted_db:.2f}",
                "-" if row.after is None else f"{row.after.shape_rms_db:.2f}",
                "-" if row.delta_db is None else f"{row.delta_db:+.2f}",
                "-" if row.after is None else f"{row.improvement_db:+.2f}",
                f"{row.band_max_db:.2f}",
                f"{row.level_error_db:+.2f}",
                row.verdict,
            ]
            for row in self.rows
        ]
        return format_table(
            (
                "channel",
                "out",
                "peq",
                "before",
                "predicted",
                "measured",
                "delta",
                "gain",
                "worst band",
                "level",
                "verdict",
            ),
            rows,
            align="^>>>>>>>>><",
        )

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "schema": VERIFICATION_SCHEMA,
            "generated_at": self.started_at,
            "elapsed_s": round(self.elapsed_s, 3),
            "session": self.session,
            "rig": self.rig_name,
            "re_measured_by": self.re_measured_by,
            "plan": {
                "generated_at": self.plan.generated_at,
                "channels": list(self.plan.channel_names),
                "filters": self.plan.n_filters,
                "passes": self.n_passes,
            },
            "decision": self.decision,
            "verdict": self.verdict_text,
            "reasons": list(self.reasons),
            "options": self.options.to_json_dict(),
            "units": [unit.to_json_dict() for unit in self.units],
            "passes": [entry.to_json_dict() for entry in self.passes],
            "artifacts": dict(self.artifacts),
        }


def _curves_for(store: MeasurementStore | None, units: Sequence[PlanUnit], smoothing: str) -> dict:
    """One merged curve per unit, read from ``store`` (empty when there is no store)."""
    if store is None:
        return {}
    return _merge_per_unit(
        _channel_transfers(store), units, smoothing=smoothing, run_id=store.run_id
    )


def verify_and_iterate(
    session: str | Path | MeasurementStore,
    *,
    config: AppConfig | str | Path | None = None,
    rig: Any = None,
    plan: OptimizerPlan | None = None,
    remeasure: Callable[[OptimizerPlan, int], Any] | None = None,
    options: VerifyOptions | None = None,
    stamp: Any = None,
    position: str | None = None,
    channels: Sequence[str] | None = None,
    timer: Callable[[], float] = time.perf_counter,
) -> VerificationReport:
    """The closed loop: plan, measure, score, decide, refine - until it stops paying.

    ``session`` is the pre-EQ measurement; ``plan`` may be an already-fitted plan to verify
    (otherwise this fits one the way ``minirew optimize`` would).  ``remeasure`` is how the
    loop hears the room back: a :class:`FakeWorldReMeasurer`, a :class:`BackendReMeasurer`, a
    :class:`SessionReMeasurer`, or any callable taking ``(plan, pass_index)`` and returning a
    session - ``None`` means "nothing more will be measured", which leaves the loop with an
    honest *unverified* verdict instead of a confident guess.
    """
    started = timer()
    store = _open(session)
    manifest = store.manifest()
    if rig is None:
        from .rig import Rig, reference_rig

        rig = Rig.from_mapping(manifest["rig"]) if manifest.get("rig") else reference_rig()
    if config is None or isinstance(config, (str, Path)):
        config = AppConfig() if config is None else load_config(config)
    options = options or VerifyOptions.from_config(config)
    if plan is None:
        plan = plan_from_session(
            store,
            config=config,
            rig=rig,
            smoothing=options.smoothing,
            position=position,
            channels=channels,
            stamp=stamp,
        )
    units = units_of(plan, config=config, rig=rig)
    rate = int(getattr(rig, "samplerate", 48_000))
    baseline = _channel_transfers(store)
    before = _merge_per_unit(baseline, units, smoothing=options.smoothing, run_id=store.run_id)

    def predicted_curves(candidate: OptimizerPlan) -> dict[str, Any]:
        """The plan's own prediction, re-run through the legs for every pass."""
        return _predicted_from_transfers(
            baseline,
            units,
            candidate,
            smoothing=options.smoothing,
            sample_rate_hz=rate,
            run_id=store.run_id,
        )

    passes: list[VerificationPass] = []
    best_pass: VerificationPass | None = None
    best_plan = plan
    previous: dict[str, float] = {}
    index = 0
    while True:
        index += 1
        after_store = remeasure(plan, index) if remeasure is not None else None
        after = _curves_for(after_store, units, options.smoothing)
        levels = (
            _unit_levels(spl_error_by_channel(after_store, rig), units)
            if after_store is not None
            else {}
        )
        rows = verify_once(
            plan,
            before=before,
            after=after or None,
            units=units,
            options=options,
            sample_rate_hz=int(getattr(rig, "samplerate", 48_000)),
            levels=levels,
            predicted_curves=predicted_curves(plan),
        )
        elapsed = timer() - started
        key = pass_key(rows)
        decision, reasons = decide(
            rows,
            options=options,
            index=index,
            elapsed_s=elapsed,
            best=None if best_pass is None else best_pass.key,
            previous=previous,
            slots_left=slots_left(plan, rows, config),
        )
        candidate: OptimizerPlan | None = None
        if decision == DECISION_REFINE:
            candidate = refine_plan(
                plan,
                rows,
                after_curves=after,
                before_curves=before,
                units=units,
                config=config,
                options=options,
                index=index + 1,
                sample_rate_hz=int(getattr(rig, "samplerate", 48_000)),
                levels={
                    name: value
                    for unit in units
                    for name, value in ((leg, levels.get(unit.name, 0.0)) for leg in unit.channels)
                },
            )
            if candidate is None:
                decision, reasons = (
                    DECISION_STOP_NO_SLOTS,
                    reasons + ("a further pass would have nothing legal to fit",),
                )
        is_best = (
            math.isfinite(key[0])
            and any(row.measured for row in rows)
            and (best_pass is None or _better(key, best_pass.key))
        )
        entry = VerificationPass(
            index=index,
            decision=decision,
            reasons=reasons,
            rows=rows,
            session=None if after_store is None else str(getattr(after_store, "path", after_store)),
            taken_at=iso_now(),
            filters=plan.n_filters,
            best=is_best,
            key=key,
        )
        passes.append(entry)
        if is_best:
            best_pass, best_plan = entry, plan
        if decision != DECISION_REFINE or candidate is None:
            break
        plan = candidate
        previous = {row.name: row.score_db for row in rows if row.measured}
    return VerificationReport(
        plan=best_plan,
        passes=tuple(passes),
        decision=passes[-1].decision if passes else DECISION_STOP_NOT_MEASURED,
        reasons=passes[-1].reasons if passes else (),
        options=options,
        units=units,
        session=str(store.path),
        rig_name=str(getattr(rig, "name", "")),
        re_measured_by=describe_remeasure(remeasure),
        started_at=iso_now(),
        elapsed_s=timer() - started,
    )


#: Plain-language alias: this is what the ticket calls the closed loop.
closed_loop = verify_and_iterate


# =====================================================================================
# §9 the artefacts: verification.json, verification.md and one figure per channel
# =====================================================================================

#: Schema of ``verification.json``'s own file wrapper (the plan store reads this shape).
VERIFICATION_FILE = ARTIFACT_NAMES["verification"]
VERIFICATION_MARKDOWN = ARTIFACT_NAMES["verification_md"]
VERIFICATION_HTML = ARTIFACT_NAMES["verification_html"]
#: Where the per-channel verification figures go - a sibling of ``plots/``, so
#: ``minirew report --check``'s "one inline <svg> per plot file" rule still holds.
VERIFICATION_DIR = ARTIFACT_NAMES["verification_dir"]

_CSS = """
:root { --ink:#16202c; --muted:#5b6b7c; --line:#d8e0e8; --ok:#1b7f4b; --bad:#b1500b; }
body { font: 14px/1.5 -apple-system, "Segoe UI", Roboto, "DejaVu Sans", sans-serif;
       color: var(--ink); margin: 0 auto 4rem; max-width: 62rem; padding: 1.5rem 1.25rem; }
h1 { font-size: 1.5rem; margin: 0 0 .25rem; }
h2 { font-size: 1.1rem; margin: 2.25rem 0 .5rem; padding-bottom: .25rem;
     border-bottom: 1px solid var(--line); }
p.meta, ul, figcaption { color: var(--muted); }
table { border-collapse: collapse; width: 100%; margin: .5rem 0 1rem;
        font-variant-numeric: tabular-nums; }
th, td { border-bottom: 1px solid var(--line); padding: .3rem .5rem; text-align: left; }
th { background: #f2f6f9; font-weight: 600; }
td.num, th.num { text-align: right; }
.ok { color: var(--ok); } .bad { color: var(--bad); }
figure { margin: 1rem 0; }
svg { max-width: 100%; height: auto; }
pre { background:#f7f9fb; border:1px solid var(--line); padding:.6rem .7rem;
      overflow-x:auto; font-size:.8rem; }
"""


def _fmt(value: float | None, digits: int = 2) -> str:
    return "n/a" if value is None or not math.isfinite(value) else f"{value:.{digits}f}"


def _signed(value: float | None, digits: int = 2) -> str:
    return "n/a" if value is None or not math.isfinite(value) else f"{value:+.{digits}f}"


def verification_svg(row: ChannelVerification, *, subtitle: str = "") -> str:
    """One channel's before / after-against-prediction / PEQ figure, as SVG text ("" if no plot)."""
    if not row.curves or not row.curves.get("freqs") or not plots_available():
        return ""
    title = (
        f"{row.name}: {row.before_db:.2f} -> {row.score_db:.2f} dB RMS against target "
        f"({row.verdict})"
    )
    svg = response_figure_svg(
        row.curves["freqs"],
        row.curves,
        title=title,
        subtitle=subtitle
        or f"output {row.output} · {row.channel_class} · {row.n_filters} filter(s)",
        panels=_VERIFY_PANELS,
    )
    return svg.decode("utf-8")


def render_verification_markdown(report: VerificationReport, *, with_plots: bool = True) -> str:
    """``verification.md``: the verdict, why it stopped, and one section per channel."""
    lines: list[str] = [
        "# Verification",
        "",
        f"`{report.session}`" + (f" · rig `{report.rig_name}`" if report.rig_name else ""),
        "",
        f"**{report.verdict_text}**",
        "",
    ]
    for reason in report.reasons:
        lines.append(f"- {reason}")
    options = report.options
    lines += [
        "",
        f"Judged against {options.accept_rms_db:.2f} dB 1/6-oct in-band RMS, "
        f"{options.accept_band_max_db:.2f} dB worst octave band and "
        f"{options.level_tolerance_db:.2f} dB level, smoothing {options.smoothing}, "
        f"at most {options.max_passes} plan(s) inside {options.budget_s:g} s. "
        f"Re-measured by {report.re_measured_by}.",
        "",
        "## Passes",
        "",
        "| pass | session | filters | worst channel | decision |",
        "| --- | --- | --- | --- | --- |",
    ]
    for entry in report.passes:
        lines.append(
            f"| {entry.index} | `{entry.session or '-'}` | {entry.filters} | "
            f"{_fmt(entry.score_db)} dB | {entry.decision}"
            + (" *(kept)*" if entry.best else "")
            + " |"
        )
    lines += ["", "## Channels", "", _markdown_table(_SUMMARY_COLUMNS, _summary_rows(report)), ""]
    for row in report.rows:
        lines += [
            f"### {row.name}",
            "",
            f"Output {row.output} · {row.channel_class} · {row.n_filters} filter(s) · "
            f"scored {row.score_kind}-only over "
            f"{row.before.band_hz[0]:g}-… Hz (band `{row.before.band_hz[0]:g}-{row.before.band_hz[1]:g}`)",
            "",
            f"- before: **{_fmt(row.before_db)} dB** RMS, peak "
            f"{_fmt(row.before.peak_db)} dB at {row.before.peak_hz:g} Hz",
        ]
        if row.predicted is not None:
            lines.append(
                f"- the plan predicted: {_fmt(row.predicted_db)} dB RMS, worst octave band "
                f"{_fmt(row.band_max_db)} dB"
            )
        if row.after is not None:
            lines += [
                f"- re-measured: **{_fmt(row.after.shape_rms_db)} dB** "
                f"RMS ({_signed(row.delta_db)} dB against the prediction), "
                f"{_signed(row.improvement_db)} dB better than before",
                f"- level left: {_signed(row.level_error_db)} dB "
                f"(tolerance {options.level_tolerance_db:g} dB)",
            ]
        else:
            lines.append("- re-measured: nothing - this row is still only a prediction")
        if row.nulls.dips:
            lines += ["", "Dips below the target, and what can be done about them:", ""]
            for dip in row.nulls.dips:
                lines.append(
                    f"- {dip.freq_hz:g} Hz, {dip.depth_db:.1f} dB deep, "
                    f"{dip.width_oct:.2f} octave wide (Q {dip.implied_q:.1f}): {dip.why or 'equalisable'}"
                )
        if row.notes:
            lines += ["", "Notes:", ""]
            lines += [f"- {note}" for note in row.notes]
        if with_plots:
            lines += ["", f"![{row.name}](<{VERIFICATION_DIR}/{row.name}.svg>)", ""]
    band_rows = _band_section(report)
    if band_rows:
        lines += ["", "## Worst deviation per octave band", ""] + band_rows
    return "\n".join(lines).rstrip() + "\n"


def _markdown_table(columns: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    out = ["| " + " | ".join(columns) + " |", "| " + " | ".join("---" for _ in columns) + " |"]
    out += ["| " + " | ".join(cell for cell in row) + " |" for row in rows]
    return "\n".join(out)


_SUMMARY_COLUMNS = (
    "channel",
    "out",
    "peq",
    "before dB",
    "predicted dB",
    "measured dB",
    "delta dB",
    "gain dB",
    "worst band dB",
    "level dB",
    "verdict",
)


def _summary_rows(report: VerificationReport) -> list[list[str]]:
    rows: list[list[str]] = []
    for row in report.rows:
        after = None if row.after is None else row.after.shape_rms_db
        rows.append(
            [
                row.name,
                str(row.output),
                str(row.n_filters),
                _fmt(row.before_db),
                _fmt(row.predicted_db),
                _fmt(after),
                _signed(row.delta_db),
                _signed(row.improvement_db),
                _fmt(row.band_max_db),
                _signed(row.level_error_db),
                row.verdict,
            ]
        )
    return rows


def _band_section(report: VerificationReport) -> list[str]:
    """The per-octave-band table for the plan the loop recommends (the max-deviation view)."""
    out: list[str] = []
    for row in report.rows:
        error = row.after if row.after is not None else row.predicted
        if error is None or not error.bands:
            continue
        out += [
            f"**{row.name}**",
            "",
            _markdown_table(
                ("band", "centre Hz", "mean dB", "rms dB", "max dB"),
                [
                    [
                        f"{band.low_hz:g}-{band.high_hz:g}",
                        f"{band.centre_hz:g}",
                        _signed(band.mean_db),
                        _fmt(band.shape_rms_db),
                        _fmt(band.shape_max_db),
                    ]
                    for band in error.bands
                ],
            ),
            "",
        ]
    return out


def render_verification_html(
    report: VerificationReport, *, inline_svg: Mapping[str, str] | None = None
) -> str:
    """``verification.html``: the same document, self-contained and printable."""
    inline = dict(inline_svg or {})
    body = [
        "<!doctype html>",
        "<html><head><meta charset='utf-8'>",
        "<title>Verification</title>",
        f"<style>{_CSS}</style></head><body>",
    ]
    body += ["<h1>Verification</h1>"]
    meta = f"<p class='meta'>{report.session}"
    if report.rig_name:
        meta += f" · rig {report.rig_name}"
    meta += "</p>"
    body.append(meta)
    kind = "ok" if report.accepted else "bad"
    body.append(f"<p class='{kind}'><strong>{report.verdict_text}</strong></p><ul>")
    body += [f"<li>{reason}</li>" for reason in report.reasons]
    body.append("</ul>")
    body.append(
        f"<p class='meta'>Judged against {report.options.accept_rms_db:.2f} dB in-band RMS, "
        f"{report.options.accept_band_max_db:.2f} dB worst octave band and "
        f"{report.options.level_tolerance_db:.2f} dB level.</p>"
    )
    body.append("<h2>Passes</h2>")
    body.append(
        _html_table(
            ("pass", "session", "filters", "worst channel dB", "decision"),
            [
                [
                    str(entry.index),
                    entry.session or "-",
                    str(entry.filters),
                    _fmt(entry.score_db),
                    entry.decision + (" (kept)" if entry.best else ""),
                ]
                for entry in report.passes
            ],
        )
    )
    body.append("<h2>Channels</h2>")
    body.append(_html_table(_SUMMARY_COLUMNS, _summary_rows(report)))
    for row in report.rows:
        body.append(f"<h2>{row.name}</h2>")
        facts = [
            f"before {_fmt(row.before_db)} dB RMS",
            "predicted " + _fmt(row.predicted_db) + " dB",
            "re-measured "
            + (
                _fmt(row.after.shape_rms_db) + f" dB ({_signed(row.delta_db)} vs predicted)"
                if row.after is not None
                else "not measured"
            ),
            f"worst octave band {_fmt(row.band_max_db)} dB",
            f"level left {_signed(row.level_error_db)} dB",
            f"verdict {row.verdict}",
        ]
        body.append("<ul>" + "".join(f"<li>{fact}</li>" for fact in facts) + "</ul>")
        if row.nulls.dips:
            body.append("<ul>")
            body += [
                f"<li>{dip.freq_hz:g} Hz, {dip.depth_db:.1f} dB, {dip.width_oct:.2f} oct: "
                f"{dip.why or 'equalisable'}</li>"
                for dip in row.nulls.dips
            ]
            body.append("</ul>")
        svg = inline.get(row.name)
        if svg:
            body.append(f"<figure>{svg}<figcaption>{row.name}</figcaption></figure>")
    body.append("</body></html>")
    return "\n".join(body)


def _html_table(columns: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    head = "".join(f"<th>{cell}</th>" for cell in columns)
    body = "".join("<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows)
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def write_verification(
    report: VerificationReport,
    out: str | Path = ".",
    *,
    template: str | Path | None = None,
    plots: bool = True,
    formats: Sequence[str] = ("md", "html"),
    config: AppConfig | None = None,
) -> dict[str, Path]:
    """Write the plan's artefacts *and* the verification of them, into one directory.

    The plan artefacts come first (:func:`minirew.report.write_artifacts`), because the
    recommended plan is the thing an operator loads; ``verification.json``/``.md`` and the
    per-channel figures come after and are what makes the plan's claim checkable.  With a
    ``template`` the Flex HT preset is written from the refined plan too, so the file an
    operator flashes is the verified one.
    """
    from .util import write_json

    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    artifacts = write_artifacts(
        report.plan, out, template=template, plots=plots, formats=formats, config=config
    )
    paths: dict[str, Path] = {}
    for name, path in artifacts.paths.items():
        paths[name] = path

    svgs: dict[str, str] = {}
    if plots and plots_available():
        plot_dir = out / VERIFICATION_DIR
        plot_dir.mkdir(parents=True, exist_ok=True)
        for row in report.rows:
            svg = verification_svg(row)
            if not svg:
                continue
            svgs[row.name] = svg
            path = plot_dir / f"{row.name}.svg"
            path.write_text(svg, encoding="utf-8")
            paths[f"verify-plot:{row.name}"] = path

    formats = [str(fmt).lower().lstrip(".") for fmt in formats]
    if "md" in formats or "markdown" in formats:
        path = out / VERIFICATION_MARKDOWN
        path.write_text(
            render_verification_markdown(report, with_plots=bool(svgs)), encoding="utf-8"
        )
        paths["verification-markdown"] = path
    if "html" in formats:
        path = out / VERIFICATION_HTML
        path.write_text(render_verification_html(report, inline_svg=svgs), encoding="utf-8")
        paths["verification-html"] = path

    payload = report.to_json_dict()
    payload["artifacts"] = {key: str(value) for key, value in sorted(paths.items())}
    payload["plan_artifacts"] = artifacts.to_json_dict()
    verification_path = out / VERIFICATION_FILE
    write_json(verification_path, payload)
    paths["verification"] = verification_path
    return paths


def read_verification(path: str | Path) -> dict[str, Any]:
    """Read a ``verification.json`` (a directory or the file itself)."""
    source = Path(path)
    if source.is_dir():
        source = source / VERIFICATION_FILE
    if not source.is_file():
        raise PlanningError(f"no verification document at {source}")
    document = json.loads(source.read_text(encoding="utf-8"))
    if str(document.get("schema", "")) != VERIFICATION_SCHEMA:
        raise PlanningError(
            f"{source}: schema {document.get('schema')!r} is not {VERIFICATION_SCHEMA!r}"
        )
    return document


# =====================================================================================
# §10 entry point
# =====================================================================================


def verify_session(
    session: str | Path | MeasurementStore,
    *,
    out: str | Path | None = None,
    template: str | Path | None = None,
    plots: bool = True,
    config: AppConfig | str | Path | None = None,
    rig: Any = None,
    plan: OptimizerPlan | None = None,
    remeasure: Callable[[OptimizerPlan, int], Any] | None = None,
    options: VerifyOptions | None = None,
    stamp: Any = None,
    position: str | None = None,
    channels: Sequence[str] | None = None,
    timer: Callable[[], float] = time.perf_counter,
) -> VerificationReport:
    """Run the closed loop and (when ``out`` is given) write the plan and its verification.

    This is what ``minirew verify --session DIR`` calls; it is a thin composition of
    :func:`verify_and_iterate` and :func:`write_verification` so a library caller gets the
    same artefacts the CLI writes.  Note that a written plan's artefacts *are* the plan the
    loop recommends, so ``minirew report --check DIR`` and ``minirew xml write`` see the
    verified filter list, not the first guess.
    """
    report = verify_and_iterate(
        session,
        config=config,
        rig=rig,
        plan=plan,
        remeasure=remeasure,
        options=options,
        stamp=stamp,
        position=position,
        channels=channels,
        timer=timer,
    )
    if out is not None:
        resolved = load_config(config) if isinstance(config, (str, Path)) else config
        paths = write_verification(report, out, template=template, plots=plots, config=resolved)
        report = replace(report, artifacts={key: str(value) for key, value in paths.items()})
    return report
