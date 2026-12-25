"""Multi-position measurement, merging and averaging.

A single microphone position is never the whole story: the seat-of-the-pants number
the optimizer should see is the *spatial average* of the response over the listening
area, which is why REW asks for several positions.  This module does that merging
and, importantly, says how trustworthy it is:

* :func:`align_for_merge` puts each position's response on a common delay reference
  (REW's "align to first arrival / to a fixed delay") - averaging raw phase across
  positions that sit at different distances from the speaker is meaningless.
* :func:`average_responses` offers the three averaging rules that matter:
  ``complex`` (linear field average - what REW's merge does), ``energy`` (average of
  squared magnitudes, phase-free) and ``median`` (robust to one bad position).
* :func:`coherence` computes the magnitude-squared coherence of the set against its
  own mean: near 1 the positions agree (a real room mode), near 0 the curve is
  position-specific interference and smoothing/averaging will hide it.
* :func:`average_spl` energy-averages the level readings to go with the merged curve.
"""

from __future__ import annotations

import math  # noqa: F401  (kept for readability of the formulas above)
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from .calibration import interpolate_log as _interp_log
from .errors import MinirewError
from .impulse import ImpulseResponse, fractional_shift
from .spl import SPLReading, average_spl_readings
from .transfer import TransferFunction, ir_to_transfer
from .util import format_table, lin_to_db, unique

MERGE_METHODS = ("complex", "energy", "median")
ALIGN_MODES = ("arrival", "none", "peak")


@dataclass
class MergedResponse:
    """Result of merging one channel measured at several positions."""

    channel: str
    transfer: TransferFunction
    positions: list[str]
    method: str = "complex"
    align: str = "arrival"
    coherence: np.ndarray | None = None
    spread_db: np.ndarray | None = None
    spl: SPLReading | None = None
    per_position: dict[str, TransferFunction] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    @property
    def mean_coherence(self) -> float | None:
        return None if self.coherence is None else float(np.mean(self.coherence))

    @property
    def mean_spread_db(self) -> float | None:
        return None if self.spread_db is None else float(np.mean(self.spread_db))

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "channel": self.channel,
            "positions": self.positions,
            "method": self.method,
            "align": self.align,
            "mean_coherence": None
            if self.mean_coherence is None
            else round(self.mean_coherence, 4),
            "mean_spread_db": None
            if self.mean_spread_db is None
            else round(self.mean_spread_db, 3),
            "transfer": self.transfer.summary(),
            "spl": None if self.spl is None else self.spl.to_json_dict(),
            "notes": self.notes,
        }

    def summary(self) -> str:
        coh = "n/a" if self.mean_coherence is None else f"{self.mean_coherence:.3f}"
        spread = "n/a" if self.mean_spread_db is None else f"{self.mean_spread_db:.1f} dB"
        return (
            f"{self.channel}: {len(self.positions)} positions merged {self.method}/{self.align} "
            f"(coherence {coh}, spread {spread})"
        )


def align_for_merge(
    responses: Sequence[TransferFunction],
    *,
    mode: str = "arrival",
    delays_s: Sequence[float] | None = None,
) -> list[TransferFunction]:
    """Put each response on a common time reference by removing a per-position delay.

    ``arrival`` uses the delays the caller measured (``delays_s``); ``peak`` is the
    same thing for callers that only kept the IR; ``none`` leaves the phase untouched
    (right when you *want* the position-dependent phase, e.g. for a subwoofer
    placement study).
    """
    mode = str(mode).lower()
    if mode == "none":
        return list(responses)
    if delays_s is None:
        raise MinirewError(f"align={mode!r} needs delays_s (one delay per response)")
    if len(delays_s) != len(responses):
        raise MinirewError("delays_s must have one entry per response")
    out: list[TransferFunction] = []
    for tf, delay in zip(responses, delays_s, strict=True):
        out.append(tf if abs(float(delay)) < 1e-12 else tf.shifted(float(delay)))
    return out


def _phase_on(tf: TransferFunction, grid: np.ndarray) -> np.ndarray:
    """Phase (degrees) of ``tf`` interpolated onto ``grid``, zero when unknown."""
    if tf.phase_deg is None:
        return np.zeros_like(grid)
    return _interp_log(grid, tf.freqs, tf.phase_deg)


def average_responses(
    responses: Sequence[TransferFunction],
    *,
    freqs: np.ndarray | None = None,
    method: str = "complex",
    weights: Sequence[float] | np.ndarray | None = None,
    meta: dict[str, Any] | None = None,
) -> TransferFunction:
    """Average transfer functions onto one frequency grid.

    ``complex`` averages the complex response (fields add, so cancellation between
    positions shows up as real dips).  ``energy`` averages magnitudes in power and
    drops the phase (REW's "arithmetic"/level-only merge).  ``median`` takes the
    per-bin median magnitude, which survives one outlier position.
    """
    if not responses:
        raise MinirewError("average_responses() needs at least one response")
    method = str(method).lower()
    if method not in MERGE_METHODS:
        raise ValueError(f"unknown merge method {method!r} (expected one of {MERGE_METHODS})")
    if freqs is None:
        low = max(float(np.max(tf.freqs[:1])) for tf in responses)
        high = min(float(np.min(tf.freqs[-1:])) for tf in responses)
        grid = np.geomspace(low, high, min(2048, min(len(tf) for tf in responses)))
    else:
        grid = np.asarray(freqs, dtype=float)
    weights = np.ones(len(responses)) if weights is None else np.asarray(weights, dtype=float)
    weights = weights / float(np.sum(weights))

    magnitudes = np.array([tf.magnitude_at(grid) for tf in responses])
    phases = np.array([_phase_on(tf, grid) for tf in responses])
    sample_rate = next((tf.samplerate for tf in responses if tf.samplerate), None)

    if method == "complex":
        linear = 10.0 ** (magnitudes / 20.0)
        phase_rad = np.deg2rad(phases)
        re = np.sum(weights[:, None] * linear * np.cos(phase_rad), axis=0)
        im = np.sum(weights[:, None] * linear * np.sin(phase_rad), axis=0)
        mag_db = lin_to_db(np.hypot(re, im))
        phase = np.rad2deg(np.arctan2(im, re))
    elif method == "energy":
        mag_db = 10.0 * np.log10(np.sum(weights[:, None] * 10.0 ** (magnitudes / 10.0), axis=0))
        phase = None
    else:
        mag_db = np.median(magnitudes, axis=0)
        phase = None
    return TransferFunction(
        freqs=grid,
        magnitude_db=mag_db,
        phase_deg=phase,
        samplerate=sample_rate,
        meta={**(meta or {}), "merged": len(responses), "method": method},
    )


def magnitude_spread_db(
    responses: Sequence[TransferFunction], freqs: np.ndarray | None = None
) -> np.ndarray:
    """Per-frequency dB spread (max - min) across the positions: "how position-specific is this dip"."""
    if len(responses) < 2:
        return np.zeros(0)
    if freqs is None:
        freqs = np.geomspace(
            max(tf.freqs[0] for tf in responses), min(tf.freqs[-1] for tf in responses), 1024
        )
    magnitudes = np.array([tf.magnitude_at(freqs) for tf in responses])
    return np.ptp(magnitudes, axis=0)


def coherence(responses: Sequence[TransferFunction], freqs: np.ndarray | None = None) -> np.ndarray:
    """Magnitude-squared coherence of the set against its own mean.

    ``|mean(H)|^2 / mean(|H|^2)``: 1.0 means every position saw the same wave, 0
    means the position-to-position variation cancels itself (a standing wave under
    the mic).  Low coherence in a band is the signal to widen the smoothing or move
    the mic, not to EQ the dip away.
    """
    if len(responses) < 2:
        return np.ones(0)
    if freqs is None:
        freqs = np.geomspace(
            max(tf.freqs[0] for tf in responses), min(tf.freqs[-1] for tf in responses), 1024
        )
    linear = 10.0 ** (np.array([tf.magnitude_at(freqs) for tf in responses]) / 20.0)
    phases = np.deg2rad(np.array([_phase_on(tf, freqs) for tf in responses]))
    complex_mean = np.mean(linear * np.exp(1j * phases), axis=0)
    mean_power = np.mean(linear**2, axis=0)
    return np.clip(np.square(np.abs(complex_mean)) / np.maximum(mean_power, 1e-30), 0.0, 1.0)


def merge_measurements(
    measurements: Sequence[Any],
    *,
    method: str = "complex",
    align: str = "arrival",
    smoothing: str | int | None = None,
    min_coherence: float = 0.3,
) -> MergedResponse:
    """Merge a channel's per-position measurements (``Measurement``-like objects).

    Each measurement needs ``channel``, ``position``, ``transfer`` (or a ``ir`` to
    derive it from) and optionally ``spl``; that matches both
    :class:`~minirew.session.Measurement` and the lighter objects used in tests.
    """
    items = list(measurements)
    if not items:
        raise MinirewError("merge_measurements() needs at least one measurement")
    channels = unique(str(m.channel) for m in items)
    if len(channels) > 1:
        raise MinirewError(f"merge_measurements() is per-channel, got {channels}")
    channel = channels[0]

    transfers: list[TransferFunction] = []
    for item in items:
        tf = getattr(item, "transfer", None)
        if tf is None:
            ir = getattr(item, "ir", None)
            if ir is None:
                raise MinirewError(
                    "measurement has neither a transfer function nor an impulse response"
                )
            tf = ir_to_transfer(ir.h, ir.samplerate)
        transfers.append(tf)

    delays = None
    if align != "none":
        key = "arrival_time_s" if align == "arrival" else "arrival_time_s"
        delays = [_arrival_of(item, key) for item in items]
    aligned = align_for_merge(transfers, mode=align, delays_s=delays)
    merged = average_responses(aligned, method=method, meta={"channel": channel})
    grid = merged.freqs
    notes: list[str] = []
    coh = coherence(aligned, grid) if len(aligned) > 1 else None
    spread = magnitude_spread_db(aligned, grid) if len(aligned) > 1 else None
    if coh is not None and len(coh) and float(np.mean(coh)) < min_coherence:
        notes.append(
            f"mean coherence {float(np.mean(coh)):.2f} below {min_coherence:.2f}: these positions disagree, "
            "average more positions or widen the smoothing before trusting the curve"
        )

    spl = None
    readings = [m.spl for m in items if getattr(m, "spl", None) is not None]
    if readings:
        spl = average_spl_readings(readings)

    per_position = {str(item.position): tf for item, tf in zip(items, aligned, strict=True)}
    if smoothing is not None:
        merged = merged.smoothed(smoothing)
    return MergedResponse(
        channel=channel,
        transfer=merged,
        positions=[str(item.position) for item in items],
        method=method,
        align=align,
        coherence=coh,
        spread_db=spread,
        spl=spl,
        per_position=per_position,
        notes=notes,
    )


def _arrival_of(measurement: Any, key: str = "arrival_time_s") -> float:
    ir = getattr(measurement, "ir", None)
    if ir is None:
        return 0.0
    return float(getattr(ir, key, 0.0))


def merge_runs(
    store, jobs: Sequence[Any], *, method: str = "complex", align: str = "arrival"
) -> list[MergedResponse]:
    """Load every stored job for a channel and merge across positions."""
    by_channel: dict[str, list[Any]] = {}
    for job in jobs:
        by_channel.setdefault(job.channel, []).append(store.load_measurement(job))
    return [merge_measurements(items, method=method, align=align) for items in by_channel.values()]


def average_spl(measurements: Sequence[Any], *, method: str = "energy") -> SPLReading:
    """Energy/median/max average of a set of SPL readings."""
    return average_spl_readings([m.spl for m in measurements], method=method)


def merge_report(merged: Sequence[MergedResponse]) -> str:
    """Human summary of a set of merges (one line each + coherence advice)."""
    rows = []
    for item in merged:
        rows.append(
            [
                item.channel,
                str(len(item.positions)),
                f"{item.mean_coherence:.3f}" if item.mean_coherence is not None else "-",
                f"{item.mean_spread_db:.1f}" if item.mean_spread_db is not None else "-",
                f"{item.spl.spl_db:.1f}" if item.spl is not None else "-",
                "; ".join(item.notes),
            ]
        )
    return format_table(
        ["channel", "positions", "coherence", "spread dB", "spl", "notes"], rows, align="<<>><<"
    )


def average_impulse_responses(
    responses: Sequence[ImpulseResponse], *, align: str = "arrival", samplerate: int | None = None
) -> ImpulseResponse:
    """Spatial average of several impulse responses (kept as an IR for the optimizer).

    Each IR is shifted so its arrival lands at the same sample, then averaged in the
    linear field domain.  The result's ``arrival_sample`` is that common arrival.
    """
    items = [r for r in responses if r is not None]
    if not items:
        raise MinirewError("average_impulse_responses() needs at least one impulse response")
    sr = int(samplerate or items[0].samplerate)
    if len(items) == 1:
        return items[0]
    length = max(int(r.h.size) for r in items)
    stacked = np.zeros((len(items), length))
    for index, ir in enumerate(items):
        h = ir.h
        shift = (
            0.0 if align == "none" else (float(ir.arrival_sample) - float(items[0].arrival_sample))
        )
        padded = np.zeros(length)
        padded[: h.size] = h
        stacked[index] = fractional_shift(padded, -shift)
    merged_h = np.mean(stacked, axis=0)
    base = items[0]
    from .impulse import replace_self

    return replace_self(
        base,
        h=merged_h,
        samplerate=sr,
        arrival_sample=float(base.arrival_sample),
        meta={**base.meta, "merged_positions": len(items)},
    )


__all__ = [
    "ALIGN_MODES",
    "MERGE_METHODS",
    "MergedResponse",
    "align_for_merge",
    "average_impulse_responses",
    "average_responses",
    "average_spl",
    "coherence",
    "magnitude_spread_db",
    "merge_measurements",
    "merge_report",
    "merge_runs",
]
