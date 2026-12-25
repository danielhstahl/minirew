"""SPL measurement and the channel gain-trim solver.

Two things the acquisition epic owes the optimizer:

* :class:`SPLMeter` - a class-1-style sound level meter over a capture: Leq plus
  a fast/slow exponential trace, with A/B/C/Z frequency weighting and an absolute
  calibration (:class:`~minirew.calibration.SPLCalibration`) that maps full scale
  to pascals.  This is what produces the "SPL level for every output and mic
  position" number of the epic's deliverable.
* :func:`solve_gain_trims` - given one SPL reading per output (all taken with the
  same drive level) and a target level per channel group, the output gain trims
  that bring every speaker to its target, honouring the Flex HT's trim range and
  step size, and reporting the channels that physically cannot get there.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from .calibration import SPLCalibration, apply_weighting, exponential_average_db
from .errors import MinirewError
from .util import (
    db_to_lin,
    energy_mean_db,
    format_table,
    lin_to_db,
    rms,
)


@dataclass(frozen=True)
class SPLReading:
    """One level measurement at the microphone."""

    spl_db: float
    leq_dbfs: float
    peak_dbfs: float
    weighting: str = "z"
    time_weight: str = "slow"
    samples: int = 0
    noise_floor_dbfs: float | None = None
    channel: str | None = None
    position: str | None = None
    play_level_dbfs: float | None = None
    #: What this channel is supposed to play at, from the rig file (``spl_target_db``).
    target_db: float | None = None

    @property
    def error_db(self) -> float | None:
        """Signed level error against the target (positive = too loud)."""
        return None if self.target_db is None else float(self.spl_db - self.target_db)

    @property
    def required_trim_db(self) -> float | None:
        """Gain change that would hit the target (the raw, unquantised value)."""
        return None if self.error_db is None else float(-self.error_db)

    @property
    def snr_db(self) -> float | None:
        if self.noise_floor_dbfs is None:
            return None
        return float(self.leq_dbfs - self.noise_floor_dbfs)

    @property
    def reliable(self) -> bool:
        """False when the reading is within a few dB of the noise floor."""
        snr = self.snr_db
        return snr is None or snr >= 10.0

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "spl_db": round(self.spl_db, 2),
            "leq_dbfs": round(self.leq_dbfs, 2),
            "peak_dbfs": round(self.peak_dbfs, 2),
            "weighting": self.weighting,
            "time_weight": self.time_weight,
            "samples": self.samples,
            "noise_floor_dbfs": None
            if self.noise_floor_dbfs is None
            else round(self.noise_floor_dbfs, 2),
            "snr_db": None if self.snr_db is None else round(self.snr_db, 2),
            "channel": self.channel,
            "position": self.position,
            "play_level_dbfs": self.play_level_dbfs,
            "target_db": None if self.target_db is None else round(self.target_db, 2),
            "error_db": None if self.error_db is None else round(self.error_db, 2),
        }

    def __str__(self) -> str:
        label = "" if self.channel is None else f"{self.channel}: "
        snr = "" if self.snr_db is None else f", snr {self.snr_db:.1f} dB"
        error = "" if self.error_db is None else f", {self.error_db:+.1f} dB vs target"
        return f"{label}{self.spl_db:.1f} dB {self.weighting.upper()} ({self.time_weight}) [{self.leq_dbfs:.1f} dBFS{snr}{error}]"


class SPLMeter:
    """Absolute SPL meter over a capture.

    The mic's frequency-response calibration file is *not* applied to the level by
    default (same as REW's SPL meter: the curve is a transfer-function
    correction).  Set ``apply_mic_calibration=True`` to include it - it changes the
    reading by a fraction of a dB for an UMIK, but it does make the weighting
    networks act on a flat response.
    """

    def __init__(
        self,
        calibration: SPLCalibration,
        *,
        weighting: str = "c",
        time_weight: str = "slow",
        apply_mic_calibration: bool = False,
    ) -> None:
        self.calibration = calibration
        self.weighting = str(weighting).lower()
        self.time_weight = str(time_weight).lower()
        self.apply_mic_calibration = bool(apply_mic_calibration)

    def measure(
        self, x: np.ndarray, samplerate: int, *, start: int = 0, stop: int | None = None
    ) -> SPLReading:
        arr = np.asarray(x, dtype=float).reshape(-1)
        if arr.size == 0:
            raise MinirewError("cannot measure an empty capture")
        arr = arr[int(start) : int(stop if stop is not None else arr.size)]
        if arr.size < 32:
            raise MinirewError("capture too short to measure")
        weighted = apply_weighting(arr, samplerate, self.weighting)
        if self.apply_mic_calibration and self.calibration.mic is not None:
            weighted = _apply_mic_curve(weighted, samplerate, self.calibration.mic)
        leq_fs = float(rms(weighted))
        return SPLReading(
            spl_db=float(self.calibration.spl_from_rms_fs(leq_fs)),
            leq_dbfs=float(lin_to_db(max(leq_fs, 1e-15))),
            peak_dbfs=float(lin_to_db(max(float(np.max(np.abs(weighted))), 1e-15))),
            weighting=self.weighting,
            time_weight=self.time_weight,
            samples=int(arr.size),
        )

    def trace(self, x: np.ndarray, samplerate: int) -> np.ndarray:
        """Running SPL (dB SPL) with the configured frequency + time weighting."""
        arr = np.asarray(x, dtype=float).reshape(-1)
        weighted = apply_weighting(arr, samplerate, self.weighting)
        trace_fs = exponential_average_db(weighted, samplerate, time_weight=self.time_weight)
        return np.asarray(self.calibration.spl_from_rms_fs(db_to_lin(trace_fs)), dtype=float)


def noise_floor_dbfs(
    x: np.ndarray, samplerate: int, *, weighting: str = "z", block_ms: float = 10.0
) -> float:
    """Noise floor of a quiet window in dBFS, measured through a weighting network.

    Comparisons have to be like for like: a C-weighted reading of a 10-150 Hz sub sweep
    sits ~30 dB below its unweighted level, so checking it against an unweighted floor
    would claim a perfectly good sub measurement is at the noise.  The quietest
    ``block_ms`` block is used so crossover pre-ring in front of the sweep is not
    counted as noise.
    """
    arr = np.asarray(x, dtype=float).reshape(-1)
    if arr.size < 32:
        return float(lin_to_db(max(float(rms(arr)), 1e-15)))
    weighted = apply_weighting(arr, samplerate, weighting)
    block = max(int(round(block_ms * samplerate / 1000.0)), 64)
    if weighted.size < block:
        return float(lin_to_db(max(float(rms(weighted)), 1e-15)))
    blocks = weighted[: (weighted.size // block) * block].reshape(-1, block)
    floor = float(np.min(np.sqrt(np.mean(np.square(blocks), axis=1))))
    return float(lin_to_db(max(floor, 1e-15)))


def measure_spl(
    x: np.ndarray,
    samplerate: int,
    calibration: SPLCalibration,
    *,
    weighting: str = "c",
    time_weight: str = "slow",
    noise_floor_dbfs: float | None = None,
    channel: str | None = None,
    position: str | None = None,
    play_level_dbfs: float | None = None,
    target_db: float | None = None,
) -> SPLReading:
    """One-shot SPL measurement (see :class:`SPLMeter`)."""
    reading = SPLMeter(calibration, weighting=weighting, time_weight=time_weight).measure(
        x, samplerate
    )
    return SPLReading(
        spl_db=reading.spl_db,
        leq_dbfs=reading.leq_dbfs,
        peak_dbfs=reading.peak_dbfs,
        weighting=reading.weighting,
        time_weight=reading.time_weight,
        samples=reading.samples,
        noise_floor_dbfs=noise_floor_dbfs,
        channel=channel,
        position=position,
        play_level_dbfs=play_level_dbfs,
        target_db=target_db,
    )


def average_spl_readings(readings: Iterable[SPLReading], *, method: str = "energy") -> SPLReading:
    """Combine the same channel measured at several mic positions."""
    items = [r for r in readings if r is not None]
    if not items:
        raise MinirewError("average_spl_readings() needs at least one reading")
    values = [r.spl_db for r in items]
    if method == "energy":
        spl = energy_mean_db(values)
    elif method == "median":
        spl = float(np.median(values))
    elif method == "max":
        spl = float(np.max(values))
    else:
        raise ValueError(f"unknown averaging {method!r}")
    first = items[0]
    floors = [r.noise_floor_dbfs for r in items if r.noise_floor_dbfs is not None]
    return SPLReading(
        spl_db=float(spl),
        leq_dbfs=energy_mean_db([r.leq_dbfs for r in items]),
        peak_dbfs=float(np.max([r.peak_dbfs for r in items])),
        weighting=first.weighting,
        time_weight=first.time_weight,
        samples=int(sum(r.samples for r in items)),
        noise_floor_dbfs=None if not floors else energy_mean_db(floors),
        channel=first.channel,
        position=f"merged:{len(items)}",
        target_db=first.target_db,
    )


def _apply_mic_curve(x: np.ndarray, samplerate: int, mic) -> np.ndarray:
    """Subtract the mic correction curve from a waveform (FFT domain)."""
    from scipy.fft import irfft, rfft

    n = int(rfft(np.asarray(x, dtype=float)).size)
    freqs = np.linspace(0.0, samplerate / 2.0, n)
    curve_db = mic.interpolate(freqs)
    gain = np.asarray(db_to_lin(np.asarray(curve_db) * -1.0), dtype=float)
    return np.asarray(
        irfft(rfft(np.asarray(x, dtype=float)) * gain, 2 * (n - 1))[: x.size], dtype=float
    )


# ---------------------------------------------------------------------------------
# Gain-trim solving
# ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class TrimLimits:
    """What the device can actually do to a channel's gain.

    The miniDSP Flex HT applies output level trims in 0.5 dB steps over a wide
    range; the numbers are kept in one place so a plan can be re-solved if a future
    device has a narrower range (the Flex HT's headroom is handled by the
    optimizer's headroom budget, not here).
    """

    min_db: float = -40.0
    max_db: float = 15.0
    step_db: float = 0.5

    def quantize(self, db: float) -> float:
        if self.step_db <= 0:
            return float(db)
        return float(round(float(db) / self.step_db) * self.step_db)

    def clamp(self, db: float) -> tuple[float, bool]:
        quantized = self.quantize(db)
        clamped = float(min(max(quantized, self.min_db), self.max_db))
        return clamped, clamped != quantized or (quantized > self.max_db or quantized < self.min_db)

    def to_json_dict(self) -> dict[str, Any]:
        return {"min_db": self.min_db, "max_db": self.max_db, "step_db": self.step_db}


@dataclass
class ChannelTarget:
    """Desired in-room SPL for a channel (or a whole group of channels)."""

    channel: str
    target_spl_db: float
    group: str = "default"
    play_level_dbfs: float | None = None

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "channel": self.channel,
            "target_spl_db": self.target_spl_db,
            "group": self.group,
            "play_level_dbfs": self.play_level_dbfs,
        }


@dataclass
class ChannelTrim:
    """Result for one output."""

    channel: str
    measured_spl_db: float
    target_spl_db: float
    trim_db: float
    requested_db: float
    clipped: bool = False
    detail: str = ""

    @property
    def residual_db(self) -> float:
        """What is left to fix after the trim (positive = still too quiet)."""
        return self.target_spl_db - self.measured_spl_db - self.trim_db

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "channel": self.channel,
            "measured_spl_db": round(self.measured_spl_db, 2),
            "target_spl_db": round(self.target_spl_db, 2),
            "trim_db": round(self.trim_db, 3),
            "requested_db": round(self.requested_db, 3),
            "clipped": self.clipped,
            "residual_db": round(self.residual_db, 3),
            "detail": self.detail or None,
        }


@dataclass
class GainTrimPlan:
    """A complete, device-ready set of output level trims."""

    trims: list[ChannelTrim]
    limits: TrimLimits = field(default_factory=TrimLimits)
    global_offset_db: float = 0.0
    reference_spl_db: float | None = None
    warnings: list[str] = field(default_factory=list)

    def by_channel(self) -> dict[str, ChannelTrim]:
        return {t.channel: t for t in self.trims}

    @property
    def max_residual_db(self) -> float:
        return float(max((abs(t.residual_db) for t in self.trims), default=0.0))

    @property
    def spread_db(self) -> float:
        if not self.trims:
            return 0.0
        residuals = [t.measured_spl_db - t.target_spl_db for t in self.trims]
        return float(np.ptp(residuals))

    @property
    def feasible(self) -> bool:
        return not any(t.clipped for t in self.trims)

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "limits": self.limits.to_json_dict(),
            "global_offset_db": round(self.global_offset_db, 3),
            "reference_spl_db": self.reference_spl_db,
            "feasible": self.feasible,
            "spread_db": round(self.spread_db, 3),
            "warnings": self.warnings,
            "trims": [t.to_json_dict() for t in self.trims],
        }

    def table(self) -> str:
        rows = [
            [
                t.channel,
                f"{t.measured_spl_db:.1f}",
                f"{t.target_spl_db:.1f}",
                f"{t.requested_db:+.1f}",
                f"{t.trim_db:+.1f}",
                "yes" if t.clipped else "",
                f"{t.residual_db:+.2f}",
                t.detail,
            ]
            for t in self.trims
        ]
        return format_table(
            ["channel", "meas", "target", "want", "trim", "clipped", "resid", "note"],
            rows,
            align="<<><<<>><",
        )

    def summary(self) -> str:
        return (
            f"{len(self.trims)} channel trims, spread {self.spread_db:.1f} dB, "
            f"{'all reachable' if self.feasible else 'some channels cannot reach target'}"
        )


def solve_gain_trims(
    readings: Sequence[SPLReading],
    targets: Sequence[ChannelTarget] | dict[str, float],
    *,
    limits: TrimLimits | None = None,
    center: bool = True,
    default_target_db: float | None = None,
    reference_drive_dbfs: float | None = None,
) -> GainTrimPlan:
    """Solve output trims from per-channel SPL readings.

    ``readings`` must carry ``channel`` names; a channel that appears more than once
    (several mic positions) is energy-averaged first.  ``targets`` is either
    ``{channel: dB}`` or :class:`ChannelTarget` objects; a channel with no entry uses
    ``default_target_db``.  Readings taken at different drive levels are normalised
    to ``reference_drive_dbfs`` (SPL scales 1:1 with drive level in dBFS).

    ``center`` shifts the whole solution so the required trims fit inside the
    device range when that is possible at all (equivalent to trimming the shared
    source gain first); channels that stay outside the range are flagged rather than
    silently clipped.
    """
    limits = limits or TrimLimits()
    if isinstance(targets, dict):
        target_list = [
            ChannelTarget(channel=name, target_spl_db=float(value))
            for name, value in targets.items()
        ]
    else:
        target_list = list(targets)
    by_name = {t.channel: t for t in target_list}

    # Merge repeated channels (multi-position measurements).
    merged: dict[str, SPLReading] = {}
    grouped: dict[str, list[SPLReading]] = {}
    for reading in readings:
        if reading.channel is None:
            raise MinirewError("every SPLReading needs a channel name to solve trims")
        grouped.setdefault(reading.channel, []).append(reading)
    for channel, items in grouped.items():
        merged[channel] = items[0] if len(items) == 1 else average_spl_readings(items)

    target_for: dict[str, float] = {}
    for channel in merged:
        target = by_name.get(channel)
        if target is not None:
            target_for[channel] = target.target_spl_db
        elif default_target_db is not None:
            target_for[channel] = float(default_target_db)
        else:
            raise MinirewError(
                f"no SPL target for channel {channel!r} (name it in targets or set default_target_db)"
            )

    warnings: list[str] = []
    raw: dict[str, float] = {}
    for channel, reading in merged.items():
        measured = reading.spl_db
        if reading.play_level_dbfs is not None and reference_drive_dbfs is not None:
            # Channels measured at different drive levels are compared as if they
            # had all been driven at reference_drive_dbfs.
            measured = measured + (reference_drive_dbfs - reading.play_level_dbfs)
        raw[channel] = target_for[channel] - measured
        if not reading.reliable:
            warnings.append(
                f"{channel}: only {reading.snr_db:.1f} dB above the noise floor, trim may be optimistic"
                if reading.snr_db is not None
                else f"{channel}: reading too close to the noise floor"
            )

    # Optional global shift so the requested trims fit the device window.
    offset = 0.0
    if center and raw:
        wanted = np.array(list(raw.values()))
        shift_up = limits.max_db - float(np.max(wanted))
        shift_down = limits.min_db - float(np.min(wanted))
        if shift_up < 0:
            offset = shift_up
        elif shift_down > 0:
            offset = min(shift_down, max(shift_up, 0.0))
        if offset:
            warnings.append(
                f"shifted all trims by {offset:+.1f} dB to fit the device range "
                f"({limits.min_db:+.1f}..{limits.max_db:+.1f} dB); raise the shared source level "
                f"by {offset:+.1f} dB to keep the same acoustic level"
            )

    trims: list[ChannelTrim] = []
    for channel in sorted(raw):
        requested = raw[channel] + offset
        applied, clipped = limits.clamp(requested)
        detail = ""
        if clipped:
            detail = (
                f"needs {requested:+.1f} dB but device max is {limits.max_db:+.1f} dB"
                if requested > limits.max_db
                else f"needs {requested:+.1f} dB but device min is {limits.min_db:+.1f} dB"
            )
        trims.append(
            ChannelTrim(
                channel=channel,
                measured_spl_db=float(merged[channel].spl_db),
                target_spl_db=float(target_for[channel]),
                trim_db=applied,
                requested_db=float(requested),
                clipped=bool(clipped),
                detail=detail,
            )
        )
    for trim in trims:
        if trim.clipped:
            warnings.append(f"{trim.channel}: {trim.detail}")

    return GainTrimPlan(
        trims=trims,
        limits=limits,
        global_offset_db=float(offset),
        reference_spl_db=reference_drive_dbfs,
        warnings=warnings,
    )


def predicted_spl_from_response(
    magnitude_db: np.ndarray,
    freqs: np.ndarray,
    *,
    band_hz: tuple[float, float],
    play_level_dbfs: float,
    calibration: SPLCalibration,
    sensitivity_db: float = 0.0,
) -> float:
    """Predict in-band SPL at the mic from a transfer function and drive level.

    Used as a cross-check on the pink-noise reading, and to produce SPL numbers for
    measurements that were imported as impulse responses only.
    """
    freqs = np.asarray(freqs, dtype=float)
    magnitude_db = np.asarray(magnitude_db, dtype=float)
    mask = (freqs >= band_hz[0]) & (freqs <= band_hz[1])
    if not np.any(mask):
        raise MinirewError(f"no response points in {band_hz}")
    energy = float(np.mean(10.0 ** (magnitude_db[mask] / 10.0)))
    level_dbfs = float(play_level_dbfs) + 10.0 * math.log10(max(energy, 1e-30)) + sensitivity_db
    return float(calibration.spl_from_rms_fs(db_to_lin(level_dbfs)))


def spl_trace_csv(path, x: np.ndarray, samplerate: int, meter: SPLMeter):
    """Write ``time_s,spl_db`` for a plot of an SPL time trace."""
    from .util import atomic_write

    trace = meter.trace(x, samplerate)
    times = np.arange(trace.size) / float(samplerate)
    body = "\n".join(f"{t:.6f},{v:.3f}" for t, v in zip(times, trace, strict=True))
    return atomic_write(path, f"time_s,spl_db\n{body}\n".encode())


__all__ = [
    "ChannelTarget",
    "ChannelTrim",
    "GainTrimPlan",
    "SPLMeter",
    "SPLReading",
    "TrimLimits",
    "average_spl_readings",
    "measure_spl",
    "noise_floor_dbfs",
    "predicted_spl_from_response",
    "solve_gain_trims",
    "spl_trace_csv",
]
