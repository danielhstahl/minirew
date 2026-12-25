"""Delay and level extraction from impulse responses (REW time-alignment parity).

This is the REW "Delay" panel: one impulse response per output, and out comes the delay
each output has to be set to, plus the levels that let the gain step cross-check its
SPL-derived trims.  Four things happen here.

**Where each IR starts.**  A deconvolved sweep is not a delta, so "time of arrival" is a
convention, and the convention has to be the one the recorded numbers were made with.
:func:`ir_start` implements the pickers:

``threshold`` (REW's "find IR start", and :func:`ir_start`'s own default)
    find the main peak, walk backwards until the analytic envelope falls
    ``threshold_db`` below it, and interpolate the crossing.  Its bias against the true
    arrival is a couple of samples and - more importantly - *identical for every channel
    measured over the same band*, so it cancels in the relative delay.  Below
    :data:`~minirew.impulse.ONSET_MIN_BANDWIDTH_HZ` of swept bandwidth the wavelet front
    is smeared over ~1/B seconds, the walk-back lands in that pre-ring and is biased by
    milliseconds, so a narrow-band IR falls back to the (unbiased) envelope peak and
    reports a wide uncertainty: the same rule
    :func:`minirew.impulse.measure_impulse_response` applies at acquisition time.
``max_energy``
    the robust alternative: slide an energy window (``energy_window_ms``) over the IR,
    take the window holding the most energy, and walk back to where that energy first
    rose above ``threshold_db`` below its own maximum.  A lone noise spike cannot trip it
    the way it trips a threshold walk-back; the price is a window's worth of extra delay
    in the reported number.
``reference``
    do not look at the envelope at all: take the arrival the acquisition stage already
    carried on the impulse response - the timing-reference alignment (electrical loopback,
    or REW's acoustic reference click) when one was wired, which makes it the true acoustic
    flight time, and the self-anchored flight time otherwise (sound-card latency included,
    common to every channel).  This is the mode a narrow-band subwoofer measurement has to
    use, because its envelope says nothing about the front - see :class:`SubMerge`.
``peak``
    the sub-sample main peak of the envelope, nothing else.

``auto`` (the default of :func:`extract_delays`) takes ``reference`` whenever the channel
carries an arrival and ``threshold`` when it only carries samples, so a run straight out of
:func:`~minirew.impulse.measure_impulse_response` is timed the way it was measured and a
bare IR array is still measurable.

**Distance.**  An arrival is a path length: :func:`distance_m` turns a flight time into
metres at ``SPEED_OF_SOUND_M_S``.  Absolute distances are only honest for ``reference``
channels (a ``self``-aligned IR still carries the sound card's own latency, common to
every channel), so the relative figure - arrival minus earliest arrival - is reported
alongside it, and against the rig geometry when the caller passes ``expected_distances_m``.

**Delay.**  Relative delay is ``arrival[c] - arrival[reference]`` against the speaker the
operator chose (REW makes you choose one; the reference rig chose L).  A Flex HT can only
*add* delay, so relative delays become absolute positive-only delays by adding a headroom
offset: :data:`DEFAULT_HEADROOM_MS`, 12 ms reserved for the reference speaker - the value
the reference rig's time-alignment notes used.  Small enough to leave the whole delay word
usable, big enough that a later subwoofer re-measurement or MSO's own sub delay can still
pull a channel *earlier* without going below zero.  ``offset_mode='tight'`` instead spends
the smallest offset that keeps the plan non-negative.  Everything is then clamped into the
device's delay range and every clamp is reported, never hidden.

**Subwoofers.**  Once a sub pair has been merged into one logical sub (MSO, ``mini-lu3.5``),
timing each sub against its own narrow-band IR would overwrite that decision, so the pair
is timed as one entity: the merged measurement's offset sets the front output, and MSO's
sub-to-sub delay is added for the rear one.  If the pair would fall off the bottom of the
device range it is lifted *together*, because only their difference is audible.

The recorded fixture numbers (``tests/fixtures/expected.json``) come out of ``reference =
L``, the 12 ms headroom and the merged-sub rule above: L 12.0, R 12.3, C 11.3525,
SL 9.6032, SR 10.0665, SubFront 1.3387, SubBack 13.1187 ms - asserted to 0.1 ms by
``tests/test_delay.py``.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

import numpy as np

from .errors import DelayExtractionError, PlanningError
from .impulse import (
    ONSET_MIN_BANDWIDTH_HZ,
    ImpulseResponse,
    arrival_uncertainty_ms,
    envelope,
    find_arrival,
)
from .util import (
    SOUND_SPEED_M_S,
    db_to_lin,
    format_table,
    lin_to_db,
    parabolic_vertex,
    rms,
    seconds_to_samples,
)

__all__ = [
    "ARRIVAL_MODES",
    "DEFAULT_DELAY_RANGE_MS",
    "DEFAULT_ENERGY_WINDOW_MS",
    "DEFAULT_HEADROOM_MS",
    "DEFAULT_LEVEL_WINDOW_MS",
    "DEFAULT_THRESHOLD_DB",
    "IR_START_MODES",
    "OFFSET_MODES",
    "AppliedDelay",
    "ArrivalPoint",
    "ChannelDelay",
    "ChannelLevels",
    "DelayPlan",
    "MeasuredIR",
    "SubMerge",
    "SubPair",
    "align_delays",
    "arrival_ms_for_distance",
    "distance_from_positions",
    "distance_m",
    "extract_delays",
    "ir_start",
    "level_trim_hints",
    "measure_levels",
    "relative_delays",
    "resolve_sub_delays",
    "speed_of_sound_m_s",
]

#: The sample-based pickers :func:`ir_start` implements.
IR_START_MODES = ("threshold", "max_energy", "peak")

#: The arrival conventions :meth:`MeasuredIR.arrival` and :func:`extract_delays` accept:
#: the sample-based pickers plus ``auto`` (anchored arrival if there is one, else
#: ``threshold``) and ``reference`` (anchored arrival required).
ARRIVAL_MODES = ("auto", *IR_START_MODES, "reference")

#: How relative delays become absolute ones.  ``headroom`` gives the reference speaker a
#: fixed reserve (a device cannot store a negative delay); ``tight`` spends the smallest
#: offset that keeps every delay non-negative.
OFFSET_MODES = ("headroom", "tight")

#: Milliseconds reserved for the reference speaker.  This is the value the reference rig's
#: time-alignment notes used (``expected.json`` -> ``time_alignment.reference_delay_ms``)
#: and the number the recorded delays are reproduced with.
DEFAULT_HEADROOM_MS = 12.0

#: What an output delay word can hold: unsigned (so 0 at the bottom) and capped by
#: ``minirew.minidsp.config_write.DEFAULT_MAX_DELAY_MS`` at the top - see
#: ``docs/minidsp-xml.md`` §3.  ``tests/test_delay.py`` asserts the two agree.
DEFAULT_DELAY_RANGE_MS = (0.0, 1000.0)

#: Sliding-energy window of the ``max_energy`` picker, in ms.
DEFAULT_ENERGY_WINDOW_MS = 2.0

#: REW's "IR start at peak minus N dB".
DEFAULT_THRESHOLD_DB = 20.0

#: Level window measured after the arrival; ``None`` = the whole IR.
DEFAULT_LEVEL_WINDOW_MS: float | None = None


# ---------------------------------------------------------------------------------
# Speed of sound, distance
# ---------------------------------------------------------------------------------


def speed_of_sound_m_s(temp_c: float = 20.0, humidity: float = 0.0) -> float:
    """Speed of sound in m/s at ``temp_c`` (°C) and ``humidity`` (0..1).

    The temperature term is the usual ``331.3 + 0.606 T``; the humidity term is the small
    water-vapour correction (under 1 m/s at room conditions).  The library default is
    :data:`~minirew.util.SOUND_SPEED_M_S` (343 m/s, what REW assumes) rather than the
    20 °C value, so a delay difference becomes the same metres here as it does in
    ``minirew identify`` and in REW.
    """
    base = 331.3 + 0.606 * float(temp_c)
    wet = 0.0
    if humidity > 0:
        # Empirical: a saturated room at 20 °C is a couple of tenths m/s faster than dry.
        wet = 0.6 * float(humidity) * math.sqrt(max(base, 1.0)) / 3.0
    return float(base + wet)


def distance_m(arrival_ms: float, *, speed_m_s: float = SOUND_SPEED_M_S) -> float:
    """Direct-path distance implied by an arrival time."""
    return float(speed_m_s) * float(arrival_ms) / 1000.0


def arrival_ms_for_distance(meters: float, *, speed_m_s: float = SOUND_SPEED_M_S) -> float:
    """Flight time in ms over a direct path of ``meters``."""
    return 1000.0 * float(meters) / float(speed_m_s)


def distance_from_positions(
    position: Sequence[float], mic: Sequence[float], *, speed_m_s: float = SOUND_SPEED_M_S
) -> tuple[float, float]:
    """``(distance_m, arrival_ms)`` for the straight line between two xyz triplets."""
    if len(position) != 3 or len(mic) != 3:
        raise PlanningError("speaker and microphone positions are xyz triplets of metres")
    delta = [float(a) - float(b) for a, b in zip(position, mic, strict=True)]
    meters = float(math.sqrt(sum(value * value for value in delta)))
    return meters, arrival_ms_for_distance(meters, speed_m_s=speed_m_s)


# ---------------------------------------------------------------------------------
# Arrival pickers
# ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class ArrivalPoint:
    """Where an impulse response starts: which picker said so, and how far to trust it."""

    #: Arrival time used for the delays, on the clock the channel set shares.
    time_ms: float
    #: Position of the arrival inside the stored samples, or None when the arrival came
    #: from an external anchor (a timing-reference measurement) with no samples attached.
    sample: float | None = None
    #: The mode actually used, and the one that was asked for (they differ when a
    #: narrow-band IR falls back from ``threshold`` to ``peak``, or when ``auto`` found an
    #: anchored arrival).
    mode: str = "threshold"
    requested_mode: str = "threshold"
    #: ``self`` / ``reference`` / ``given`` when the arrival was handed over rather than
    #: picked out of the samples; empty when it was picked.
    source: str = ""
    #: Sub-sample position of the main peak, and the threshold the walk-back used (None
    #: for the modes that use no threshold).
    peak_sample: float | None = None
    threshold_db: float | None = None
    #: Swept bandwidth the picker knew about, Hz.
    bandwidth_hz: float | None = None
    #: Reported uncertainty of :attr:`time_ms`, ms (None when unknown).
    uncertainty_ms: float | None = None
    #: Non-empty when the picker had to give up on the requested mode.
    fallback: str = ""

    @property
    def ms(self) -> float:
        return self.time_ms

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "arrival_ms": round(self.time_ms, 4),
            "arrival_sample": None if self.sample is None else round(self.sample, 3),
            "mode": self.mode,
            "requested_mode": self.requested_mode,
            "source": self.source or None,
            "peak_sample": None if self.peak_sample is None else round(self.peak_sample, 3),
            "threshold_db": self.threshold_db,
            "bandwidth_hz": None if self.bandwidth_hz is None else round(self.bandwidth_hz, 1),
            "uncertainty_ms": None
            if self.uncertainty_ms is None
            else round(self.uncertainty_ms, 4),
            "fallback": self.fallback or None,
        }

    def __str__(self) -> str:
        extra = f" (fell back from {self.requested_mode})" if self.fallback else ""
        return f"arrival {self.time_ms:+.4f} ms via {self.mode}{extra}"


def _subsample_peak(env: np.ndarray, index: int) -> float:
    """Sub-sample position of ``env``'s local maximum at ``index``."""
    left = float(env[index - 1]) if index > 0 else 0.0
    right = float(env[index + 1]) if index + 1 < env.size else 0.0
    return float(index) + parabolic_vertex(left, float(env[index]), right)


def _bandwidth_hz(band_hz: tuple[float, float] | None, samplerate: int | None) -> float | None:
    """Swept bandwidth in Hz, or None when the band is unknown (treated as wide)."""
    if band_hz is None:
        return None
    low, high = float(min(band_hz)), float(max(band_hz))
    if samplerate:
        high = min(high, 0.499 * float(samplerate))
    return float(max(high - max(low, 0.0), 1.0))


def _energy_window(h: np.ndarray, window_samples: int) -> np.ndarray:
    """``E[k]`` = energy of the ``window_samples``-long window that *starts* at ``k``."""
    square = np.square(np.asarray(h, dtype=float))
    window = max(1, int(window_samples))
    if window >= square.size:
        return np.array([float(square.sum())])
    cumsum = np.concatenate(([0.0], np.cumsum(square)))
    return cumsum[window:] - cumsum[:-window]


def ir_start(
    h: np.ndarray,
    *,
    samplerate: int,
    mode: str = "threshold",
    threshold_db: float = DEFAULT_THRESHOLD_DB,
    band_hz: tuple[float, float] | None = None,
    search_start: int = 0,
    pre_roll_samples: int = 0,
    energy_window_ms: float = DEFAULT_ENERGY_WINDOW_MS,
    snr_db: float | None = None,
) -> ArrivalPoint:
    """Locate the start of one impulse response.

    ``band_hz`` matters as much as the mode: it is how the picker knows whether the sweep
    could resolve a wavelet front at all (see the module docstring).  Raises
    :class:`~minirew.errors.DelayExtractionError` for a silent or empty IR, and
    :class:`~minirew.errors.PlanningError` for an unknown mode or a ``reference`` request
    with nothing referenced.
    """
    if mode not in IR_START_MODES:
        raise PlanningError(
            f"ir_start picks a sample out of samples; mode must be one of"
            f" {IR_START_MODES}, got {mode!r}. Use 'reference' for an arrival that came"
            " from a timing reference (MeasuredIR.arrival) and 'auto' to pick automatically."
        )
    arr = np.asarray(h, dtype=float).reshape(-1)
    if arr.size == 0:
        raise DelayExtractionError("impulse response is empty; nothing to time")
    if not np.any(arr):
        raise DelayExtractionError("impulse response is silent; nothing to time")
    fs = int(samplerate)
    if fs <= 0:
        raise PlanningError(f"samplerate must be positive, got {samplerate}")
    bandwidth = _bandwidth_hz(band_hz, fs)
    narrow = bandwidth is not None and bandwidth < ONSET_MIN_BANDWIDTH_HZ
    env = envelope(arr)
    snr_linear = 1.0 if snr_db is None else db_to_lin(snr_db)

    if mode == "peak" or (mode == "threshold" and narrow):
        index = int(np.argmax(env))
        sample = _subsample_peak(env, index)
        return ArrivalPoint(
            time_ms=1000.0 * sample / fs,
            sample=sample,
            mode="peak",
            requested_mode=mode,
            peak_sample=sample,
            threshold_db=None,
            bandwidth_hz=bandwidth,
            # A wavelet this wide cannot be timed better than its own lobe, SNR barely helps.
            uncertainty_ms=arrival_uncertainty_ms(bandwidth, snr_linear=1.0),
            fallback=""
            if mode == "peak"
            else f"bandwidth {bandwidth:.0f} Hz cannot resolve an onset",
        )

    if mode == "max_energy":
        window = seconds_to_samples(energy_window_ms / 1000.0, fs)
        energy = _energy_window(arr, window)
        top = int(np.argmax(energy))
        floor = float(energy[top]) * db_to_lin(-abs(threshold_db))
        index = top
        while index > 0 and float(energy[index - 1]) > floor:
            index -= 1
        left = float(energy[index - 1]) if index > 0 else 0.0
        span = float(energy[index]) - left
        crossing = float(index) if span <= 0 or index == 0 else index - 1 + (floor - left) / span
        return ArrivalPoint(
            time_ms=1000.0 * crossing / fs,
            sample=crossing,
            mode="max_energy",
            requested_mode=mode,
            peak_sample=float(top),
            threshold_db=float(threshold_db),
            bandwidth_hz=bandwidth,
            uncertainty_ms=arrival_uncertainty_ms(bandwidth, snr_linear=snr_linear),
        )

    estimate = find_arrival(
        arr,
        threshold_db=threshold_db,
        search_start=search_start,
        pre_roll_samples=pre_roll_samples,
    )
    return ArrivalPoint(
        time_ms=1000.0 * estimate.arrival_sample / fs,
        sample=float(estimate.arrival_sample),
        mode="threshold",
        requested_mode="threshold",
        peak_sample=_subsample_peak(env, estimate.peak_sample),
        threshold_db=float(threshold_db),
        bandwidth_hz=bandwidth,
        uncertainty_ms=arrival_uncertainty_ms(bandwidth, snr_linear=snr_linear),
    )


# ---------------------------------------------------------------------------------
# Levels
# ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class ChannelLevels:
    """Peak and RMS of one impulse response, and how they differ from the reference.

    These are *impulse-response* levels (dBFS of the deconvolved samples), not SPL: an IR
    is proportional to the acoustic gain, so the *difference* between two channels' IR
    levels compares directly with the dB trim SPL solved between them.  That is the
    cross-check the gain step wants - if the IRs and the SPL readings disagree about a
    channel, one of the two measurements is lying.
    """

    peak: float
    peak_dbfs: float
    rms: float
    rms_dbfs: float
    #: ``peak_dbfs - rms_dbfs`` over whatever was measured.
    crest_db: float
    #: Level relative to the reference channel, in dB (positive = quieter than the
    #: reference, i.e. it needs a boost).
    relative_peak_db: float | None = None
    relative_rms_db: float | None = None
    #: What was measured: ``full`` (the whole IR) or ``window``.
    window: str = "full"

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "peak_dbfs": round(self.peak_dbfs, 3),
            "rms_dbfs": round(self.rms_dbfs, 3),
            "crest_db": round(self.crest_db, 3),
            "relative_peak_db": None
            if self.relative_peak_db is None
            else round(self.relative_peak_db, 3),
            "relative_rms_db": None
            if self.relative_rms_db is None
            else round(self.relative_rms_db, 3),
            "window": self.window,
        }


def measure_levels(
    h: np.ndarray,
    *,
    samplerate: int | None = None,
    start_sample: float | None = None,
    window_ms: float | None = DEFAULT_LEVEL_WINDOW_MS,
) -> ChannelLevels:
    """Peak/RMS of an IR, optionally limited to ``window_ms`` starting at ``start_sample``."""
    arr = np.asarray(h, dtype=float).reshape(-1)
    if arr.size == 0:
        raise DelayExtractionError("impulse response is empty; no level to measure")
    start = 0 if start_sample is None else max(0, int(math.floor(start_sample)))
    stop = arr.size
    if window_ms is not None:
        if not samplerate:
            raise PlanningError("window_ms needs a samplerate")
        stop = min(
            arr.size, start + max(1, seconds_to_samples(float(window_ms) / 1000.0, int(samplerate)))
        )
    window = arr[start:stop]
    if window.size == 0:
        raise DelayExtractionError("the level window fell outside the impulse response")
    peak = float(np.max(np.abs(window)))
    level = float(rms(window))
    peak_dbfs = float(lin_to_db(max(peak, 1e-12)))
    rms_dbfs = float(lin_to_db(max(level, 1e-12)))
    return ChannelLevels(
        peak=peak,
        peak_dbfs=peak_dbfs,
        rms=level,
        rms_dbfs=rms_dbfs,
        crest_db=peak_dbfs - rms_dbfs,
        window="full" if window_ms is None and start == 0 else "window",
    )


# ---------------------------------------------------------------------------------
# One measured channel
# ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class MeasuredIR:
    """One channel's impulse response, plus whatever the acquisition stage knew."""

    name: str
    #: The deconvolved samples.  Optional: a channel may carry only an arrival (a
    #: timing-reference measurement handed over as a number, e.g. a merged sub re-check).
    h: np.ndarray | None = None
    samplerate: int | None = None
    #: Direct-path arrival in ms, on the clock this set of channels shares.  For an
    #: :class:`~minirew.impulse.ImpulseResponse` this is what
    #: :func:`~minirew.impulse.measure_impulse_response` anchored: the true acoustic
    #: flight time with ``alignment='reference'``, sound-card latency included with
    #: ``'self'`` (common to every channel, so it cancels in a relative delay).
    arrival_ms: float | None = None
    #: Per-channel override of :func:`extract_delays`' ``mode`` (None = use the global).
    arrival_mode: str | None = None
    #: Where :attr:`arrival_ms` came from: ``reference`` / ``self`` (an
    #: :class:`~minirew.impulse.ImpulseResponse`' own alignment), ``given`` (a number handed
    #: over) or empty (samples only, so the delay step has to detect the arrival itself).
    arrival_source: str = ""
    band_hz: tuple[float, float] | None = None
    snr_db: float | None = None
    uncertainty_ms: float | None = None
    #: Device output this channel drives, when known (used to emit a write plan).
    output: int | None = None
    #: ``satellite`` / ``sub``: carried through for reporting; it changes no maths.
    role: str = "satellite"
    group: str = ""
    note: str = ""

    @classmethod
    def from_impulse(
        cls,
        name: str,
        ir: ImpulseResponse,
        *,
        band_hz: tuple[float, float] | None = None,
        output: int | None = None,
        role: str = "satellite",
        group: str = "",
        anchored: bool = True,
        arrival_mode: str | None = None,
    ) -> MeasuredIR:
        """Wrap an :class:`~minirew.impulse.ImpulseResponse`.

        ``anchored=False`` drops the acquisition stage's arrival so the delay step has to
        re-detect it from the samples.  The band and SNR it recorded are always carried
        over, because the pickers need the band to choose onset-versus-peak.
        """
        meta = dict(getattr(ir, "meta", {}) or {})
        band = band_hz
        if band is None:
            recorded = meta.get("band_hz")
            if recorded is not None:
                band = (float(recorded[0]), float(recorded[1]))
        flight = getattr(ir, "flight_samples", None)
        arrival = None
        if anchored and flight is not None:
            arrival = 1000.0 * float(flight) / float(ir.samplerate)
        uncertainty = meta.get("arrival_uncertainty_ms")
        return cls(
            name=name,
            h=np.asarray(ir.h, dtype=float),
            samplerate=int(ir.samplerate),
            arrival_ms=arrival,
            arrival_mode=arrival_mode,
            arrival_source=str(getattr(ir, "alignment", "") or ""),
            band_hz=band,
            snr_db=None if ir.snr_db is None else float(ir.snr_db),
            uncertainty_ms=None if uncertainty is None else float(uncertainty),
            output=output,
            role=role,
            group=group,
        )

    @classmethod
    def coerce(
        cls, name: str, value: Any, *, samplerate: int | None = None, **kw: Any
    ) -> MeasuredIR:
        """Accept a ``MeasuredIR``, an ``ImpulseResponse``, raw samples or a bare arrival."""
        if isinstance(value, MeasuredIR):
            return value if not kw else replace(value, **kw)
        if isinstance(value, ImpulseResponse):
            return cls.from_impulse(name, value, **kw)
        if isinstance(value, int | float) and not isinstance(value, bool):
            return cls(
                name=name,
                arrival_ms=float(value),
                arrival_source="given",
                samplerate=samplerate,
                **kw,
            )
        arr = np.asarray(value, dtype=float).reshape(-1)
        if samplerate is None:
            raise PlanningError(f"samplerate is required to time channel {name!r} from samples")
        return cls(name=name, h=arr, samplerate=int(samplerate), **kw)

    def arrival(
        self,
        *,
        mode: str = "auto",
        threshold_db: float = DEFAULT_THRESHOLD_DB,
        energy_window_ms: float = DEFAULT_ENERGY_WINDOW_MS,
    ) -> ArrivalPoint:
        """This channel's arrival, honouring ``mode`` (and any per-channel override).

        ``auto`` trusts the arrival the acquisition stage carried and falls back to the
        threshold picker when the channel holds samples only; ``reference`` requires that
        carried arrival; the other three force detection from the samples.
        """
        effective = self.arrival_mode or mode
        if effective not in ARRIVAL_MODES:
            raise PlanningError(f"arrival mode must be one of {ARRIVAL_MODES}, got {effective!r}")
        if effective == "reference" and self.arrival_ms is None:
            raise DelayExtractionError(
                f"channel {self.name!r} carries no arrival to reference: re-measure it against"
                " the timing reference, or time it from its samples with mode='threshold'"
            )
        trust = effective == "reference" or (effective == "auto" and self.arrival_ms is not None)
        if trust or self.h is None:
            if self.arrival_ms is None:
                raise DelayExtractionError(
                    f"channel {self.name!r} carries no timing-reference arrival and no"
                    " samples to detect one from"
                )
            return ArrivalPoint(
                time_ms=float(self.arrival_ms),
                sample=None,
                mode="reference",
                requested_mode=effective,
                bandwidth_hz=_bandwidth_hz(self.band_hz, self.samplerate),
                uncertainty_ms=self.uncertainty_ms,
                source=self.arrival_source or "given",
            )
        if self.samplerate is None:
            raise PlanningError(f"channel {self.name!r} has samples but no samplerate")
        point = ir_start(
            self.h,
            samplerate=self.samplerate,
            mode=effective if effective in IR_START_MODES else "threshold",
            threshold_db=threshold_db,
            band_hz=self.band_hz,
            energy_window_ms=energy_window_ms,
            snr_db=self.snr_db,
        )
        if point.uncertainty_ms is None and self.uncertainty_ms is not None:
            point = replace(point, uncertainty_ms=self.uncertainty_ms)
        return replace(point, source=self.arrival_source)

    def levels(
        self,
        *,
        arrival: ArrivalPoint | None = None,
        window_ms: float | None = DEFAULT_LEVEL_WINDOW_MS,
    ) -> ChannelLevels | None:
        """Peak/RMS of this channel, or None when it carries no samples."""
        if self.h is None:
            return None
        start = None
        if window_ms is not None and arrival is not None and arrival.sample is not None:
            start = arrival.sample
        return measure_levels(
            self.h,
            samplerate=self.samplerate,
            start_sample=start,
            window_ms=window_ms,
        )


def _as_measured(
    channels: Iterable[MeasuredIR] | Mapping[str, Any],
    *,
    samplerate: int | None = None,
) -> list[MeasuredIR]:
    """Normalise the caller's channel set into a list of :class:`MeasuredIR`."""
    items: list[tuple[str, Any]]
    if isinstance(channels, Mapping):
        items = list(channels.items())
    else:
        items = []
        for value in channels:
            channel = MeasuredIR.coerce(
                str(getattr(value, "name", "")), value, samplerate=samplerate
            )
            items.append((channel.name, channel))
    out: list[MeasuredIR] = []
    seen: set[str] = set()
    for name, value in items:
        channel = MeasuredIR.coerce(name, value, samplerate=samplerate)
        if not channel.name:
            raise PlanningError("every channel needs a name")
        if channel.name in seen:
            raise PlanningError(f"channel {channel.name!r} appears twice in the channel set")
        seen.add(channel.name)
        out.append(channel)
    if not out:
        raise PlanningError("no channels to time; pass at least one impulse response")
    return out


# ---------------------------------------------------------------------------------
# Relative -> absolute
# ---------------------------------------------------------------------------------


def relative_delays(
    arrivals: Mapping[str, float] | Sequence[tuple[str, float]],
    *,
    reference: str | None = None,
) -> tuple[str, dict[str, float]]:
    """``(reference, {channel: arrival[c] - arrival[reference]})``.

    ``reference`` defaults to the channel with the earliest arrival, which is the
    convention that needs the least headroom; REW leaves the choice to the operator, and
    the reference rig's notes chose L.
    """
    table = {str(name): float(value) for name, value in dict(arrivals).items()}
    if not table:
        raise PlanningError("no channels to time; pass at least one impulse response")
    if reference is None:
        reference = min(table, key=lambda name: table[name])
    elif reference not in table:
        raise PlanningError(
            f"reference channel {reference!r} is not in the channel set ({', '.join(sorted(table))})"
        )
    base = table[reference]
    return str(reference), {name: value - base for name, value in table.items()}


@dataclass(frozen=True)
class SubMerge:
    """The merged-subwoofer decision: two outputs, one logical sub.

    MSO (and ``mini-lu3.5``) optimise a sub pair as one entity.  After that, timing each
    sub against its own narrow-band IR would overwrite what MSO did, so the pair is timed
    as a unit: the merged measurement's offset sets the front output and
    ``relative_delay_ms`` - MSO's sub-to-sub delay, rear minus front - sets the rear one.
    ``merged_offset_ms`` is that offset (against the same reference speaker as everything
    else) when the caller already has the number; ``merged`` is the measurement it came
    from, when there is one to time here.
    """

    front: str = "SubFront"
    rear: str = "SubBack"
    relative_delay_ms: float = 0.0
    merged_offset_ms: float | None = None
    merged: MeasuredIR | None = None
    #: Name the tables and JSON use for the merged entity.
    label: str = "Sub (merged)"

    def offset_ms(
        self,
        reference_arrival_ms: float,
        *,
        mode: str = "auto",
        threshold_db: float = DEFAULT_THRESHOLD_DB,
        energy_window_ms: float = DEFAULT_ENERGY_WINDOW_MS,
    ) -> float:
        """The merged pair's offset against the reference speaker, in ms."""
        if self.merged is not None:
            arrival = self.merged.arrival(
                mode=mode,
                threshold_db=threshold_db,
                energy_window_ms=energy_window_ms,
            )
            return arrival.time_ms - float(reference_arrival_ms)
        if self.merged_offset_ms is None:
            raise PlanningError(
                "a merged sub pair needs merged_offset_ms or the merged measurement to time"
            )
        return float(self.merged_offset_ms)

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "front": self.front,
            "rear": self.rear,
            "relative_delay_ms": round(self.relative_delay_ms, 4),
            "merged_offset_ms": None
            if self.merged_offset_ms is None
            else round(float(self.merged_offset_ms), 4),
        }


@dataclass(frozen=True)
class SubPair:
    """Resolved delays for a merged sub pair."""

    front: str
    rear: str
    front_delay_ms: float
    rear_delay_ms: float
    #: ``rear - front`` as actually produced (equal to the requested delay unless the pair
    #: could not fit the device range at all).
    relative_delay_ms: float
    offset_ms: float
    #: How much the whole pair had to be lifted to stay inside the range.
    lifted_ms: float = 0.0
    #: Whether the pair does *not* fit (its own relative delay had to be cut).
    clamped: bool = False
    warnings: tuple[str, ...] = ()


def resolve_sub_delays(
    pair: SubMerge,
    *,
    offset_ms: float,
    applied_offset_ms: float,
    delay_range_ms: tuple[float, float] = DEFAULT_DELAY_RANGE_MS,
) -> SubPair:
    """Turn a merged pair's offset plus MSO's relative delay into two device delays.

    The pair moves up *together* when the front sub would fall below the device range, so
    the difference MSO solved for survives; only when the pair cannot fit at all is the
    rear one clamped, and then it is said out loud.
    """
    low, high = float(delay_range_ms[0]), float(delay_range_ms[1])
    relative = float(pair.relative_delay_ms)
    front = float(applied_offset_ms) + float(offset_ms)
    warnings: list[str] = []
    lifted = 0.0
    clamped = False
    if front < low:
        lifted = low - front
        front = low
        warnings.append(
            f"{pair.front}/{pair.rear} lifted {lifted:.4f} ms to stay inside the device delay"
            f" range; the {relative:.4f} ms sub-to-sub delay is preserved"
        )
    rear = front + relative
    if rear < low:
        shift = low - rear
        front, rear = front + shift, rear + shift
        lifted += shift
        warnings.append(
            f"{pair.front}/{pair.rear} lifted {shift:.4f} ms: the rear sub's relative delay"
            " would have gone negative"
        )
    if rear > high:
        rear = high
        clamped = True
        warnings.append(
            f"{pair.rear} clamped to {high:.3f} ms: the sub-to-sub delay does not fit the"
            " device range"
        )
    if front > high:
        front = high
        clamped = True
        warnings.append(f"{pair.front} clamped to {high:.3f} ms")
    return SubPair(
        front=pair.front,
        rear=pair.rear,
        front_delay_ms=float(front),
        rear_delay_ms=float(rear),
        relative_delay_ms=float(rear - front),
        offset_ms=float(offset_ms),
        lifted_ms=float(lifted),
        clamped=clamped,
        warnings=tuple(warnings),
    )


@dataclass(frozen=True)
class AppliedDelay:
    """One channel's requested delay, the value that survived the clamp, and where."""

    requested_ms: float
    delay_ms: float
    clamped: str | None = None


def align_delays(
    relative: Mapping[str, float],
    *,
    offset_mode: str = "headroom",
    headroom_ms: float = DEFAULT_HEADROOM_MS,
    delay_range_ms: tuple[float, float] = DEFAULT_DELAY_RANGE_MS,
) -> tuple[float, dict[str, AppliedDelay]]:
    """``(applied_offset, {channel: AppliedDelay})`` from relative delays.

    ``headroom`` puts the reference speaker ``headroom_ms`` down and everything else
    relative to it; ``tight`` spends the least offset that keeps the plan non-negative.
    Both clamp into ``delay_range_ms`` and report every channel they had to clamp.
    """
    if offset_mode not in OFFSET_MODES:
        raise PlanningError(f"offset mode must be one of {OFFSET_MODES}, got {offset_mode!r}")
    if not relative:
        raise PlanningError("no channels to align; pass at least one relative delay")
    low, high = float(delay_range_ms[0]), float(delay_range_ms[1])
    if high < low:
        raise PlanningError(f"delay range {delay_range_ms} is empty")
    if offset_mode == "tight":
        offset = max(low, low - min(float(v) for v in relative.values()))
    else:
        offset = float(headroom_ms)
    out: dict[str, AppliedDelay] = {}
    for name, value in relative.items():
        wanted = offset + float(value)
        if wanted < low:
            out[name] = AppliedDelay(requested_ms=wanted, delay_ms=low, clamped="low")
        elif wanted > high:
            out[name] = AppliedDelay(requested_ms=wanted, delay_ms=high, clamped="high")
        else:
            out[name] = AppliedDelay(requested_ms=wanted, delay_ms=wanted)
    return float(offset), out


# ---------------------------------------------------------------------------------
# The plan
# ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class ChannelDelay:
    """One channel: arrival, distance, level and the delay that came out of them."""

    name: str
    #: Arrival on the shared clock, ms.
    arrival_ms: float
    #: Delay relative to the reference speaker, ms (negative = arrives earlier).
    relative_ms: float
    #: What to write to the device: relative delay plus the applied offset, clamped.
    delay_ms: float
    #: :attr:`delay_ms` before the device clamp (equal when nothing was clamped).
    requested_delay_ms: float
    #: ``None``, ``"low"`` or ``"high"``.
    clamped: str | None = None
    mode: str = "threshold"
    requested_mode: str = "threshold"
    fallback: str = ""
    #: Distance implied by the arrival.  Absolute only for reference-mode channels; see
    #: :attr:`relative_distance_m`.
    distance_m: float = 0.0
    #: Distance implied by ``arrival - earliest arrival``: the figure that is meaningful
    #: whatever the clock offset.
    relative_distance_m: float = 0.0
    #: Rig geometry, when the caller passed it, and the residual against it.
    expected_distance_m: float | None = None
    distance_error_m: float | None = None
    uncertainty_ms: float | None = None
    levels: ChannelLevels | None = None
    output: int | None = None
    role: str = "satellite"
    group: str = ""
    note: str = ""

    @property
    def needs_headroom_ms(self) -> float:
        """The offset this channel alone would have needed to stay non-negative."""
        return max(0.0, -self.relative_ms)

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "channel": self.name,
            "arrival_ms": round(self.arrival_ms, 4),
            "relative_ms": round(self.relative_ms, 4),
            "delay_ms": round(self.delay_ms, 4),
            "requested_delay_ms": round(self.requested_delay_ms, 4),
            "clamped": self.clamped,
            "mode": self.mode,
            "requested_mode": self.requested_mode,
            "fallback": self.fallback or None,
            "distance_m": round(self.distance_m, 4),
            "relative_distance_m": round(self.relative_distance_m, 4),
            "expected_distance_m": None
            if self.expected_distance_m is None
            else round(self.expected_distance_m, 4),
            "distance_error_m": None
            if self.distance_error_m is None
            else round(self.distance_error_m, 4),
            "uncertainty_ms": None
            if self.uncertainty_ms is None
            else round(self.uncertainty_ms, 4),
            "levels": None if self.levels is None else self.levels.to_json_dict(),
            "output": self.output,
            "role": self.role,
            "group": self.group or None,
            "note": self.note or None,
        }


@dataclass(frozen=True)
class DelayPlan:
    """A complete, device-ready set of output delays, plus the levels to cross-check."""

    channels: list[ChannelDelay]
    reference: str
    applied_offset_ms: float
    offset_mode: str = "headroom"
    headroom_ms: float = DEFAULT_HEADROOM_MS
    mode: str = "auto"
    threshold_db: float = DEFAULT_THRESHOLD_DB
    delay_range_ms: tuple[float, float] = DEFAULT_DELAY_RANGE_MS
    speed_m_s: float = SOUND_SPEED_M_S
    #: Per-channel arrival detail (picker, band, fallback).
    arrivals: dict[str, ArrivalPoint] = field(default_factory=dict)
    #: The merged-sub decision that shaped the sub delays, if any.
    sub_merge: dict[str, Any] | None = None
    #: Non-zero when a merged sub pair had to move to stay inside the device range.
    sub_lifted_ms: float = 0.0
    warnings: list[str] = field(default_factory=list)

    # -- views ---------------------------------------------------------------

    def by_channel(self) -> dict[str, ChannelDelay]:
        return {c.name: c for c in self.channels}

    @property
    def delays_ms(self) -> dict[str, float]:
        return {c.name: c.delay_ms for c in self.channels}

    @property
    def relative_ms(self) -> dict[str, float]:
        return {c.name: c.relative_ms for c in self.channels}

    @property
    def arrivals_ms(self) -> dict[str, float]:
        return {c.name: c.arrival_ms for c in self.channels}

    @property
    def levels(self) -> dict[str, ChannelLevels]:
        return {c.name: c.levels for c in self.channels if c.levels is not None}

    @property
    def spread_ms(self) -> float:
        """Spread of the relative delays - the delay headroom this plan really needs."""
        if not self.channels:
            return 0.0
        values = [c.relative_ms for c in self.channels]
        return float(max(values) - min(values))

    @property
    def total_spread_ms(self) -> float:
        values = [c.delay_ms for c in self.channels]
        return 0.0 if not values else float(max(values) - min(values))

    @property
    def clamped(self) -> list[str]:
        return [c.name for c in self.channels if c.clamped]

    @property
    def feasible(self) -> bool:
        """True when nothing had to be clamped or lifted to fit the device."""
        return not self.clamped and self.sub_lifted_ms <= 0.0

    def output_samples(self, samplerate: int = 48_000) -> dict[str, int]:
        """Whole-sample delays, as a Flex HT stores them (round to nearest)."""
        fs = int(samplerate)
        if fs <= 0:
            raise PlanningError(f"samplerate must be positive, got {samplerate}")
        return {c.name: int(math.floor(c.delay_ms * fs / 1000.0 + 0.5)) for c in self.channels}

    def quantised_ms(self, samplerate: int = 48_000) -> dict[str, float]:
        """The delays rounded to whole samples, expressed back in ms."""
        fs = int(samplerate)
        return {name: 1000.0 * n / fs for name, n in self.output_samples(fs).items()}

    def per_output_ms(self, outputs: Mapping[str, int] | None = None) -> dict[int, float]:
        """``{output_number: delay_ms}`` for a device write plan.

        Channels carry their own output when they can (``MeasuredIR.from_impulse``, or a
        ``Rig``/``Layout``); ``outputs`` fills the gaps as ``{channel: output}``.
        """
        extra = dict(outputs or {})
        out: dict[int, float] = {}
        for channel in self.channels:
            output = channel.output if channel.output is not None else extra.get(channel.name)
            if output is None:
                raise PlanningError(
                    f"channel {channel.name!r} has no output number; pass"
                    f" outputs={{'{channel.name}': n}} or set it on the rig"
                )
            out[int(output)] = channel.delay_ms
        return out

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "reference": self.reference,
            "offset_mode": self.offset_mode,
            "headroom_ms": round(self.headroom_ms, 4),
            "applied_offset_ms": round(self.applied_offset_ms, 4),
            "arrival_mode": self.mode,
            "threshold_db": self.threshold_db,
            "delay_range_ms": [self.delay_range_ms[0], self.delay_range_ms[1]],
            "speed_of_sound_m_s": self.speed_m_s,
            "spread_ms": round(self.spread_ms, 4),
            "feasible": self.feasible,
            "clamped": self.clamped,
            "sub_merge": self.sub_merge,
            "warnings": self.warnings,
            "channels": [c.to_json_dict() for c in self.channels],
        }

    def table(self) -> str:
        rows = []
        for c in self.channels:
            levels = c.levels
            rows.append(
                [
                    c.name,
                    f"{c.arrival_ms:+.4f}",
                    f"{c.relative_ms:+.4f}",
                    f"{c.delay_ms:.4f}",
                    c.mode,
                    f"{c.relative_distance_m:.2f}",
                    "" if levels is None else f"{levels.peak_dbfs:.1f}",
                    "" if levels is None else f"{levels.rms_dbfs:.1f}",
                    "" if c.uncertainty_ms is None else f"{c.uncertainty_ms:.3f}",
                    c.clamped or "",
                    c.note,
                ]
            )
        return format_table(
            [
                "channel",
                "arrival/ms",
                "rel/ms",
                "delay/ms",
                "how",
                "path/m",
                "peak",
                "rms",
                "+/-ms",
                "clamp",
                "note",
            ],
            rows,
            align="<<>><>><<<<",
        )

    def summary(self) -> str:
        clamped = "" if self.feasible else f", {len(self.clamped) or 1} adjusted"
        merged = "" if self.sub_merge is None else ", subs merged"
        return (
            f"{len(self.channels)} channels aligned to {self.reference!r} with"
            f" {self.mode}, offset {self.applied_offset_ms:.3f} ms"
            f" ({self.offset_mode}), spread {self.spread_ms:.3f} ms{clamped}{merged}"
        )


def extract_delays(
    channels: Iterable[MeasuredIR] | Mapping[str, Any],
    *,
    samplerate: int | None = None,
    reference: str | None = None,
    mode: str = "auto",
    threshold_db: float = DEFAULT_THRESHOLD_DB,
    energy_window_ms: float = DEFAULT_ENERGY_WINDOW_MS,
    level_window_ms: float | None = DEFAULT_LEVEL_WINDOW_MS,
    offset_mode: str = "headroom",
    headroom_ms: float = DEFAULT_HEADROOM_MS,
    delay_range_ms: tuple[float, float] = DEFAULT_DELAY_RANGE_MS,
    sub_merge: SubMerge | None = None,
    expected_distances_m: Mapping[str, float] | None = None,
    speed_m_s: float = SOUND_SPEED_M_S,
) -> DelayPlan:
    """Per-output arrival, distance, level and delay from a set of impulse responses.

    ``channels`` is a mapping ``{name: ir}`` or a sequence of :class:`MeasuredIR`; a value
    may be samples, an :class:`~minirew.impulse.ImpulseResponse` or a bare arrival in ms
    (a timing-reference number).  ``samplerate`` is only needed for raw samples passed
    without one.  The result is a :class:`DelayPlan`, ready for ``minirew xml write``.
    """
    measured = _as_measured(channels, samplerate=samplerate)
    by_name = {c.name: c for c in measured}
    points = {
        c.name: c.arrival(mode=mode, threshold_db=threshold_db, energy_window_ms=energy_window_ms)
        for c in measured
    }
    chosen, relative = relative_delays(
        {name: point.time_ms for name, point in points.items()}, reference=reference
    )
    earliest = min(point.time_ms for point in points.values())
    applied_offset, applied = align_delays(
        relative, offset_mode=offset_mode, headroom_ms=headroom_ms, delay_range_ms=delay_range_ms
    )

    warnings: list[str] = []
    merge_report: dict[str, Any] | None = None
    merge_label = "merged sub pair"
    pair: SubPair | None = None
    if sub_merge is not None:
        for name in (sub_merge.front, sub_merge.rear):
            if name not in by_name:
                raise PlanningError(
                    f"the merged sub pair names {name!r}, which is not in the channel set"
                )
        merged_offset = sub_merge.offset_ms(
            points[chosen].time_ms,
            mode=mode,
            threshold_db=threshold_db,
            energy_window_ms=energy_window_ms,
        )
        pair = resolve_sub_delays(
            sub_merge,
            offset_ms=merged_offset,
            applied_offset_ms=applied_offset,
            delay_range_ms=delay_range_ms,
        )
        warnings.extend(pair.warnings)
        merge_label = f"merged sub pair ({sub_merge.label})"
        merge_report = {
            **sub_merge.to_json_dict(),
            "merged_offset_ms": round(merged_offset, 4),
            "front_relative_ms": round(relative[sub_merge.front], 4),
            "rear_relative_ms": round(relative[sub_merge.rear], 4),
            "measured_relative_ms": round(relative[sub_merge.rear] - relative[sub_merge.front], 4),
            "lifted_ms": round(pair.lifted_ms, 4),
            "relative_delay_applied_ms": round(pair.relative_delay_ms, 4),
        }

    reference_levels = by_name[chosen].levels(arrival=points[chosen], window_ms=level_window_ms)
    out: list[ChannelDelay] = []
    for channel in measured:
        name = channel.name
        point = points[name]
        if pair is not None and name in (pair.front, pair.rear):
            delay = pair.front_delay_ms if name == pair.front else pair.rear_delay_ms
            requested = delay
            clamp: str | None = "high" if pair.clamped and name == pair.rear else None
            note = f"{merge_label}: delay from the merged measurement"
        else:
            applied_channel = applied[name]
            delay = applied_channel.delay_ms
            requested = applied_channel.requested_ms
            clamp = applied_channel.clamped
            note = ""
            if clamp == "low":
                warnings.append(
                    f"{name}: delay would have been {requested:.4f} ms, below the device range"
                    f" ({delay_range_ms[0]:.3f} ms); clamped to {delay:.3f} ms"
                )
            elif clamp == "high":
                warnings.append(
                    f"{name}: delay would have been {requested:.4f} ms, above the device range"
                    f" ({delay_range_ms[1]:.3f} ms); clamped to {delay:.3f} ms"
                )
        levels = channel.levels(arrival=point, window_ms=level_window_ms)
        if levels is not None:
            if name == chosen:
                levels = replace(levels, relative_peak_db=0.0, relative_rms_db=0.0)
            elif reference_levels is not None:
                levels = replace(
                    levels,
                    relative_peak_db=levels.peak_dbfs - reference_levels.peak_dbfs,
                    relative_rms_db=levels.rms_dbfs - reference_levels.rms_dbfs,
                )
        expected = None if expected_distances_m is None else expected_distances_m.get(name)
        distance = distance_m(point.time_ms, speed_m_s=speed_m_s)
        out.append(
            ChannelDelay(
                name=name,
                arrival_ms=point.time_ms,
                relative_ms=relative[name],
                delay_ms=float(delay),
                requested_delay_ms=float(requested),
                clamped=clamp,
                mode=point.mode,
                requested_mode=point.requested_mode,
                fallback=point.fallback,
                distance_m=distance,
                relative_distance_m=distance_m(point.time_ms - earliest, speed_m_s=speed_m_s),
                expected_distance_m=None if expected is None else float(expected),
                distance_error_m=None if expected is None else distance - float(expected),
                uncertainty_ms=point.uncertainty_ms,
                levels=levels,
                output=channel.output,
                role=channel.role,
                group=channel.group,
                note=note,
            )
        )
    for channel in measured:
        point = points[channel.name]
        if point.fallback:
            warnings.append(
                f"{channel.name}: {point.requested_mode} arrival fell back to {point.mode}"
                f" - {point.fallback}"
            )
    return DelayPlan(
        channels=sorted(out, key=lambda c: c.arrival_ms),
        reference=chosen,
        applied_offset_ms=applied_offset,
        offset_mode=offset_mode,
        headroom_ms=float(headroom_ms),
        mode=mode,
        threshold_db=float(threshold_db),
        delay_range_ms=(float(delay_range_ms[0]), float(delay_range_ms[1])),
        speed_m_s=float(speed_m_s),
        arrivals=points,
        sub_merge=merge_report,
        sub_lifted_ms=0.0 if pair is None else pair.lifted_ms,
        warnings=warnings,
    )


def level_trim_hints(plan: DelayPlan, *, use: str = "peak") -> dict[str, float]:
    """The relative trims the IR levels imply, for cross-checking the SPL solution.

    Same sign convention as :func:`minirew.spl.solve_gain_trims` (positive = boost), with
    the plan's reference channel as the zero point - exactly the SPL workflow's
    "bring everything to the left channel" first pass.  A channel whose IR disagrees with
    its SPL reading shows up here as a trim the gain step did not ask for.
    """
    if use not in ("peak", "rms"):
        raise PlanningError(f"use must be 'peak' or 'rms', got {use!r}")
    attribute = "relative_peak_db" if use == "peak" else "relative_rms_db"
    out: dict[str, float] = {}
    for channel in plan.channels:
        levels = channel.levels
        value = None if levels is None else getattr(levels, attribute)
        if value is not None:
            out[channel.name] = -float(value)
    return out
