"""The constrained PEQ fitting engine: which biquads a channel gets, and why.

This is the core of the product (``mini-lu3.3``): given a smoothed measured response and a
target curve, choose *up to N* peaking biquads - ``(frequency, Q, gain)`` - that make the
channel match the target, subject to every limit the device and the operator impose.  The
objective, the limits and the algorithm are written up in ``docs/optimizer-peq.md``; this
docstring is the short version, and the tests in ``tests/test_optimizer_peq.py`` are the
long one.

Why "constrained" is the whole problem: an unconstrained curve fit will happily spend ten
filters on one deep null, land a 20 kHz bell on a satellite whose crossover stops at 100 Hz,
and buy a 3 dB improvement with +14 dB of boost that the amplifier then clips.  Every stage
of the engine therefore answers to a bound:

* **band per channel class** - satellites 20 Hz-20 kHz, subwoofers 10-200 Hz
  (:attr:`PeqLimits.band_hz`), intersected with the frequency range the device can store;
* **Q bounds** (0.1-10 by default, :attr:`PeqLimits.min_q`/:attr:`PeqLimits.max_q`);
* **per-filter and total gain limits**, and the **total cut** limit
  (:attr:`PeqLimits.max_total_gain_db`, :attr:`PeqLimits.max_total_cut_db`);
* **cut-only mode** (:attr:`PeqLimits.cut_only`, on by default): no positive gain, because
  boost is what spends headroom;
* **the null rule** (:class:`NullPolicy`): a dip above ~300 Hz, or deeper than ~12 dB, is a
  room null and the fitter is told to stop chasing it.

The algorithm is three stages, each of which leaves a legal answer behind:

1. **candidate detection** - peaks and valleys of the current residual, found with
   ``scipy.signal.find_peaks`` with a 1/6-octave minimum separation; a valley's half-prominence
   width gives the candidate's initial Q, its prominence the initial gain.
2. **greedy headroom-aware selection** - one filter at a time: score every candidate by the
   objective it would buy *after* a gain-only refit of the whole set, take the best, keep it
   only if it pays for the filter slot it spent (:attr:`FitOptions.count_penalty_db2`).  This
   is the stage that always yields a valid answer, and the stage that refuses to spend boost
   it has no budget left for.
3. **constrained refinement** - ``scipy.optimize.least_squares`` (TRF, bounded) over
   frequency, Q and gain jointly, followed by a hard projection of the summed-gain budgets.
   If the refinement fails, misbehaves or runs past the per-channel time budget, the greedy
   answer is what gets returned - that is the fallback, not an error path.

The magnitude model in :func:`eq_curve_db` is the same RBJ peaking arithmetic
:func:`minirew.minidsp.biquads.peaking` uses, so the predicted post-EQ curve *is* the curve
the Flex HT will run once the plan is written (``tests/test_optimizer_peq.py`` checks the two
agree to 1e-6 dB), and nothing is optimised against a curve the device cannot produce.

    from minirew.optimizer import fit_peq

    plan = fit_peq("L", measured=tf.magnitude_db, target=curve.evaluate(tf.freqs),
                   freqs=tf.freqs, channel_class="satellite")
    plan.filters                       # the up-to-N biquads, all inside the limits
    plan.metrics.rms_after_db          # what the residual cost after the EQ
    plan.metrics.headroom_margin_db    # boost budget the plan left unspent
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from typing import Any, Final

import numpy as np
from scipy.optimize import least_squares
from scipy.signal import find_peaks, peak_prominences, peak_widths

from ..calibration import interpolate_log
from ..config import OptimizerLimits
from ..errors import PeqFitError
from ..minidsp.biquads import Biquad, peaking
from ..target import ChannelClass
from ..transfer import normalize_smoothing, smooth_fractional_octave
from ..util import logspace_freqs

__all__ = [
    "CHANNEL_BANDS",
    "DEFAULT_SAMPLE_RATE_HZ",
    "PLAN_SCHEMA",
    "ChannelInput",
    "FitMetrics",
    "FitOptions",
    "NullPolicy",
    "PeqFilter",
    "PeqLimits",
    "PeqPlan",
    "PlanSet",
    "eq_curve_db",
    "eq_response",
    "fit_peq",
    "fit_plan",
]

#: Sample rate the biquads are designed at (the Flex HT's only rate, docs/minidsp-xml.md §2).
DEFAULT_SAMPLE_RATE_HZ: Final = 48_000
#: The default equalisation band of each channel class, before the device's range narrows it.
CHANNEL_BANDS: Final[dict[str, tuple[float, float]]] = {
    "satellite": (20.0, 20_000.0),
    "subwoofer": (10.0, 200.0),
}
#: Schema tag of a plan's JSON form (``mini-lu3.6`` writes these out; pin the tag).
PLAN_SCHEMA: Final = "minirew-peq-plan/1"
#: Minimum span of a fit band, in octaves: below this there is nothing to fit.
MIN_BAND_OCTAVES: Final = 1.0 / 6.0
#: The fitter's own Q ceiling, tighter than the device's 20 (``docs/optimizer-peq.md`` §3).
POLICY_MAX_Q: Final = 10.0


# =====================================================================================
# limits
# =====================================================================================


@dataclass(frozen=True, slots=True)
class NullPolicy:
    """When a dip in the curve is a room null, i.e. not this channel's problem.

    A dip that is narrow, high or deep is destructive interference between the room's modes
    and the direct sound: it moves when the listener moves, and a peaking filter that cuts
    15 dB at 2 kHz to fill it spends two slots, adds group delay where the ear is most
    sensitive and still leaves a null a centimetre away.  So the fitter is told which dips
    do not count:

    * a dip above :attr:`max_hz` (300 Hz: below that, room modes are broad and real);
    * a dip deeper than :attr:`max_depth_db` (12 dB anywhere - the crossover, the mic's
      position or a speaker boundary effect that EQ does not fix);
    * a dip shallower than :attr:`min_prominence_db` is not worth a slot either, but it is
      also not suppressed: it is just too small to bother with.

    A suppressed dip keeps :attr:`weight` of its influence on the objective instead of full
    weight, which is what stops the fitter spending its filter budget next to it.
    """

    #: Above this frequency a dip is a null: only the *peaks* around it get treated.
    max_hz: float = 300.0
    #: Deeper than this a dip is a null wherever it sits.
    max_depth_db: float = 12.0
    #: Dips shallower than this are not offered as candidates at all.
    min_prominence_db: float = 1.0
    #: Residual weight left for a suppressed dip, ``0`` (ignore it) to ``1`` (treat as usual).
    weight: float = 0.1

    def __post_init__(self) -> None:
        if self.max_hz <= 0.0:
            raise PeqFitError("NullPolicy.max_hz must be above 0 Hz")
        if self.max_depth_db <= 0.0:
            raise PeqFitError("NullPolicy.max_depth_db must be above 0 dB")
        if self.min_prominence_db < 0.0:
            raise PeqFitError("NullPolicy.min_prominence_db must not be negative")
        if not 0.0 <= self.weight <= 1.0:
            raise PeqFitError(f"NullPolicy.weight must be within 0..1, got {self.weight:g}")

    def is_null(self, freq_hz: float, depth_db: float) -> bool:
        """Is a dip of ``depth_db`` at ``freq_hz`` a null under this rule?

        A null may not be *boosted*: either it is high enough that no room correction should
        chase it, or it is deep enough that no filter of the budget available fills it.
        """
        return freq_hz > self.max_hz or depth_db >= self.max_depth_db

    def is_deep(self, depth_db: float) -> bool:
        """Is a dip too deep to fix, wherever it sits?  Those stop counting in the objective.

        Only the deep ones are discounted in the weights: a 2 dB dip above 300 Hz is still
        worth fixing by cutting the peaks around it, and pretending it is not there would
        throw away most of the treble.  A 15 dB hole is not worth a filter, and leaving it
        in the objective spends the whole budget around it.
        """
        return depth_db >= self.max_depth_db

    def to_json_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class PeqFilter:
    """One peaking biquad as the optimiser states it: ``(freq_hz, Q, gain_db)``.

    This is the vocabulary every other layer of minirew already speaks -
    :class:`minirew.minidsp.config_write.PeqPlan` takes exactly these three numbers, and
    :func:`minirew.minidsp.biquads.peaking` designs the coefficients from them - so a plan
    needs no adapter to become a preset.
    """

    freq_hz: float
    q: float
    gain_db: float
    #: What the filter was fitted for: ``cut`` (too loud), ``boost`` (too quiet).
    purpose: str = "cut"

    def __post_init__(self) -> None:
        object.__setattr__(self, "freq_hz", float(self.freq_hz))
        object.__setattr__(self, "q", float(self.q))
        object.__setattr__(self, "gain_db", float(self.gain_db))
        if not math.isfinite(self.freq_hz) or self.freq_hz <= 0.0:
            raise PeqFitError(f"a PEQ filter needs a frequency above 0 Hz, got {self.freq_hz!r}")
        if not math.isfinite(self.q) or self.q <= 0.0:
            raise PeqFitError(f"a PEQ filter needs a Q above 0, got {self.q!r}")
        if not math.isfinite(self.gain_db):
            raise PeqFitError(f"a PEQ filter needs a finite gain, got {self.gain_db!r}")

    @property
    def is_boost(self) -> bool:
        return self.gain_db > 0.0

    @property
    def magnitude_db(self) -> float:
        """How far this filter moves the curve at its own centre, ignoring the sign."""
        return abs(self.gain_db)

    def gain_db_at(self, freq_hz: float, *, sample_rate_hz: int = DEFAULT_SAMPLE_RATE_HZ) -> float:
        """This filter's own contribution at ``freq_hz`` in dB (0.0 far from its centre)."""
        return float(eq_curve_db([float(freq_hz)], (self,), sample_rate_hz=sample_rate_hz)[0])

    def to_biquad(self, *, sample_rate_hz: int = DEFAULT_SAMPLE_RATE_HZ) -> Biquad:
        """The device's five words for this filter, via the shipped biquad codec."""
        return peaking(self.freq_hz, self.q, self.gain_db, sample_rate_hz=sample_rate_hz)

    def to_mapping(self) -> dict[str, Any]:
        """The ``[[channel.peq]]`` table ``minirew xml write`` reads."""
        return {
            "freq_hz": round(self.freq_hz, 3),
            "q": round(self.q, 4),
            "gain_db": round(self.gain_db, 3),
            "type": "PK",
        }

    def to_json_dict(self) -> dict[str, Any]:
        out = self.to_mapping()
        out["purpose"] = self.purpose
        return out


@dataclass(frozen=True, slots=True)
class PeqLimits:
    """Every bound a fitted filter set has to stay inside, resolved for one channel.

    Two different authorities are in here and the fields keep them apart.
    :attr:`device` (the config's ``[optimizer]`` section, :class:`~minirew.config.OptimizerLimits`)
    is what the Flex HT can store at all; the rest is the *policy* - the operator's
    narrower band, the cut-only decision, the null rule, the headroom budget.  A filter is
    legal only if it satisfies both, which is why :meth:`reject_reason` asks the device
    first: a plan the writer would refuse is not an answer.

    Build one with :meth:`from_config` (a config, or its ``[optimizer]`` section) or
    :meth:`default` (the shipped defaults, no config needed).
    """

    #: Band this channel is equalised over (per channel class, before :attr:`device` narrows it).
    band_hz: tuple[float, float] = CHANNEL_BANDS["satellite"]
    #: How many biquads this channel may spend.
    max_filters: int = 10
    #: Q bounds the fitter may use.
    min_q: float = 0.1
    max_q: float = 10.0
    #: Per-filter gain bounds as the device allows them; :attr:`cut_only` narrows the top.
    min_gain_db: float = -12.0
    max_gain_db: float = 12.0
    #: Summed positive gain this channel may spend (the headroom budget, ``[optimizer]``).
    max_total_gain_db: float = 18.0
    #: Summed cut, the mirror bound: a wall of cuts is a level problem, not an EQ plan.
    max_total_cut_db: float = 36.0
    #: Never design a boost (the shipped policy: boost spends headroom).
    cut_only: bool = True
    #: Stop when the residual is already this close to target (``target_tolerance_db``).
    tolerance_db: float = 1.5
    #: Refuse to equalise a band further off target than this (``max_target_error_db``).
    give_up_beyond_db: float = 18.0
    #: Wall-clock budget for this channel's fit; the fitter degrades instead of overrunning.
    time_budget_s: float = 1.5
    #: Sample rate the biquads get designed at.
    sample_rate_hz: int = DEFAULT_SAMPLE_RATE_HZ
    #: Which dips do not count.
    null: NullPolicy = field(default_factory=NullPolicy)
    #: The config section the device bounds came from, if any.
    device: OptimizerLimits | None = None
    #: Where the bounds came from, for the report ("config: [optimizer]" / "built-in defaults").
    source: str = "built-in defaults"

    def __post_init__(self) -> None:
        low, high = float(self.band_hz[0]), float(self.band_hz[1])
        if not 0.0 < low < high:
            raise PeqFitError(f"band_hz must satisfy 0 < low < high, got {self.band_hz!r}")
        object.__setattr__(self, "band_hz", (low, high))
        if not 0.0 < self.min_q < self.max_q:
            raise PeqFitError(f"need 0 < min_q < max_q, got {self.min_q:g}..{self.max_q:g}")
        if self.min_gain_db >= 0.0:
            raise PeqFitError("min_gain_db must be below 0 dB (it bounds the cuts)")
        if self.max_gain_db <= 0.0:
            raise PeqFitError("max_gain_db must be above 0 dB (it bounds the boosts)")
        if self.max_total_gain_db <= 0.0 or self.max_total_cut_db <= 0.0:
            raise PeqFitError("the summed-gain budgets must be above 0 dB")
        if int(self.max_filters) < 0:
            raise PeqFitError("max_filters must not be negative")

    # -- constructors ---------------------------------------------------------

    @classmethod
    def default(
        cls, channel_class: str | ChannelClass = "satellite", **overrides: Any
    ) -> PeqLimits:
        """The shipped limits for a channel class, with keyword overrides.

        No config file needed, which is what makes the fitter usable - and testable - on a
        bare measurement: the defaults *are* the shipped ``[optimizer]`` section.
        """
        return cls.from_config(
            OptimizerLimits(), channel_class=channel_class, source="built-in defaults", **overrides
        )

    @classmethod
    def from_config(
        cls,
        config: OptimizerLimits | Any,
        *,
        channel_class: str | ChannelClass = "satellite",
        band_hz: tuple[float, float] | None = None,
        source: str = "config: [optimizer]",
        **overrides: Any,
    ) -> PeqLimits:
        """Resolve the limits for one channel from a config (or its ``[optimizer]`` section).

        ``max_filters_per_output`` is a device limit and binds even when a caller also
        passes ``max_filters``: ten slots is ten slots, and asking for more is a config bug
        the device would silently ignore.
        """
        optimizer: Any = getattr(config, "optimizer", config)
        if not isinstance(optimizer, OptimizerLimits):
            raise PeqFitError(
                "PeqLimits.from_config needs an AppConfig or its [optimizer] section, "
                f"got {type(config).__name__}"
            )
        klass = ChannelClass.parse(channel_class)
        band = tuple(float(v) for v in (band_hz or optimizer.band_for(klass)))
        cuts_only = bool(overrides.pop("cut_only", optimizer.cut_only))
        asked = int(overrides.pop("max_filters", optimizer.max_filters_per_output))
        return cls(
            band_hz=band,  # type: ignore[arg-type]
            # ten slots is ten slots: asking for more than the device has is a config bug the
            # box would silently ignore, so the device number binds even an explicit override.
            max_filters=min(asked, int(optimizer.max_filters_per_output)),
            min_q=float(overrides.pop("min_q", optimizer.min_q)),
            # The device stores Q up to 20; the fitter's own ceiling is 10 (docs/optimizer-peq.md
            # §3), because a Q above that is a notch and a notch is not what room correction
            # is for.  An explicit max_q= overrides both.
            max_q=float(overrides.pop("max_q", min(optimizer.max_q, POLICY_MAX_Q))),
            min_gain_db=float(overrides.pop("min_gain_db", optimizer.min_gain_db)),
            max_gain_db=float(overrides.pop("max_gain_db", optimizer.max_gain_db)),
            max_total_gain_db=float(
                overrides.pop("max_total_gain_db", optimizer.max_total_gain_db)
            ),
            max_total_cut_db=float(overrides.pop("max_total_cut_db", optimizer.max_total_cut_db)),
            cut_only=cuts_only,
            tolerance_db=float(overrides.pop("tolerance_db", optimizer.target_tolerance_db)),
            give_up_beyond_db=float(
                overrides.pop("give_up_beyond_db", optimizer.max_target_error_db)
            ),
            time_budget_s=float(overrides.pop("time_budget_s", optimizer.time_budget_s)),
            sample_rate_hz=int(overrides.pop("sample_rate_hz", DEFAULT_SAMPLE_RATE_HZ)),
            null=overrides.pop(
                "null", NullPolicy(optimizer.null_max_hz, optimizer.null_max_depth_db)
            ),
            device=optimizer,
            source=source,
            **overrides,
        )

    # -- derived bounds -------------------------------------------------------

    @property
    def gain_hi(self) -> float:
        """The top of the gain range the fitter may use (0 dB in cut-only mode)."""
        return 0.0 if self.cut_only else float(self.max_gain_db)

    @property
    def gain_lo(self) -> float:
        """The bottom of the gain range the fitter may use (the deepest cut)."""
        return float(self.min_gain_db)

    @property
    def boost_budget_db(self) -> float:
        """Summed positive gain this channel may spend; ``0.0`` when cut-only."""
        return 0.0 if self.cut_only else float(self.max_total_gain_db)

    @property
    def device_band_hz(self) -> tuple[float, float]:
        """The frequency range the device can store at all."""
        if self.device is None:
            return self.band_hz
        return float(self.device.min_frequency_hz), float(self.device.max_frequency_hz)

    @property
    def fit_band_hz(self) -> tuple[float, float]:
        """Where a filter may sit: the class band narrowed by the device's range."""
        low = max(self.band_hz[0], self.device_band_hz[0])
        high = min(self.band_hz[1], self.device_band_hz[1])
        if not low < high:
            raise PeqFitError(
                f"the equalisation band {self.band_hz[0]:g}-{self.band_hz[1]:g} Hz and the "
                f"device range {self.device_band_hz[0]:g}-{self.device_band_hz[1]:g} Hz do not "
                "overlap; check [optimizer] max_frequency_hz against the channel's crossover"
            )
        return low, high

    # -- the one place the bounds are enforced -------------------------------

    def reject_reason(self, filter: PeqFilter | tuple[float, float, float]) -> str | None:
        """Why this filter is not allowed, or ``None`` when it is.

        Checked in order of who would refuse: the device (a filter it cannot store is not a
        plan, it is a preset the box ignores), then the operator's policy.
        """
        f = filter if isinstance(filter, PeqFilter) else PeqFilter(*filter)
        kind = "peaking"
        if self.device is not None:
            reason = self.device.reject_reason(
                kind=kind, frequency_hz=f.freq_hz, gain_db=f.gain_db, q=f.q
            )
            if reason:
                return f"device: {reason}"
        low, high = self.fit_band_hz
        if not low <= f.freq_hz <= high:
            return (
                f"frequency {f.freq_hz:g} Hz is outside the equalisation band {low:g}-{high:g} Hz"
            )
        if f.q < self.min_q or f.q > self.max_q:
            return f"Q {f.q:g} is outside {self.min_q:g}-{self.max_q:g}"
        if f.gain_db > self.gain_hi + 1e-9:
            if self.cut_only:
                return f"gain {f.gain_db:+g} dB is a boost and cut_only is set"
            return f"gain {f.gain_db:+g} dB is above the per-filter limit {self.gain_hi:g} dB"
        if f.gain_db < self.gain_lo - 1e-9:
            return f"gain {f.gain_db:+g} dB is below the per-filter limit {self.gain_lo:g} dB"
        return None

    def plan_problems(self, filters: Iterable[PeqFilter]) -> tuple[str, ...]:
        """Everything wrong with a whole filter set: per-filter bounds, count and sums.

        The summed-gain checks are the headroom ones: :attr:`max_total_gain_db` is what the
        amplifier still has to work with after the EQ, :attr:`max_total_cut_db` is the
        guard against ten filters that add up to a wall of cut.
        """
        problems: list[str] = []
        kept: list[PeqFilter] = []
        for index, f in enumerate(filters, start=1):
            reason = self.reject_reason(f)
            if reason:
                problems.append(
                    f"filter {index} ({f.freq_hz:g} Hz, Q {f.q:g}, {f.gain_db:+g} dB): {reason}"
                )
            else:
                kept.append(f)
        if len(kept) > self.max_filters:
            problems.append(
                f"{len(kept)} filters, over this channel's budget of {self.max_filters}"
            )
        if self.device is not None and len(kept) > self.device.max_filters_per_output:
            problems.append(
                f"{len(kept)} filters, over the device's {self.device.max_filters_per_output} slots"
            )
        boost = sum(f.gain_db for f in kept if f.gain_db > 0.0)
        if boost > self.boost_budget_db + 1e-6:
            problems.append(
                f"summed boost {boost:.1f} dB is over the {self.boost_budget_db:g} dB headroom budget"
            )
        cut = sum(f.gain_db for f in kept if f.gain_db < 0.0)
        if cut < -(self.max_total_cut_db + 1e-6):
            problems.append(
                f"summed cut {abs(cut):.1f} dB is over the {self.max_total_cut_db:g} dB cut budget"
            )
        return tuple(problems)

    def assert_valid(self, filters: Iterable[PeqFilter]) -> None:
        """Raise :class:`~minirew.errors.PeqFitError` unless every filter is inside the limits.

        The fitter calls this on its own answer: an out-of-bounds result is a bug in the
        engine rather than bad data, and saying so loudly is cheaper than a preset that
        ``minirew xml write`` then refuses.
        """
        problems = self.plan_problems(filters)
        if problems:
            raise PeqFitError(
                "the fitted filter set breaks its own limits", problems=list(problems)
            )

    def to_json_dict(self) -> dict[str, Any]:
        """The limits as a report sees them - the numbers, not the config object."""
        out: dict[str, Any] = {
            "band_hz": [self.band_hz[0], self.band_hz[1]],
            "fit_band_hz": [self.fit_band_hz[0], self.fit_band_hz[1]],
            "max_filters": int(self.max_filters),
            "q_range": [self.min_q, self.max_q],
            "gain_range_db": [self.gain_lo, self.gain_hi],
            "max_total_gain_db": self.max_total_gain_db,
            "max_total_cut_db": self.max_total_cut_db,
            "cut_only": self.cut_only,
            "boost_budget_db": self.boost_budget_db,
            "tolerance_db": self.tolerance_db,
            "give_up_beyond_db": self.give_up_beyond_db,
            "time_budget_s": self.time_budget_s,
            "sample_rate_hz": int(self.sample_rate_hz),
            "null": self.null.to_json_dict(),
            "source": self.source,
        }
        return out


# =====================================================================================
# the response model the objective is measured against
# =====================================================================================


def _as_params(filters: Any) -> np.ndarray:
    """Normalise any spelling of a filter set to a ``(K, 3)`` float64 array of (f, Q, gain)."""
    if filters is None:
        rows: list[Any] = []
    elif isinstance(filters, np.ndarray):
        array = np.asarray(filters, dtype=float)
        if array.size == 0:
            return np.zeros((0, 3))
        if array.ndim != 2 or array.shape[1] != 3:
            raise PeqFitError(f"expected a (K, 3) array of (freq, Q, gain), got {array.shape}")
        return array
    elif isinstance(filters, PeqFilter):
        rows = [filters]
    elif isinstance(filters, Sequence) and not isinstance(filters, str | bytes | np.ndarray):
        rows = list(filters)
    else:
        rows = list(filters)  # type: ignore[arg-type]
    out: list[tuple[float, float, float]] = []
    for row in rows:
        if isinstance(row, PeqFilter):
            out.append((row.freq_hz, row.q, row.gain_db))
        elif isinstance(row, Mapping):
            out.append((float(row["freq_hz"]), float(row["q"]), float(row["gain_db"])))
        else:
            freq, q, gain = (float(v) for v in row)
            out.append((freq, q, gain))
    if not out:
        return np.zeros((0, 3))
    return np.asarray(out, dtype=float)


def eq_curve_db(
    freqs: Sequence[float] | np.ndarray,
    filters: Any,
    *,
    sample_rate_hz: int = DEFAULT_SAMPLE_RATE_HZ,
) -> np.ndarray:
    """The dB curve a filter set applies at ``freqs`` - the device's own arithmetic, vectorised.

    For each filter, with ``A = 10**(g/40)``, ``w0 = 2 pi f0 / fs``, ``alpha = sin(w0)/(2 Q)``
    and ``c = -2 cos(w0)``:

    ..  math::

        H(f) = \\frac{(1 + \\alpha A) + c e^{-jw} + (1 - \\alpha A) e^{-2jw}}
                     {(1 + \\alpha/A) + c e^{-jw} + (1 - \\alpha/A) e^{-2jw}}

    and the chain's curve is the sum of the individual magnitudes in dB.  That is literally
    :func:`minirew.minidsp.biquads.peaking` evaluated on the grid - the same numerator and
    denominator, the ``alpha/G`` denominator the reference presets use - so a plan's
    predicted curve and the curve the Flex HT runs agree to float64 (a test proves it to
    1e-6 dB, and 4e-11 dB is what it actually comes out as).

    Empty in, zeros out: no filters means no EQ, which is a legal answer.
    """
    grid = np.asarray(freqs, dtype=float).reshape(-1)
    params = _as_params(filters)
    if grid.size == 0:
        return np.zeros(0)
    if params.shape[0] == 0:
        return np.zeros_like(grid)
    fs = float(sample_rate_hz)
    w = 2.0 * math.pi * grid[None, :] / fs
    w0 = 2.0 * math.pi * params[:, 0:1] / fs
    a = 10.0 ** (params[:, 2:3] / 40.0)
    alpha = np.sin(w0) / (2.0 * params[:, 1:2])
    c = -2.0 * np.cos(w0)
    e = np.exp(-1j * w)
    num = (1.0 + alpha * a) + c * e + (1.0 - alpha * a) * (e * e)
    den = (1.0 + alpha / a) + c * e + (1.0 - alpha / a) * (e * e)
    magnitude = np.abs(num) / np.maximum(np.abs(den), 1e-300)
    # Summed in the dB domain, exactly as the device's own cascade adds them: this is the
    # arithmetic the committed goldens were generated with, and :func:`eq_response` agrees
    # with it to float64 (a test pins that to 1e-6 dB).
    return np.sum(20.0 * np.log10(np.maximum(magnitude, 1e-300)), axis=0)


def eq_response(
    freqs: Sequence[float] | np.ndarray,
    filters: Any,
    *,
    sample_rate_hz: int = DEFAULT_SAMPLE_RATE_HZ,
) -> np.ndarray:
    """The *complex* response of a filter set at ``freqs`` (same arithmetic, phase included).

    :func:`eq_curve_db` is ``20 log10`` of this.  The phase matters when a plan is applied to
    more than one measured transfer - a consolidated sub pair runs one biquad list per leg and
    a different delay per leg, and the two legs' *sum* depends on their relative phase, so a
    magnitude-only model cannot predict what the pair will measure (``mini-lu3.8``).
    """
    grid = np.asarray(freqs, dtype=float).reshape(-1)
    params = _as_params(filters)
    if grid.size == 0:
        return np.zeros(0, dtype=complex)
    if params.shape[0] == 0:
        return np.ones(grid.size, dtype=complex)
    fs = float(sample_rate_hz)
    w = 2.0 * math.pi * grid[None, :] / fs
    w0 = 2.0 * math.pi * params[:, 0:1] / fs
    a = 10.0 ** (params[:, 2:3] / 40.0)
    alpha = np.sin(w0) / (2.0 * params[:, 1:2])
    c = -2.0 * np.cos(w0)
    e = np.exp(-1j * w)
    num = (1.0 + alpha * a) + c * e + (1.0 - alpha * a) * (e * e)
    den = (1.0 + alpha / a) + c * e + (1.0 - alpha / a) * (e * e)
    magnitude = np.abs(num) / np.maximum(np.abs(den), 1e-300)
    phase = np.angle(num) - np.angle(den)
    return np.prod(magnitude * np.exp(1j * phase), axis=0)


# =====================================================================================
# options and metrics
# =====================================================================================


@dataclass(frozen=True, slots=True)
class FitOptions:
    """How hard to work, and what the objective's penalty terms are worth.

    The penalties are all in dB² because that is the unit of the objective they are added
    to (see ``docs/optimizer-peq.md`` §2): a penalty of ``0.05`` is worth 0.22 dB of RMS
    residual error, and that is the whole point of stating them - ``boost_penalty`` says
    how much residual error the engine is allowed to trade for 1 dB of boost, and
    ``count_penalty_db2`` says what a filter slot costs.
    """

    #: 1/N-octave smoothing applied to the measured curve before fitting (``None`` = as given).
    smoothing: str | None = "1/6"
    #: Fit-grid density; also what a "1/6-octave minimum separation" is measured against.
    points_per_octave: float = 24.0
    #: A filter worth less than this at its own centre does not get a slot.
    min_filter_gain_db: float = 0.5
    #: Candidates scored per selection round (they are tried strongest-first).
    candidates_per_round: int = 6
    #: Two filters of the same sign closer together than this many octaves are one feature.
    #: Without it the loop parks a second narrow filter beside the one it already fitted and
    #: calls that an improvement, which is how one 1/6-octave wiggle eats two slots.
    min_separation_octaves: float = 1.0 / 3.0
    #: Q offered to a feature too wide for a half-prominence width to measure.
    default_q: float = 2.0
    #: Cost of 1 dB² of boost: the trade the engine is allowed to make.  0.05 means 1 dB of
    #: boost costs what 0.22 dB of RMS error costs - enough to prefer the cut when a cut and
    #: a boost would do the same job, not enough to refuse a boost the budget already allows.
    boost_penalty: float = 0.05
    #: Cost of 1 dB² of *budget spent* beyond :attr:`PeqLimits.boost_budget_db`.
    headroom_penalty: float = 16.0
    #: What one filter slot costs, in dB² of residual error (0.1 = "pay for a third of a dB
    #: of RMS error at the residual a real room leaves").
    count_penalty_db2: float = 0.1
    #: Do the joint (freq, Q, gain) refinement after the greedy stage.  ``False`` runs the
    #: greedy stage alone, which is the fallback path and also the quick one.
    refine: bool = True
    #: Cap on one selection trial's function evaluations (the candidate fit only).
    trial_nfev: int = 120
    #: Cap on one refinement's function evaluations (the time budget is the real limit).
    max_nfev: int = 600
    #: Per-channel wall-clock budget; ``None`` takes :attr:`PeqLimits.time_budget_s`, and a
    #: value of 0 or less means no wall-clock budget at all (the iteration caps bound it).
    time_budget_s: float | None = None
    #: Treat the in-band mean error as a trim rather than an EQ problem (``docs`` §5).
    level_as_trim: bool = True
    #: Refuse to fit a band whose error starts out worse than :attr:`PeqLimits.give_up_beyond_db`.
    refuse_far_off_target: bool = True


@dataclass(frozen=True, slots=True)
class FitMetrics:
    """What a fit achieved, in the units a report and a diff want.

    ``*_before`` is the residual the engine was handed (measured minus the aim it was given),
    ``*_after`` the residual with the plan in the path.  RMS and max are plain averages over
    the fit band; ``weighted_*`` are the same numbers with the objective's own weights, i.e.
    with the suppressed nulls discounted, and are what the engine actually minimised.  Both
    are reported because they can disagree, and a report that hides that is a report that
    hides a plan that only looks good.
    """

    #: The band the fit was scored over, after narrowing to what was measured.
    band_hz: tuple[float, float]
    #: Grid points the residual was scored on.
    n_points: int
    #: Filters emitted.
    n_filters: int
    #: RMS |error| over the band before the EQ, dB.
    rms_before_db: float
    #: ... and after.
    rms_after_db: float
    #: Worst |error| over the band before the EQ, dB.
    max_before_db: float
    #: ... and after.
    max_after_db: float
    #: RMS |error| with the objective's weights (nulls discounted), before and after.
    weighted_rms_before_db: float
    weighted_rms_after_db: float
    #: Worst 1/6-octave band of |error| before and after - the number the tolerance stop uses.
    band_error_before_db: float
    band_error_after_db: float
    #: The objective J before and after (dB², ``docs/optimizer-peq.md`` §2).
    cost_before: float
    cost_after: float
    #: Level offset the EQ cannot fix: apply it as an output trim, dB (positive = too loud).
    trim_hint_db: float
    #: Σ gain of the emitted filters, dB (negative in cut-only mode).
    total_gain_db: float
    #: Σ positive gain - the headroom the plan spends, dB.
    total_boost_db: float
    #: Σ negative gain, dB (a negative number).
    total_cut_db: float
    #: Peak of the EQ curve above 0 dB, dB (0.0 in cut-only mode).
    peak_boost_db: float
    #: Deepest point of the EQ curve, dB (≤ 0).
    peak_cut_db: float
    #: Boost budget the plan answers to, dB (:attr:`PeqLimits.boost_budget_db`).
    boost_budget_db: float
    #: What it left unspent: ``boost_budget_db - total_boost_db``, dB.
    headroom_margin_db: float
    #: ``greedy``, ``greedy+refined``, ``refined`` or ``refused``.
    method: str
    #: Wall-clock milliseconds spent on this channel.
    time_ms: float
    #: Iterations and evaluations of the refinement (0 when the greedy answer stood).
    iterations: int = 0
    evaluations: int = 0
    #: Residual within :attr:`PeqLimits.tolerance_db` of the aim, in RMS *and* in its worst
    #: 1/6-octave band (both, or "within tolerance" would mean nothing for a narrow bump).
    within_tolerance: bool = False

    @property
    def improvement_db(self) -> float:
        """How much of the RMS error the plan removed (dB, positive is good)."""
        return self.rms_before_db - self.rms_after_db

    @property
    def spends_headroom(self) -> bool:
        """Did this plan cost the amplifier any headroom?"""
        return self.total_boost_db > 1e-9

    def to_json_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = dict(asdict(self))
        out["band_hz"] = [self.band_hz[0], self.band_hz[1]]
        out["improvement_db"] = self.improvement_db
        return out


# =====================================================================================
# plans
# =====================================================================================


@dataclass(frozen=True, slots=True)
class PeqPlan:
    """One channel's answer: the filters, the predicted curve and what it cost.

    ``freqs``/``measured_db``/``target_db``/``eq_db``/``corrected_db`` are all on the *input*
    grid and cover everything that was measured, not only the fit band: the EQ is in the
    channel's path everywhere, so a report that only plotted the fit band would be hiding
    what the filters do outside it.
    """

    channel: str
    channel_class: str
    limits: PeqLimits
    options: FitOptions
    filters: tuple[PeqFilter, ...]
    freqs: np.ndarray
    measured_db: np.ndarray
    #: The aim actually fitted: the target curve shifted by :attr:`FitMetrics.trim_hint_db`.
    target_db: np.ndarray
    eq_db: np.ndarray
    corrected_db: np.ndarray
    metrics: FitMetrics
    #: Why the engine stopped, refused or gave up - human-readable, one line each.
    notes: tuple[str, ...] = ()

    @property
    def rms_before_db(self) -> float:
        return self.metrics.rms_before_db

    @property
    def rms_after_db(self) -> float:
        return self.metrics.rms_after_db

    @property
    def is_empty(self) -> bool:
        return not self.filters

    def gain_at(self, freq_hz: float) -> float:
        """The plan's own gain at one frequency, dB."""
        return float(
            eq_curve_db([float(freq_hz)], self.filters, sample_rate_hz=self.limits.sample_rate_hz)[
                0
            ]
        )

    def sos(self) -> np.ndarray:
        """The whole plan as a second-order-sections array (``scipy``'s layout)."""
        if not self.filters:
            return np.zeros((0, 6))
        rows = [_sos_row(self.limits.sample_rate_hz, f) for f in self.filters]
        return np.asarray(rows, dtype=float)

    def to_write_plan(self) -> dict[str, Any]:
        """The ``[[channel]]`` table ``minirew xml write`` reads (``mini-yyl.4``).

        Only the PEQ list plus the trim hint: the writer takes output numbers, delays and
        bass management from the plan file it is given, and inventing them here would be the
        optimiser guessing at wiring it cannot see.
        """
        return {
            "peq": [f.to_mapping() for f in self.filters],
            "trim_hint_db": round(self.metrics.trim_hint_db, 2),
        }

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "schema": PLAN_SCHEMA,
            "channel": self.channel,
            "channel_class": self.channel_class,
            "filters": [f.to_json_dict() for f in self.filters],
            "metrics": self.metrics.to_json_dict(),
            "limits": self.limits.to_json_dict(),
            "notes": list(self.notes),
            "curves": {
                "freqs": [round(float(v), 4) for v in self.freqs],
                "measured_db": [round(float(v), 3) for v in self.measured_db],
                "target_db": [round(float(v), 3) for v in self.target_db],
                "eq_db": [round(float(v), 3) for v in self.eq_db],
                "corrected_db": [round(float(v), 3) for v in self.corrected_db],
            },
        }


@dataclass(frozen=True, slots=True)
class PlanSet:
    """Every channel's plan from one :func:`fit_plan` call, plus the sums a report leads with.

    The per-channel budget check the ticket asks for ("a 7-channel plan inside the
    benchmark budget") is `plan_set.total_time_ms / len(plan_set)`, and
    :meth:`per_channel_ms` says it directly.
    """

    plans: tuple[PeqPlan, ...] = ()
    total_time_ms: float = 0.0

    def __len__(self) -> int:
        return len(self.plans)

    def __iter__(self):
        return iter(self.plans)

    def by_channel(self, channel: str) -> PeqPlan:
        for plan in self.plans:
            if plan.channel == channel:
                return plan
        raise PeqFitError(f"no plan for channel {channel!r} in this plan set")

    @property
    def channels(self) -> tuple[str, ...]:
        return tuple(plan.channel for plan in self.plans)

    @property
    def n_filters(self) -> int:
        return sum(len(plan.filters) for plan in self.plans)

    @property
    def total_boost_db(self) -> float:
        return float(sum(plan.metrics.total_boost_db for plan in self.plans))

    @property
    def worst_error_db(self) -> float:
        return float(max((plan.metrics.rms_after_db for plan in self.plans), default=0.0))

    @property
    def per_channel_ms(self) -> float:
        """Wall-clock milliseconds spent per channel (the benchmark's budget unit)."""
        return self.total_time_ms / len(self.plans) if self.plans else 0.0

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "schema": PLAN_SCHEMA,
            "channels": [plan.to_json_dict() for plan in self.plans],
            "totals": {
                "channels": len(self.plans),
                "filters": self.n_filters,
                "total_boost_db": self.total_boost_db,
                "worst_rms_after_db": self.worst_error_db,
                "time_ms": self.total_time_ms,
                "per_channel_ms": self.per_channel_ms,
            },
        }


def _sos_row(sample_rate_hz: int, filter: PeqFilter) -> list[float]:
    """One filter as ``[b0, b1, b2, a0, a1, a2]`` - the sos row of its device biquad."""
    section = filter.to_biquad(sample_rate_hz=sample_rate_hz)
    return [*section.numerator, *section.denominator]


# =====================================================================================
# input plumbing
# =====================================================================================


@dataclass(frozen=True, slots=True)
class ChannelInput:
    """One channel's fit input: what was measured, and what it was measured against.

    Everything but ``channel`` and ``measured`` is optional because the interesting parts
    can usually be read off the objects: a :class:`~minirew.transfer.TransferFunction`
    carries its own frequency grid, a :class:`~minirew.target.TargetAssignment` carries the
    channel class *and* the band the crossover leaves that channel, which is exactly the
    band the PEQ should be fitted over.
    """

    channel: str
    measured: Any
    #: What to aim at: a curve, an assignment, an array of levels or ``None`` for flat 0 dB.
    target: Any = None
    #: The grid ``measured`` was sampled on (a TransferFunction brings its own).
    freqs: np.ndarray | None = None
    channel_class: str | ChannelClass | None = None
    band_hz: tuple[float, float] | None = None

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any] | ChannelInput) -> ChannelInput:
        """Read one entry of a plan request (a dict is fine, the keys have aliases)."""
        if isinstance(data, ChannelInput):
            return data
        try:
            name = str(data["channel"])
        except KeyError:
            raise PeqFitError(
                f"a channel entry needs a name, found keys {sorted(data)!r}"
            ) from None
        measured = next(
            (data[k] for k in ("measured", "magnitude_db", "response") if k in data), None
        )
        if measured is None:
            raise PeqFitError(f"channel {name!r} has no measured curve (keys: {sorted(data)!r})")
        freqs = data.get("freqs")
        return cls(
            channel=name,
            measured=measured,
            target=data.get("target"),
            freqs=None if freqs is None else np.asarray(freqs, dtype=float),
            channel_class=data.get("channel_class", data.get("class")),
            band_hz=None
            if data.get("band_hz") is None
            else tuple(float(v) for v in data["band_hz"]),  # type: ignore[arg-type]
        )


def _curve_pair(source: Any, freqs: Any, *, what: str) -> tuple[np.ndarray, np.ndarray]:
    """``(freqs, magnitude_db)`` for anything that can stand for a measured curve."""
    if source is None:
        raise PeqFitError(f"{what}: no measured curve to fit")
    own = getattr(source, "freqs", None)
    values = getattr(source, "magnitude_db", None)
    if own is None or values is None:
        if freqs is None:
            raise PeqFitError(
                f"{what}: a bare curve needs its frequency grid; pass freqs= or a TransferFunction"
            )
        own, values = np.asarray(freqs, dtype=float), np.asarray(source, dtype=float)
    grid = np.asarray(own, dtype=float).reshape(-1)
    levels = np.asarray(values, dtype=float).reshape(-1)
    if grid.size < 4:
        raise PeqFitError(f"{what}: need at least 4 points to fit, got {grid.size}")
    if grid.size != levels.size:
        raise PeqFitError(f"{what}: {grid.size} frequencies, {levels.size} levels")
    if np.any(np.diff(grid) <= 0.0):
        raise PeqFitError(f"{what}: the frequency grid must be strictly increasing")
    if np.any(~np.isfinite(levels)):
        raise PeqFitError(f"{what}: the curve has non-finite levels")
    return grid, levels


def _aim_values(target: Any, grid: np.ndarray, *, what: str) -> np.ndarray:
    """The target level on ``grid``: a curve object, a matching array, a scalar or flat 0 dB."""
    if target is None:
        return np.zeros_like(grid)
    evaluate = getattr(target, "evaluate", None)
    if callable(evaluate):  # minirew.target.TargetCurve / TargetAssignment
        return np.asarray(evaluate(grid), dtype=float).reshape(-1)
    values = getattr(target, "magnitude_db", None)
    if values is not None and hasattr(target, "freqs"):
        return interpolate_log(
            grid,
            np.asarray(target.freqs, dtype=float),
            np.asarray(values, dtype=float),
            extrapolate="edge",
        )
    array = np.asarray(target, dtype=float).reshape(-1)
    if array.size == grid.size:
        return array
    if array.size == 1:
        return np.full_like(grid, float(array[0]))
    raise PeqFitError(
        f"{what}: the target has {array.size} points and the measurement grid has {grid.size}; "
        "pass a curve, an array of the same length, or a single level"
    )


def _resolve_limits(
    limits: PeqLimits | OptimizerLimits | Any | None,
    channel_class: ChannelClass,
    band_hz: tuple[float, float] | None,
) -> PeqLimits:
    """Whatever the caller handed for limits, as a :class:`PeqLimits` for this channel."""
    if limits is None:
        return PeqLimits.default(channel_class, **({} if band_hz is None else {"band_hz": band_hz}))
    if isinstance(limits, PeqLimits):
        if band_hz is None:
            return limits
        low, high = float(band_hz[0]), float(band_hz[1])
        return replace(limits, band_hz=(low, high))
    return PeqLimits.from_config(limits, channel_class=channel_class, band_hz=band_hz)


# =====================================================================================
# the fitter
# =====================================================================================


@dataclass(frozen=True, slots=True)
class _Candidate:
    """One filter the residual is asking for, before it has been fitted."""

    freq_hz: float
    q: float
    gain_db: float
    #: How far the residual sticks out at this point - the candidate's claim to a slot.
    depth_db: float
    #: ``cut`` (the curve is above the aim) or ``boost`` (below it).
    kind: str

    @property
    def row(self) -> np.ndarray:
        return np.array([[self.freq_hz, self.q, self.gain_db]], dtype=float)


class _OverBudget(Exception):
    """Internal: the refinement is told to stop because the channel's budget is spent."""


class _Fit:
    """One channel's bounded least-squares problem, plus the greedy selector around it.

    The state is the residual (`err0`, already centred so a level offset is not an EQ
    problem), the frequency grid it lives on and the weights that say how much each point of
    it counts.  Everything the objective needs - error, penalties, candidate detection, the
    two refinements - is a method here, so the numbers in ``docs/optimizer-peq.md`` §2 and this
    class are the same thing.
    """

    def __init__(
        self,
        grid: np.ndarray,
        err0: np.ndarray,
        limits: PeqLimits,
        options: FitOptions,
        *,
        deadline: float | None = None,
        timer: Callable[[], float] = time.perf_counter,
    ) -> None:
        self.grid = grid
        self.err0 = err0
        self.limits = limits
        self.options = options
        self.deadline = deadline
        self.timer = timer
        self.evaluations = 0
        self.notes: list[str] = []
        self._refine_failed = False
        self._boost_capped = False
        # A candidate must be at least a 1/6-octave band away from the next one, in grid
        # samples: the smoothing the residual arrives at is 1/6-octave, and a closer pair of
        # filters would be two names for one feature.
        self._distance = max(1, int(round(options.points_per_octave / 6.0)))
        self.weights = self._initial_weights()
        total = float(self.weights.sum())
        self._sqrt_w = np.sqrt(grid.size * self.weights / total)
        # 1/6-octave band index per grid point, for the stop test; None if the grid is too
        # coarse for a band to mean anything (then the worst point is the worst band).
        bands = np.floor(np.log2(grid) * 6.0).astype(int)
        _, inverse = np.unique(bands, return_inverse=True)
        self._bands = inverse if np.unique(inverse).size > 1 else None

    # -- bookkeeping ----------------------------------------------------------

    def over_budget(self) -> bool:
        return self.deadline is not None and self.timer() > self.deadline

    def error(self, params: np.ndarray) -> np.ndarray:
        """The residual with ``params`` in the path: what the objective is measured on."""
        if params.shape[0] == 0:
            return self.err0
        return self.err0 + eq_curve_db(self.grid, params, sample_rate_hz=self.limits.sample_rate_hz)

    # -- the objective (docs/optimizer-peq.md §2) --------------------------------

    def mse(self, params: np.ndarray) -> float:
        """Weighted mean squared error of the residual, dB²."""
        err = self.error(params)
        return float(np.sum(self.weights * err * err) / np.sum(self.weights))

    def weighted_rms(self, params: np.ndarray) -> float:
        return math.sqrt(self.mse(params))

    def band_error_db(self, params: np.ndarray) -> float:
        """The worst 1/6-octave band of the weighted residual, dB - the stop test's number.

        This is not the RMS, deliberately.  A single narrow 6 dB bump in a 8.6-octave band is
        only about 1.2 dB of log-spaced RMS, and calling that "within tolerance" would leave
        the one thing the operator can hear unfixed while the report said it was done.  Bands
        are weighted, so a suppressed null drags its band far less than a mode does.
        """
        if self._bands is None:
            return float(np.max(np.abs(self.error(params))))
        err = self.error(params)
        top = np.bincount(self._bands, weights=self.weights * err)
        bottom = np.bincount(self._bands, weights=self.weights)
        return float(np.max(np.abs(top / np.maximum(bottom, 1e-12))))

    def close_enough(self, params: np.ndarray) -> bool:
        """Has this answer met ``tolerance_db``, both in RMS and in its worst band?"""
        tolerance = self.limits.tolerance_db
        return self.weighted_rms(params) <= tolerance and self.band_error_db(params) <= tolerance

    def boost(self, params: np.ndarray) -> float:
        """Summed positive gain of ``params``, dB - the headroom it spends."""
        if params.shape[0] == 0:
            return 0.0
        return float(np.clip(params[:, 2], 0.0, None).sum())

    def objective(self, params: np.ndarray) -> float:
        """``J`` in dB²: weighted MSE + the boost, headroom and filter-count penalties.

        The count penalty is *discrete*, so it cannot go inside a continuous least-squares
        problem; it enters the selection stage, where each candidate has to beat the current
        answer by more than it costs.  Everything else is what the solver is handed.
        """
        jitter = (
            0.0 if params.shape[0] == 0 else float(np.sum(np.clip(params[:, 2], 0.0, None) ** 2))
        )
        over = max(0.0, self.boost(params) - self.limits.boost_budget_db)
        return (
            self.mse(params)
            + self.options.boost_penalty * jitter
            + self.options.headroom_penalty * over * over
            + self.options.count_penalty_db2 * int(params.shape[0])
        )

    def residuals(self, params: np.ndarray) -> np.ndarray:
        """The residual vector ``least_squares`` minimises: ``sum(r**2) == M * (J - count)``.

        The penalty rows carry the same ``sqrt(M)`` as the error rows, so the solver's
        trade-off between fitting the curve and buying boost is exactly the documented J's -
        a refinement that quietly weighted the penalties differently to the selection loop
        would keep choosing filters the selection loop would have refused.
        """
        err = self.error(params)
        scale = math.sqrt(self.grid.size)
        rows: list[np.ndarray] = [self._sqrt_w * err]
        if params.shape[0]:
            positive = np.clip(params[:, 2], 0.0, None)
            rows.append(np.sqrt(self.options.boost_penalty) * scale * positive)
            over = max(0.0, float(positive.sum()) - self.limits.boost_budget_db)
            rows.append(np.array([math.sqrt(self.options.headroom_penalty) * scale * over]))
        return np.concatenate(rows)

    # -- candidate detection -------------------------------------------------

    def _extrema(
        self, err: np.ndarray, *, sign: int, rel_height: float = 0.7
    ) -> tuple[np.ndarray, ...]:
        """Peaks of ``sign * err`` with their prominence, width and footprint.

        ``rel_height`` is where the width/footprint is measured: 0.7 for a candidate's Q
        (the half-prominence width, the bandwidth definition of Q), 1.0 for a null's footprint
        (its whole contour, which is the region the objective should stop caring about).
        """
        curve = err if sign > 0 else -err
        peaks, props = find_peaks(
            curve, prominence=max(0.01, self.limits.null.min_prominence_db), distance=self._distance
        )
        if peaks.size == 0:
            empty = np.zeros(0, dtype=int)
            return empty, np.zeros(0), empty, empty, np.zeros(0)
        prominences = np.asarray(props["prominences"], dtype=float)
        # peak_widths wants the prominence data (prominence, left base, right base) that
        # peak_prominences returns; computing it once here and handing it over is cheaper
        # than letting peak_widths redo it for every candidate.
        prom_data = peak_prominences(curve, peaks)
        widths, left, right, *_ = peak_widths(
            curve, peaks, rel_height=rel_height, prominence_data=prom_data
        )
        widths = np.where(np.isfinite(widths), widths, 0.0)
        left = np.maximum(np.floor(left).astype(int), 0)
        right = np.minimum(np.ceil(right).astype(int), self.grid.size - 1)
        return peaks, prominences, left, right, widths

    def _initial_weights(self) -> np.ndarray:
        """Start every point at weight 1, then discount the dips the null rule says to ignore."""
        weights = np.ones_like(self.err0)
        peaks, prominences, left, right, _ = self._extrema(self.err0, sign=-1, rel_height=1.0)
        suppressed = 0
        for index, _point in enumerate(peaks):
            if not self.limits.null.is_deep(float(prominences[index])):
                continue
            weights[left[index] : right[index] + 1] = self.limits.null.weight
            suppressed += 1
        if suppressed:
            self.notes.append(
                f"null rule: {suppressed} dip(s) deeper than "
                f"{self.limits.null.max_depth_db:g} dB discounted to "
                f"{self.limits.null.weight:g}x"
            )
        return weights / float(np.mean(weights))

    def _q_from_width(self, freq_hz: float, width_samples: float) -> float:
        """Q from a feature's half-prominence width: ``Q = f0 / (f_hi - f_lo)``."""
        width_oct = float(width_samples) / max(1e-6, self.options.points_per_octave)
        if not math.isfinite(width_oct) or width_oct <= 1e-6:
            return float(self.options.default_q)
        high = freq_hz * 2.0 ** (width_oct / 2.0)
        low = freq_hz / 2.0 ** (width_oct / 2.0)
        bandwidth = high - low
        if bandwidth <= 1e-9:
            return float(self.options.default_q)
        return float(min(max(freq_hz / bandwidth, self.limits.min_q), self.limits.max_q))

    def candidates(self, params: np.ndarray, intents: Sequence[float] = ()) -> list[_Candidate]:
        """The filters the current residual is asking for, strongest claim first.

        Cuts come from the peaks; boosts from the valleys that are not nulls, and only while
        the headroom budget has anything left - that test is the headroom-aware part of the
        selection: once the budget is spent, a valley is simply not worth a filter.

        ``intents`` is the signed gain each already-accepted filter was bought for. Separation
        is judged against that rather than against the refined gains, because a boost the
        solver trimmed to -0.1 dB was still bought as boost and must not invite a second one
        on top of it.
        """
        err = self.error(params)
        out: list[_Candidate] = []
        if intents:
            committed = np.column_stack(
                [params[: len(intents), 0], np.sign(np.asarray(intents, dtype=float))]
            )
        elif params.shape[0]:
            committed = np.column_stack([params[:, 0], np.sign(params[:, 2])])
        else:
            committed = None

        def too_close(freq: float, sign: float) -> bool:
            """Is there already a filter of this sign within the separation limit?"""
            if committed is None or self.options.min_separation_octaves <= 0.0:
                return False
            near = np.abs(np.log2(committed[:, 0] / freq)) < self.options.min_separation_octaves
            return bool(np.any(near & (committed[:, 1] == sign)))

        peaks, prominences, _, _, widths = self._extrema(err, sign=+1)
        for index, point in enumerate(peaks):
            freq = float(self.grid[point])
            depth = float(prominences[index])
            # The candidate's gain is what cancels the error *at the peak*; its prominence is
            # only its claim to a slot.  Using the prominence as the gain would overshoot by
            # however deep the neighbouring dips are, and the first refit would have to undo it.
            gain = float(np.clip(-err[point], self.limits.gain_lo, 0.0))
            if gain >= -self.options.min_filter_gain_db or too_close(freq, -1.0):
                continue
            out.append(
                _Candidate(freq, self._q_from_width(freq, widths[index]), gain, depth, "cut")
            )
        remaining = self.limits.boost_budget_db - self.boost(params)
        if remaining > self.options.min_filter_gain_db:
            self._boost_capped = False
            peaks, prominences, _, _, widths = self._extrema(err, sign=-1)
            for index, point in enumerate(peaks):
                freq = float(self.grid[point])
                depth = float(prominences[index])
                if self.limits.null.is_null(freq, depth) or too_close(freq, 1.0):
                    continue
                gain = float(np.clip(-err[point], 0.0, min(self.limits.gain_hi, remaining)))
                if gain <= self.options.min_filter_gain_db:
                    continue
                out.append(
                    _Candidate(freq, self._q_from_width(freq, widths[index]), gain, depth, "boost")
                )
        elif self.limits.boost_budget_db > 0.0:
            # Worth saying: the dips are still there, the headroom is what ran out.
            self._boost_capped = True
        out.sort(key=lambda c: -c.depth_db)
        if len(out) > self.options.candidates_per_round:
            self.notes.append(
                f"scored the strongest {self.options.candidates_per_round} of {len(out)} candidates"
            )
        return out[: max(1, self.options.candidates_per_round)]

    # -- refinement ----------------------------------------------------------

    def row_bounds(self, count: int) -> tuple[np.ndarray, np.ndarray]:
        """The flat parameter bounds for ``count`` filters: (f, Q, gain) repeated."""
        low, high = self.limits.fit_band_hz
        return (
            np.tile([low, self.limits.min_q, self.limits.gain_lo], count),
            np.tile([high, self.limits.max_q, self.limits.gain_hi], count),
        )

    def refine(
        self,
        params: np.ndarray,
        *,
        free: np.ndarray | None = None,
        nfev: int | None = None,
        watch_budget: bool = False,
    ) -> tuple[np.ndarray | None, int, int]:
        """Bound-constrained TRF fit of some of ``params``; ``(None, 0, 0)`` if it did not run.

        ``free`` is a boolean mask over the flat ``(f, Q, gain) * K`` vector saying which
        entries may move.  A trial in the selection loop frees the candidate it just added
        plus every gain - the candidate has to be allowed to find its own frequency and Q,
        and the existing filters have to be allowed to rebalance, or a filter that only pays
        off in combination is scored as useless and dropped.  The closing stage frees
        everything.

        Returning ``None`` rather than raising is what makes the greedy answer the fallback:
        a refinement that cannot run is never a reason to fail a channel.
        """
        count = params.shape[0]
        if count == 0:
            return params, 0, 0
        lo, hi = self.row_bounds(count)
        x0 = np.clip(params.reshape(-1), lo, hi)
        mask = np.ones(x0.size, dtype=bool) if free is None else np.asarray(free, dtype=bool)
        if not mask.any():
            return params, 0, 0
        index = np.flatnonzero(mask)
        fixed = x0.copy()

        def unpack(values: np.ndarray) -> np.ndarray:
            full = fixed.copy()
            full[index] = values
            return full.reshape(-1, 3)

        def cost(values: np.ndarray) -> np.ndarray:
            self.evaluations += 1
            return self.residuals(unpack(values))

        best: dict[str, np.ndarray] = {"x": x0[index]}

        def watch(x: np.ndarray, *args: Any, **kwargs: Any) -> None:
            best["x"] = np.array(x, dtype=float)
            if watch_budget and self.over_budget():
                raise _OverBudget

        try:
            result = least_squares(
                cost,
                x0[index],
                bounds=(lo[index], hi[index]),
                method="trf",
                callback=watch if watch_budget else None,
                max_nfev=int(nfev or self.options.max_nfev),
                ftol=1e-6,
                xtol=1e-8,
            )
        except _OverBudget:
            self.notes.append("refinement stopped at the time budget; its best point is used")
            return unpack(best["x"]), 0, self.evaluations
        except Exception as exc:  # the greedy answer is the fallback, and that is the point
            if not self._refine_failed:
                self.notes.append(f"refinement did not run ({exc}); kept the greedy answer")
                self._refine_failed = True
            return None, 0, self.evaluations
        # least_squares reports nfev/njev and not an iteration count; one Jacobian per
        # iteration makes njev the honest "iterations" for the report.
        return unpack(result.x).copy(), int(result.njev), int(result.nfev)

    def trial_mask(self, count: int) -> np.ndarray:
        """Free the last filter completely and every filter's gain."""
        mask = np.zeros(3 * count, dtype=bool)
        mask[-3:] = True
        mask[2::3] = True
        return mask

    # -- the guarantee: everything out of here is inside the limits ----------

    def project_totals(self, params: np.ndarray) -> np.ndarray:
        """Scale the gains so the summed boost and the summed cut fit their budgets."""
        if params.shape[0] == 0:
            return params
        rows = params.copy()
        boost = np.clip(rows[:, 2], 0.0, None)
        spent = float(boost.sum())
        budget = self.limits.boost_budget_db
        if spent > max(budget, 0.0):
            scale = (budget / spent) if budget > 0.0 else 0.0
            rows[:, 2] = np.where(rows[:, 2] > 0.0, rows[:, 2] * scale, rows[:, 2])
        cut = float(rows[rows[:, 2] < 0.0, 2].sum())
        if cut < -self.limits.max_total_cut_db:
            scale = self.limits.max_total_cut_db / abs(cut)
            rows[:, 2] = np.where(rows[:, 2] < 0.0, rows[:, 2] * scale, rows[:, 2])
        return rows

    def finalize(self, params: np.ndarray) -> np.ndarray:
        """Clamp, round, drop what is not worth a slot, project the budgets - in that order.

        The budget projection comes last and deliberately after the rounding: the sums it
        enforces are the sums the report publishes, and rounding a projected set would put
        them back over the line it just brought them inside.
        """
        if params.shape[0] == 0:
            return params
        low, high = self.limits.fit_band_hz
        rows = params.copy()
        rows[:, 0] = np.clip(rows[:, 0], low, high)
        rows[:, 1] = np.clip(rows[:, 1], self.limits.min_q, self.limits.max_q)
        rows[:, 2] = np.clip(rows[:, 2], self.limits.gain_lo, self.limits.gain_hi)
        rows[:, 0] = np.round(rows[:, 0], 2)
        rows[:, 1] = np.round(rows[:, 1], 3)
        rows[:, 2] = np.round(rows[:, 2], 2)
        rows = self.project_totals(rows)
        rows = rows[np.abs(rows[:, 2]) >= self.options.min_filter_gain_db]
        rows = self.enforce_separation(rows)
        if rows.shape[0] > self.limits.max_filters:
            # Cannot happen from the selection loop (it stops at max_filters), but the
            # guarantee is the point: keep the loudest filters, say so, stay inside the limit.
            keep = np.argsort(-np.abs(rows[:, 2]))[: self.limits.max_filters]
            self.notes.append(
                f"kept the {self.limits.max_filters} strongest filters and dropped the rest"
            )
            rows = rows[np.sort(keep)]
        return rows[np.argsort(rows[:, 0])]

    def enforce_separation(self, params: np.ndarray) -> np.ndarray:
        """Fold a filter that landed on top of a weaker sibling of the same kind into it.

        The greedy loop never offers two boosts within :attr:`min_separation_octaves`, but the
        refinement is free to slide one onto the other, and a preset with two +3 dB boosts at
        63.6 and 63.7 Hz is embarrassing even when it measures fine. The weaker one's gain is
        added to the stronger one (so the correction is kept, not thrown away) and the slot is
        freed. Same kind only: a cut and a boost a tenth of an octave apart is a normal way to
        build a shelf.
        """
        octaves = self.options.min_separation_octaves
        if params.shape[0] < 2 or octaves <= 0.0:
            return params
        order = np.argsort(-np.abs(params[:, 2]))  # strongest first
        kept: list[int] = []
        gains = params[:, 2].copy()
        merged = 0
        for index in order:
            gain = params[index, 2]
            host = next(
                (
                    other
                    for other in kept
                    if np.sign(params[other, 2]) == np.sign(gain)
                    and abs(math.log2(params[other, 0] / params[index, 0])) < octaves
                ),
                None,
            )
            if host is None:
                kept.append(index)
                continue
            gains[host] = float(
                np.clip(gains[host] + gain, self.limits.gain_lo, self.limits.gain_hi)
            )
            merged += 1
        if merged:
            self.notes.append(
                f"folded {merged} filter(s) that landed on top of a stronger one of the same kind"
            )
        out = params[np.sort(np.array(kept, dtype=int))].copy()
        out[:, 2] = gains[np.sort(np.array(kept, dtype=int))]
        return out

    # -- the loop ------------------------------------------------------------

    def run(self) -> tuple[np.ndarray, str, list[str], int, int]:
        """Greedy selection, then the joint refinement; always returns a legal filter set."""
        params = np.zeros((0, 3))
        intents: list[float] = []  # the signed gain each accepted filter was bought for
        method = "greedy"
        cost = self.objective(params)
        iterations = 0
        if self.over_budget():
            self.notes.append("no time budget left before the fit; the channel gets no filters")
            return self.finalize(params), method, self.notes, iterations, self.evaluations
        while params.shape[0] < self.limits.max_filters:
            if self.close_enough(params):
                self.notes.append(
                    f"residual within the {self.limits.tolerance_db:g} dB target tolerance "
                    f"(worst 1/6-octave band {self.band_error_db(params):.2f} dB)"
                )
                break
            if self.over_budget():
                self.notes.append(
                    f"time budget spent after {params.shape[0]} filter(s); the greedy answer stands"
                )
                break
            scored: list[tuple[float, np.ndarray]] = []
            for candidate in self.candidates(params, intents):
                trial = np.vstack([params, candidate.row])
                fitted, _, _ = self.refine(
                    trial,
                    free=self.trial_mask(trial.shape[0]),
                    nfev=self.options.trial_nfev,
                )
                if fitted is None:  # the solver failed: score the candidate as detected
                    fitted = trial
                scored.append((self.objective(fitted), fitted))
            if not scored:
                if self._boost_capped:
                    self.notes.append(
                        f"stopped at the headroom budget of {self.limits.max_total_gain_db:g} dB; "
                        "the remaining dips would have needed boost the device cannot afford"
                    )
                else:
                    self.notes.append("no candidate left inside the band and the null rule")
                break
            score, trial = min(scored, key=lambda item: item[0])
            if score >= cost - 1e-9:
                self.notes.append(
                    f"the next filter did not pay for itself (J {score:.3f} vs {cost:.3f} dB²)"
                )
                break
            intents.append(min(scored, key=lambda item: item[0])[1][-1, 2])
            cost, params = score, trial
        if self.options.refine and params.shape[0]:
            refined, iterations, _nfev = self.refine(params, watch_budget=True)
            if refined is not None and self.objective(refined) <= cost + 1e-9:
                params, method = refined, "greedy+refined"
        return self.finalize(params), method, self.notes, iterations, self.evaluations


# =====================================================================================
# the entry points
# =====================================================================================


def _class_of(target: Any, channel_class: Any) -> ChannelClass:
    """The channel class to use: the caller's, else the target assignment's, else satellite."""
    if channel_class is not None:
        return ChannelClass.parse(channel_class)
    from_target = getattr(target, "channel_class", None)
    return ChannelClass.parse(from_target) if from_target else ChannelClass.SATELLITE


def _metrics(
    fit: _Fit,
    params: np.ndarray,
    *,
    method: str,
    iterations: int,
    evaluations: int,
    time_ms: float,
    eq_full: np.ndarray,
) -> FitMetrics:
    """Every number of the report, from the same residual the objective saw."""
    err_after = fit.error(params)
    weights = fit.weights
    total = float(weights.sum())
    boost = float(np.clip(params[:, 2], 0.0, None).sum()) if params.shape[0] else 0.0
    cut = float(np.clip(params[:, 2], None, 0.0).sum()) if params.shape[0] else 0.0
    peak_boost = max(0.0, float(np.max(eq_full))) if eq_full.size else 0.0
    peak_cut = min(0.0, float(np.min(eq_full))) if eq_full.size else 0.0
    after = fit.objective(params)
    return FitMetrics(
        band_hz=(float(fit.grid[0]), float(fit.grid[-1])),
        n_points=int(fit.grid.size),
        n_filters=int(params.shape[0]),
        rms_before_db=math.sqrt(float(np.mean(fit.err0 * fit.err0))),
        rms_after_db=math.sqrt(float(np.mean(err_after * err_after))),
        max_before_db=float(np.max(np.abs(fit.err0))),
        max_after_db=float(np.max(np.abs(err_after))),
        weighted_rms_before_db=math.sqrt(float(np.sum(weights * fit.err0 * fit.err0)) / total),
        weighted_rms_after_db=math.sqrt(float(np.sum(weights * err_after * err_after)) / total),
        band_error_before_db=fit.band_error_db(np.zeros((0, 3))),
        band_error_after_db=fit.band_error_db(params),
        cost_before=fit.mse(np.zeros((0, 3))),
        cost_after=after,
        trim_hint_db=0.0,  # filled in by the caller: the level offset belongs to the plan
        total_gain_db=boost + cut,
        total_boost_db=boost,
        total_cut_db=cut,
        peak_boost_db=peak_boost,
        peak_cut_db=peak_cut,
        boost_budget_db=fit.limits.boost_budget_db,
        headroom_margin_db=max(0.0, fit.limits.boost_budget_db - boost),
        method=method,
        time_ms=time_ms,
        iterations=int(iterations),
        evaluations=int(evaluations),
        within_tolerance=bool(fit.close_enough(params)),
    )


def _residual_on_fit_grid(
    limits: PeqLimits,
    options: FitOptions,
    grid_in: np.ndarray,
    measured_db: np.ndarray,
    aim_in: np.ndarray,
    *,
    channel: str,
) -> tuple[np.ndarray, np.ndarray]:
    """``(fit grid, measured - aim on it)``: one definition, used by the fitter and the report.

    The fit band is narrowed to what was actually measured - a 20 Hz-20 kHz satellite band
    measured only to 8 kHz has no data above 8 kHz, and extrapolating a target there would
    have the engine fit nothing and report it as a residual.
    """
    low, high = limits.fit_band_hz
    fit_low, fit_high = max(low, float(grid_in[0])), min(high, float(grid_in[-1]))
    if not fit_low < fit_high:
        raise PeqFitError(
            f"channel {channel}: the equalisation band {low:g}-{high:g} Hz does not overlap the "
            f"measurement ({grid_in[0]:g}-{grid_in[-1]:g} Hz)"
        )
    if math.log2(fit_high / fit_low) < MIN_BAND_OCTAVES:
        raise PeqFitError(
            f"channel {channel}: the band {fit_low:g}-{fit_high:g} Hz is narrower than "
            f"{MIN_BAND_OCTAVES:g} octave; nothing to fit there"
        )
    grid = logspace_freqs(fit_low, fit_high, options.points_per_octave)
    measured = interpolate_log(grid, grid_in, measured_db, extrapolate="edge")
    aim = interpolate_log(grid, grid_in, aim_in, extrapolate="edge")
    return grid, measured - aim


def fit_peq(
    channel: str | ChannelInput = "",
    measured: Any = None,
    target: Any = None,
    *,
    freqs: Any = None,
    channel_class: Any = None,
    band_hz: tuple[float, float] | None = None,
    limits: PeqLimits | OptimizerLimits | Any | None = None,
    options: FitOptions | None = None,
    deadline: float | None = None,
    timer: Callable[[], float] = time.perf_counter,
) -> PeqPlan:
    """Fit one channel's PEQ: up to N biquads, every limit respected, always a legal answer.

    ``channel`` may be a name or a :class:`ChannelInput` (which then carries the rest).
    ``measured`` is a :class:`~minirew.transfer.TransferFunction` or a curve plus ``freqs``;
    ``target`` is a :class:`~minirew.target.TargetCurve`/``TargetAssignment``, an array of
    levels on the same grid, a single level, or ``None`` for "flatten it".  ``limits`` is an
    :class:`~minirew.config.AppConfig`, its ``[optimizer]`` section, a
    :class:`PeqLimits`, or ``None`` for the shipped defaults.

    The returned plan is validated against its own limits before it is handed back
    (:meth:`PeqLimits.assert_valid`), so a caller never has to re-check that a filter is
    legal - only whether it is good.
    """
    started = timer()
    if isinstance(channel, ChannelInput):
        name = channel.channel
        measured, target, freqs = channel.measured, channel.target, channel.freqs
        channel_class = channel_class or channel.channel_class
        band_hz = band_hz or channel.band_hz
    else:
        name = str(channel)
    grid_in, measured_db = _curve_pair(measured, freqs, what=f"channel {name!r}")
    klass = _class_of(target, channel_class)
    if band_hz is None:
        # A TargetAssignment knows the band the crossover leaves this channel with, which is
        # exactly the band the PEQ should be fitted over; take it rather than the class default.
        from_target = getattr(target, "band_hz", None)
        if from_target is not None:
            band_hz = (float(from_target[0]), float(from_target[1]))
    resolved = _resolve_limits(limits, klass, band_hz)
    opts = options if options is not None else FitOptions()
    if deadline is None:
        budget = opts.time_budget_s if opts.time_budget_s is not None else resolved.time_budget_s
        if budget > 0.0:
            deadline = started + float(budget)
    aim_in = _aim_values(target, grid_in, what=f"channel {name!r}")

    if opts.smoothing:
        measured_db = smooth_fractional_octave(
            grid_in, measured_db, normalize_smoothing(opts.smoothing) or 6
        )

    grid, residual = _residual_on_fit_grid(
        resolved, opts, grid_in, measured_db, aim_in, channel=f"{name!r}"
    )

    notes: list[str] = []
    trim = 0.0
    if opts.level_as_trim:
        # A level offset is a trim, not a filter: taking the in-band mean out of the residual
        # is what stops the engine burning its filter budget - and its headroom - on a
        # channel that is simply 6 dB quiet.  The offset comes back as `trim_hint_db`.
        trim = float(np.mean(residual))
        residual = residual - trim
        if abs(trim) > resolved.tolerance_db:
            notes.append(
                f"channel is {trim:+.1f} dB off the target level: that is an output trim, "
                "not something PEQ can fix"
            )

    far = math.sqrt(float(np.mean(residual * residual)))
    if opts.refuse_far_off_target and far > resolved.give_up_beyond_db:
        notes.append(
            f"refused: the band starts out {far:.1f} dB off target, past "
            f"max_target_error_db ({resolved.give_up_beyond_db:g} dB); fix the level or the "
            "crossover before asking for filters"
        )
        return _build_plan(
            name,
            klass,
            resolved,
            opts,
            grid_in,
            measured_db,
            aim_in,
            np.zeros((0, 3)),
            "refused",
            notes,
            0,
            0,
            started,
            trim,
            timer,
        )

    fit = _Fit(grid, residual, resolved, opts, deadline=deadline, timer=timer)
    params, method, fit_notes, iterations, evaluations = fit.run()
    notes.extend(fit_notes)
    return _build_plan(
        name,
        klass,
        resolved,
        opts,
        grid_in,
        measured_db,
        aim_in,
        params,
        method,
        notes,
        iterations,
        evaluations,
        started,
        trim,
        timer,
    )


def _build_plan(
    name: str,
    klass: ChannelClass,
    limits: PeqLimits,
    options: FitOptions,
    grid_in: np.ndarray,
    measured_db: np.ndarray,
    aim_in: np.ndarray,
    params: np.ndarray,
    method: str,
    notes: list[str],
    iterations: int,
    evaluations: int,
    started: float,
    trim: float,
    timer: Callable[[], float],
) -> PeqPlan:
    """Turn a finished fit into the plan: the filters, the predicted curves and the metrics."""
    filters = tuple(
        PeqFilter(freq, q, gain, purpose="boost" if gain > 0.0 else "cut")
        for freq, q, gain in params
    )
    eq_full = eq_curve_db(grid_in, filters, sample_rate_hz=limits.sample_rate_hz)
    fit_grid, residual = _residual_on_fit_grid(
        limits, options, grid_in, measured_db, aim_in, channel=f"{name!r}"
    )
    fit = _Fit(fit_grid, residual - trim, limits, options)
    metrics = _metrics(
        fit,
        params,
        method=method,
        iterations=iterations,
        evaluations=evaluations,
        time_ms=(timer() - started) * 1e3,
        eq_full=eq_full,
    )
    metrics = replace(metrics, trim_hint_db=trim)
    limits.assert_valid(filters)
    return PeqPlan(
        channel=name,
        channel_class=klass.value,
        limits=limits,
        options=options,
        filters=filters,
        freqs=grid_in,
        measured_db=measured_db,
        target_db=aim_in + trim,
        eq_db=eq_full,
        corrected_db=measured_db + eq_full,
        metrics=metrics,
        notes=tuple(notes),
    )


def fit_plan(
    channels: Iterable[ChannelInput | Mapping[str, Any]],
    *,
    limits: PeqLimits | OptimizerLimits | Any | None = None,
    options: FitOptions | None = None,
    time_budget_s: float | None = None,
    timer: Callable[[], float] = time.perf_counter,
) -> PlanSet:
    """Fit a whole room - one plan per channel - and say what it cost.

    ``time_budget_s`` is the budget for the *plan*: each channel gets its share of it (never
    more than its own :attr:`PeqLimits.time_budget_s`), which is what keeps a 7-channel plan
    inside the benchmark's <2 s/channel promise no matter how many channels a room has.  A
    channel that overruns its share returns the greedy answer rather than pushing the plan
    over; it never returns nothing.
    """
    started = timer()
    entries = [ChannelInput.from_mapping(entry) for entry in channels]
    if not entries:
        raise PeqFitError("fit_plan was given no channels")
    opts = options if options is not None else FitOptions()
    share = float(time_budget_s) / len(entries) if time_budget_s is not None else None
    plans: list[PeqPlan] = []
    for entry in entries:
        # No plan-wide budget: each channel answers to its own [optimizer] time_budget_s,
        # which fit_peq applies when it is not given a deadline of its own.
        deadline = None if share is None else timer() + share
        plans.append(fit_peq(entry, limits=limits, options=opts, deadline=deadline, timer=timer))
    return PlanSet(plans=tuple(plans), total_time_ms=(timer() - started) * 1e3)
