"""Sweep capture, timing-reference alignment and deconvolution to an impulse response.

The pipeline in :func:`measure_impulse_response` is:

1. **clip check** the raw capture (:func:`check_clipping`) - a clipped sweep is
   unusable and the caller must play more quietly;
2. **find the sweep** in the capture by matched filtering (FFT cross-correlation
   against the exact sweep that was played), with sub-sample refinement from the
   peak's analytic envelope.  The start of the sweep can be estimated from the
   measurement channel itself (``alignment='self'``, which measures device
   latency + flight time), from a separate loopback channel
   (``alignment='reference'``, which measures flight time only) or not at all
   (``alignment='none'``);
3. **deconvolve**: ``H = X/C`` in the frequency domain with a Wiener-style
   regulariser and an explicit band mask, i.e. the Farina deconvolution a swept
   -sine measurement is built on.  The fractional part of the detected start is
   folded into ``H`` as a phase ramp, so no resampling of the capture is needed;
4. **post-process**: rotate so the direct arrival sits after a short pre-roll,
   crop to the analysis window, optionally REW-style window away reflections, and
   measure arrival time, peak, energy and SNR.

The result is an :class:`ImpulseResponse` that carries both the samples and the
provenance (lag, alignment mode, clip report, noise floor) the session needs to
decide whether a measurement is trustworthy.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

import numpy as np
from scipy.fft import irfft, rfft
from scipy.signal import hilbert

from .errors import CaptureError, ClippedCaptureError
from .signals import SweepSpec
from .util import (
    db_to_lin,
    fft_len,
    lin_to_db,
    parabolic_vertex,
    rms,
    samples_to_seconds,
    seconds_to_samples,
)

ALIGNMENT_MODES = ("self", "reference", "none")


# ---------------------------------------------------------------------------------
# Clipping
# ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class ClippingReport:
    """Did a capture hit the A/d ceiling, and how badly?"""

    peak: float
    clipped_samples: int = 0
    longest_run: int = 0
    first_index: int | None = None
    threshold: float = 0.999

    @property
    def clipped(self) -> bool:
        return self.clipped_samples > 0

    @property
    def peak_dbfs(self) -> float:
        return float(lin_to_db(max(self.peak, 1e-12)))

    def raise_if_clipped(self) -> None:
        if self.clipped:
            raise ClippedCaptureError(
                f"capture clipped: {self.clipped_samples} samples at or above {self.threshold:.3f} "
                f"(peak {self.peak_dbfs:+.2f} dBFS, first at sample {self.first_index})",
                peak=self.peak,
                clipped_samples=self.clipped_samples,
            )

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "clipped": self.clipped,
            "peak_dbfs": round(self.peak_dbfs, 3),
            "clipped_samples": self.clipped_samples,
            "longest_run": self.longest_run,
            "first_index": self.first_index,
            "threshold": self.threshold,
        }

    def __str__(self) -> str:
        if not self.clipped:
            return f"no clipping (peak {self.peak_dbfs:+.2f} dBFS)"
        return (
            f"CLIPPED: {self.clipped_samples} samples (longest run {self.longest_run}, "
            f"peak {self.peak_dbfs:+.2f} dBFS)"
        )


def check_clipping(x: np.ndarray, *, threshold: float = 0.999, min_run: int = 2) -> ClippingReport:
    """Count samples at/above ``threshold``; ``min_run`` ignores single-sample spikes.

    A single sample touching full scale is usually a deconvolution or aliasing
    artefact rather than real clipping, hence ``min_run=2`` by default.
    """
    arr = np.asarray(x, dtype=float)
    if arr.ndim > 1:
        arr = arr.reshape(-1)
    over = np.abs(arr) >= threshold
    peak = float(np.max(np.abs(arr))) if arr.size else 0.0
    idx = np.flatnonzero(over)
    if idx.size == 0:
        return ClippingReport(peak=peak, threshold=threshold)
    # runs of consecutive samples
    breaks = np.flatnonzero(np.diff(idx) > 1)
    starts = np.concatenate((idx[:1], idx[breaks + 1]))
    ends = np.concatenate((idx[breaks], idx[-1:]))
    runs = ends - starts + 1
    keep = runs >= int(min_run)
    if not np.any(keep):
        return ClippingReport(peak=peak, threshold=threshold)
    return ClippingReport(
        peak=peak,
        clipped_samples=int(runs[keep].sum()),
        longest_run=int(runs[keep].max()),
        first_index=int(starts[keep][0]),
        threshold=threshold,
    )


# ---------------------------------------------------------------------------------
# Alignment
# ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class DelayEstimate:
    """Where the sweep starts inside a capture."""

    lag_samples: float
    peak_correlation: float
    noise_correlation: float
    mode: str = "self"

    @property
    def integer_lag(self) -> int:
        return int(math.floor(self.lag_samples))

    @property
    def fractional_lag(self) -> float:
        return self.lag_samples - self.integer_lag

    @property
    def correlation_snr_db(self) -> float:
        ratio = self.peak_correlation / max(self.noise_correlation, 1e-30)
        return float(20.0 * math.log10(max(ratio, 1e-15)))

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "lag_samples": round(self.lag_samples, 4),
            "mode": self.mode,
            "correlation_snr_db": round(self.correlation_snr_db, 2),
        }


def matched_filter(
    capture: np.ndarray, template: np.ndarray, *, n_fft: int | None = None
) -> np.ndarray:
    """Linear cross-correlation of ``capture`` with ``template``.

    Output index ``k`` is the correlation when the template starts ``k`` samples
    into the capture, so the argmax is the sweep start.
    """
    cap = np.asarray(capture, dtype=float).reshape(-1)
    tmpl = np.asarray(template, dtype=float).reshape(-1)
    n = int(n_fft or fft_len(cap.size + tmpl.size))
    corr = irfft(rfft(cap, n) * np.conj(rfft(tmpl, n)), n)
    return corr[: n - tmpl.size + 1] if n > tmpl.size else corr


def estimate_delay(
    capture: np.ndarray,
    template: np.ndarray,
    *,
    max_lag: int | None = None,
    min_lag: int = 0,
    mode: str = "self",
) -> DelayEstimate:
    """Locate ``template`` inside ``capture`` to sub-sample accuracy."""
    cap = np.asarray(capture, dtype=float).reshape(-1)
    tmpl = np.asarray(template, dtype=float).reshape(-1)
    if cap.size < tmpl.size:
        raise CaptureError(f"capture ({cap.size}) shorter than sweep ({tmpl.size}); cannot align")
    corr = matched_filter(cap, tmpl)
    hi = corr.size if max_lag is None else min(corr.size, int(max_lag))
    lo = int(min_lag)
    if hi - lo < 3:
        raise CaptureError("search window too small to find the sweep")
    window = corr[lo:hi]
    peak = int(np.argmax(window)) + lo
    peak_val = float(abs(corr[peak]))
    # Sub-sample refinement on the envelope of the three samples around the peak.
    env = np.abs(corr)
    left = env[peak - 1] if peak > 0 else 0.0
    right = env[peak + 1] if peak + 1 < env.size else 0.0
    lag = peak + parabolic_vertex(left, env[peak], right)
    noise = float(np.median(env))
    return DelayEstimate(
        lag_samples=float(lag),
        peak_correlation=peak_val,
        noise_correlation=noise,
        mode=mode,
    )


# ---------------------------------------------------------------------------------
# Impulse response
# ---------------------------------------------------------------------------------


@dataclass
class ImpulseResponse:
    """A deconvolved impulse response plus the metadata a session reports on."""

    h: np.ndarray
    samplerate: int
    arrival_sample: float = 0.0
    onset_sample: float = 0.0
    peak_sample: int = 0
    lag_samples: float = 0.0
    #: Time from the alignment anchor (nominal sweep onset, or the loopback spike for
    #: ``alignment='reference'``) to the detected arrival, in samples.  This is the
    #: physically meaningful, comparable per-channel arrival time.
    flight_samples: float | None = None
    alignment: str = "self"
    clip: ClippingReport | None = None
    noise_floor_dbfs: float | None = None
    snr_db: float | None = None
    window: dict[str, Any] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)

    # -- derived numbers ----------------------------------------------------

    @property
    def peak(self) -> float:
        return float(np.max(np.abs(self.h))) if self.h.size else 0.0

    @property
    def peak_dbfs(self) -> float:
        return float(lin_to_db(max(self.peak, 1e-12)))

    @property
    def energy(self) -> float:
        return float(np.sum(np.square(self.h)))

    @property
    def length_s(self) -> float:
        return samples_to_seconds(self.h.size, self.samplerate)

    @property
    def arrival_time_s(self) -> float:
        """Time of the first arrival, relative to the start of the stored window."""
        return samples_to_seconds(self.arrival_sample, self.samplerate)

    @property
    def arrival_ms(self) -> float:
        """Time of flight of the first arrival, in ms.

        Measured from the alignment anchor: the nominal sweep onset for
        ``alignment='self'`` (so it still contains the sound card's own latency, which
        ``input_latency_correction_s`` removes), or the electrical loopback spike for
        ``alignment='reference'`` (so it is the true acoustic flight time).  Because it
        is anchored the same way for every channel, it is the number to compare between
        channels and against the rig geometry.
        """
        if self.flight_samples is None:
            return 1000.0 * self.arrival_time_s
        return 1000.0 * float(self.flight_samples) / float(self.samplerate)

    @property
    def onset_time_s(self) -> float:
        return samples_to_seconds(self.onset_sample, self.samplerate)

    @property
    def arrival_uncertainty_ms(self) -> float | None:
        """Reported uncertainty of :attr:`arrival_ms`, in ms (None if unknown).

        An estimate from the swept bandwidth and the measurement SNR - see
        :func:`arrival_uncertainty_ms`.  A delay difference much smaller than this is
        not evidence of anything.
        """
        value = self.meta.get("arrival_uncertainty_ms")
        return None if value is None else float(value)

    def delayed(self, samples: float) -> ImpulseResponse:
        """Return a copy shifted by ``samples`` (fractional, FFT phase ramp)."""
        h = fractional_shift(self.h, samples)
        flight = None if self.flight_samples is None else self.flight_samples + samples
        return replace_self(
            self, h=h, arrival_sample=self.arrival_sample + samples, flight_samples=flight
        )

    def windowed(
        self,
        *,
        flat_s: float,
        taper_s: float,
        taper: str = "raised_cosine",
        symmetric: bool = False,
    ) -> ImpulseResponse:
        h = window_ir(
            self.h,
            self.samplerate,
            flat_s=flat_s,
            taper_s=taper_s,
            start_index=int(round(self.arrival_sample)),
            taper=taper,
            symmetric=symmetric,
        )
        return replace_self(
            self, h=h, window={"flat_s": flat_s, "taper_s": taper_s, "taper": taper}
        )

    def cropped(self, start: int, stop: int) -> ImpulseResponse:
        h = self.h[int(start) : int(stop)]
        return replace_self(
            self,
            h=h,
            arrival_sample=self.arrival_sample - start,
            onset_sample=max(0.0, self.onset_sample - start),
        )

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "samplerate": self.samplerate,
            "samples": int(self.h.size),
            "length_ms": round(1000.0 * self.length_s, 3),
            "arrival_ms": round(self.arrival_ms, 4),
            "onset_ms": round(1000.0 * self.onset_time_s, 4),
            "peak_sample": self.peak_sample,
            "peak_dbfs": round(self.peak_dbfs, 3),
            "lag_samples": round(self.lag_samples, 3),
            "flight_samples": None
            if self.flight_samples is None
            else round(self.flight_samples, 3),
            "alignment": self.alignment,
            "noise_floor_dbfs": None
            if self.noise_floor_dbfs is None
            else round(self.noise_floor_dbfs, 2),
            "snr_db": None if self.snr_db is None else round(self.snr_db, 2),
            "clip": None if self.clip is None else self.clip.to_json_dict(),
            "window": self.window or None,
            "meta": self.meta or None,
        }

    def summary(self) -> str:
        snr = "n/a" if self.snr_db is None else f"{self.snr_db:.1f} dB"
        return (
            f"IR {self.length_s * 1000:.0f} ms, arrival {self.arrival_ms:+.3f} ms, "
            f"peak {self.peak_dbfs:.1f} dBFS, SNR {snr}"
        )


def replace_self(ir: ImpulseResponse, **kw: Any) -> ImpulseResponse:
    """``dataclasses.replace`` that deep-copies the ``meta``/``window`` dicts."""
    from dataclasses import replace

    kw.setdefault("meta", dict(ir.meta))
    kw.setdefault("window", dict(ir.window))
    return replace(ir, **kw)


def fractional_shift(h: np.ndarray, samples: float) -> np.ndarray:
    """Shift a signal by a fractional number of samples (FFT phase ramp)."""
    arr = np.asarray(h, dtype=float)
    if abs(samples) < 1e-12:
        return arr.copy()
    n = fft_len(arr.size)
    spec = rfft(arr, n)
    freqs = np.arange(spec.size, dtype=float) / n
    return irfft(spec * np.exp(-2j * np.pi * freqs * samples), n)[: arr.size]


#: Below this swept bandwidth the "first arrival" of a deconvolved sweep is not
#: identifiable (the wavelet front is smeared over ~1/B seconds), so the peak is used
#: instead of the threshold crossing.  500 Hz puts sub sweeps (10-150 Hz, 20-200 Hz)
#: in the peak camp and satellites (80-20 kHz) in the onset camp.
ONSET_MIN_BANDWIDTH_HZ = 500.0


def _bandwidth_hz(band_hz: tuple[float, float] | None, samplerate: int) -> float | None:
    """Swept bandwidth in Hz, or None when the deconvolution was left unband-limited."""
    if band_hz is None:
        return None
    low, high = float(min(band_hz)), float(max(band_hz))
    high = min(high, 0.499 * samplerate)
    return float(max(high - max(low, 0.0), 1.0))


def arrival_uncertainty_ms(bandwidth_hz: float | None, snr_linear: float = 1.0) -> float | None:
    """First-order uncertainty of a first-arrival time, in ms.

    Two terms, both real: the deconvolved wavelet is about ``1/B`` wide, so the
    threshold crossing cannot be located better than a fraction of that; and noise
    jitters the crossing, in proportion to ``1/sqrt(SNR)``.  It is an estimate meant
    for reporting ("this delay is only good to ~X ms"), not an error bar to calibrate
    a delay against.
    """
    if not bandwidth_hz:
        return None
    lobe_ms = 1000.0 / float(bandwidth_hz)
    return float(lobe_ms / (2.0 * math.sqrt(max(float(snr_linear), 1.0))))


def quietest_floor_dbfs(x: np.ndarray, *, samplerate: int, block_ms: float = 10.0) -> float:
    """Noise floor of a quiet window, in dBFS: the *quietest* whole block of ``x``.

    The digital lead-in before a sweep is not always quiet all the way through: a
    linear-phase crossover (or the fake room's band limiting) pre-rings backwards into
    it, which would inflate a plain average of the whole lead-in.  Taking the quietest
    short block measures the floor and ignores the pre-ring.
    """
    arr = np.asarray(x, dtype=float).reshape(-1)
    block = max(int(seconds_to_samples(block_ms / 1000.0, samplerate)), 64)
    if arr.size < block:
        return float(lin_to_db(max(float(rms(arr)), 1e-15)))
    blocks = arr[: (arr.size // block) * block].reshape(-1, block)
    return float(lin_to_db(max(float(np.min(np.sqrt(np.mean(np.square(blocks), axis=1)))), 1e-15)))


def deconvolve_full(
    capture: np.ndarray,
    sweep: np.ndarray,
    samplerate: int,
    *,
    start: float = 0.0,
    band_hz: tuple[float, float] | None = None,
    regularization: float = 1e-6,
) -> np.ndarray:
    """Full-length circular deconvolution of a capture against its sweep.

    The result is indexed by delay *after* ``start``: a direct arrival ``d`` samples
    after ``start`` appears at index ``d`` (an arrival *before* ``start`` wraps to the
    end of the array, which :func:`unwrap_peak` folds back into a negative delay).
    Keeping the whole array is what makes an honest arrival time possible: the peak
    position *is* the time of flight.
    """
    cap = np.asarray(capture, dtype=float).reshape(-1)
    tmpl = np.asarray(sweep, dtype=float).reshape(-1)
    if cap.size < tmpl.size:
        raise CaptureError("capture is shorter than the sweep")
    n = fft_len(cap.size + tmpl.size)
    cap_start = int(math.floor(start))
    frac = float(start) - cap_start
    if cap_start >= cap.size:
        raise CaptureError("sweep start is past the end of the capture")
    body = cap[cap_start:]
    c = rfft(tmpl, n)
    x = rfft(body, n)
    power = float(np.max(np.abs(c)) ** 2) if np.any(c) else 1.0
    floor = max(regularization * power, 1e-30)
    denom = np.abs(c) ** 2
    h_spec = x * np.conj(c) / np.maximum(denom, floor)
    if band_hz is not None:
        low, high = float(min(band_hz)), float(max(band_hz))
        freqs = np.linspace(0.0, samplerate / 2.0, h_spec.size)
        edge = 0.02  # 2 % cosine edges avoid brick-wall ringing
        mask = np.ones_like(freqs)
        mask[freqs < low] = 0.0
        ramp = (freqs >= low * (1 - edge)) & (freqs < low)
        mask[ramp] = 0.5 * (1 + np.cos(np.pi * (low - freqs[ramp]) / (low * edge)))
        mask[freqs > high] = 0.0
        ramp = (freqs > high) & (freqs <= high * (1 + edge))
        mask[ramp] = 0.5 * (1 + np.cos(np.pi * (freqs[ramp] - high) / (high * edge)))
        h_spec = h_spec * mask
    if frac:
        # Advance by the fractional part of the detected start.
        k = np.arange(h_spec.size, dtype=float) / n
        h_spec = h_spec * np.exp(2j * np.pi * k * frac)
    return np.asarray(irfft(h_spec, n), dtype=float)


def unwrap_peak(h: np.ndarray) -> float:
    """Index of :func:`deconvolve_full`'s main peak as a signed delay in samples."""
    if h.size == 0:
        raise CaptureError("deconvolution produced no samples")
    peak = int(np.argmax(np.abs(h)))
    return float(peak - h.size if peak > h.size // 2 else peak)


def cut_window(
    h: np.ndarray,
    centre: float,
    *,
    pre_roll_samples: int,
    ir_length_s: float,
    samplerate: int,
) -> np.ndarray:
    """Cut ``ir_length_s`` of ``h`` starting ``pre_roll_samples`` before ``centre``."""
    keep = max(seconds_to_samples(ir_length_s, samplerate), 16)
    shifted = np.roll(h, int(pre_roll_samples) - int(round(centre)))
    return np.asarray(shifted[: min(keep, shifted.size)], dtype=float)


def deconvolve(
    capture: np.ndarray,
    sweep: np.ndarray,
    samplerate: int,
    *,
    start: float = 0.0,
    ir_length_s: float = 0.4,
    pre_roll_s: float = 0.002,
    band_hz: tuple[float, float] | None = None,
    regularization: float = 1e-6,
) -> np.ndarray:
    """Divide the capture's spectrum by the sweep's spectrum and cut a window.

    ``start`` is the (possibly fractional) sample offset of the sweep inside
    ``capture``; it is removed as a phase ramp on ``H`` instead of resampling the
    capture, which keeps the deconvolution exact.  ``regularization`` is relative
    to ``max|C|^2`` and controls how out-of-band noise bins are suppressed.
    """
    full = deconvolve_full(
        capture, sweep, samplerate, start=start, band_hz=band_hz, regularization=regularization
    )
    return cut_window(
        full,
        unwrap_peak(full),
        pre_roll_samples=seconds_to_samples(pre_roll_s, samplerate),
        ir_length_s=ir_length_s,
        samplerate=samplerate,
    )


def envelope(x: np.ndarray) -> np.ndarray:
    """Analytic-signal envelope (always float, never complex)."""
    return np.abs(hilbert(np.asarray(x, dtype=float)))


@dataclass(frozen=True)
class ArrivalEstimate:
    peak_sample: int
    arrival_sample: float
    onset_sample: float
    peak_envelope: float
    noise_envelope: float

    @property
    def snr_db(self) -> float:
        ratio = self.peak_envelope / max(self.noise_envelope, 1e-30)
        return float(20.0 * math.log10(max(ratio, 1e-15)))


def find_arrival(
    h: np.ndarray,
    *,
    threshold_db: float = 20.0,
    search_start: int = 0,
    pre_roll_samples: int = 0,
) -> ArrivalEstimate:
    """Locate the first arrival of an impulse response.

    The peak is found first, then the trace is walked backwards until the envelope
    falls below ``threshold_db`` under the peak - the "find IR start at peak minus
    N dB" rule REW uses - and the crossing is refined by interpolating the envelope.
    """
    env = envelope(h)
    if env.size == 0:
        raise CaptureError("empty impulse response")
    search = env[max(int(search_start), 0) :]
    peak = int(np.argmax(search)) + max(int(search_start), 0)
    peak_val = float(env[peak])
    noise = (
        float(np.median(env[: max(pre_roll_samples, 1)]))
        if pre_roll_samples
        else float(np.median(env))
    )
    floor = peak_val * db_to_lin(-abs(threshold_db))
    idx = peak
    while idx > 0 and env[idx - 1] > floor:
        idx -= 1
    onset = float(idx)
    if 0 < idx < env.size:
        left = env[idx - 1]
        center = env[idx]
        right = env[min(idx + 1, env.size - 1)]
        onset = idx + parabolic_vertex(left, center, right)
    # The arrival is taken at the interpolated onset, which is what a time
    # alignment must agree on; the peak is reported separately for diagnostics.
    return ArrivalEstimate(
        peak_sample=peak,
        arrival_sample=onset,
        onset_sample=onset,
        peak_envelope=peak_val,
        noise_envelope=noise,
    )


def window_ir(
    h: np.ndarray,
    samplerate: int,
    *,
    flat_s: float,
    taper_s: float,
    start_index: int = 0,
    taper: str = "raised_cosine",
    symmetric: bool = False,
) -> np.ndarray:
    """REW-style window: hold flat for ``flat_s`` then taper to zero.

    ``symmetric`` applies the same taper backwards from ``start_index``, which is
    what you want before a minimum-phase reconstruction so that pre-arrival
    reflections do not fold into the response.
    """
    out = np.asarray(h, dtype=float).copy()
    n = out.size
    start = int(np.clip(start_index, 0, n - 1))
    flat = seconds_to_samples(flat_s, samplerate)
    tap = seconds_to_samples(taper_s, samplerate)
    if tap <= 0:
        out[min(start + flat, n) :] = 0.0
        return out
    stop = min(start + flat + tap, n)
    tail = np.zeros(n)
    ramp_len = min(tap, max(stop - start - flat, 1))
    t = np.arange(ramp_len) / ramp_len
    if taper == "raised_cosine":
        shape = 0.5 * (1.0 + np.cos(np.pi * t))
    elif taper == "linear":
        shape = 1.0 - t
    elif taper == "hann":
        shape = np.hanning(2 * ramp_len)[ramp_len:]
    else:
        raise ValueError(f"unknown taper {taper!r}")
    tail[start : start + flat] = 1.0
    tail[start + flat : start + flat + ramp_len] = shape
    out = out * tail
    if symmetric and start > 0:
        lead = np.zeros(n)
        ramp = min(start, max(tap, 1))
        t = np.arange(ramp) / ramp
        lead[start - ramp : start] = 0.5 * (1.0 - np.cos(np.pi * t))
        lead[start:] = 1.0
        out = out * lead
    return out


# ---------------------------------------------------------------------------------
# Full pipeline
# ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class ImpulseOptions:
    """Knobs for one measurement; every field is covered by a test."""

    alignment: str = "self"
    ir_length_s: float = 0.4
    pre_roll_s: float = 0.002
    threshold_db: float = 20.0
    band_hz: tuple[float, float] | None = None
    regularization: float = 1e-6
    clip_threshold: float = 0.999
    clip_min_run: int = 2
    check_clip: bool = True
    # Optional REW-style windowing applied after deconvolution.
    window_flat_s: float | None = None
    window_taper_s: float = 0.05

    def __post_init__(self) -> None:
        if self.alignment not in ALIGNMENT_MODES:
            raise ValueError(f"alignment must be one of {ALIGNMENT_MODES}")
        if self.ir_length_s <= 0:
            raise ValueError("ir_length_s must be > 0")

    @property
    def windowing(self) -> bool:
        return self.window_flat_s is not None


def measure_impulse_response(
    capture: np.ndarray,
    sweep: np.ndarray,
    samplerate: int,
    *,
    reference: np.ndarray | None = None,
    options: ImpulseOptions | None = None,
    sweep_start: int = 0,
    anchored_start: float | None = None,
    noise_floor_samples: int = 0,
    meta: dict[str, Any] | None = None,
) -> ImpulseResponse:
    """Capture -> impulse response, with clipping check and timing alignment.

    Parameters
    ----------
    capture:
        Recorded samples for the microphone channel of interest.
    sweep:
        Exactly the samples that were played (lead-in silence included; pass
        ``sweep_start`` so the energy part can be located).
    reference:
        Optional loopback capture of the same sweep; required for
        ``alignment='reference'``.
    anchored_start:
        Where the sweep body actually starts *in the capture*, when something measured it:
        the chirp anchor of :func:`minirew.timing.detect_anchor`.  ``sweep_start`` alone
        assumes the capture began where the playback did, which is the assumption the chirp
        exists to replace; with an anchor the two are separated - ``sweep_start`` still
        says which part of the template is the body, ``anchored_start`` says where it
        landed.
    noise_floor_samples:
        Number of leading capture samples that contain only room/device noise.
    """
    opts = options or ImpulseOptions()
    cap = np.asarray(capture, dtype=float).reshape(-1)
    tmpl = np.asarray(sweep, dtype=float).reshape(-1)
    if cap.size == 0:
        raise CaptureError("empty capture")

    clip = check_clipping(cap, threshold=opts.clip_threshold, min_run=opts.clip_min_run)
    if opts.check_clip:
        clip.raise_if_clipped()

    lead = int(sweep_start)
    body = tmpl[lead:] if lead < tmpl.size else tmpl
    if body.size < 16:
        raise CaptureError("sweep body too short after removing the lead-in")

    delay: DelayEstimate
    if opts.alignment == "reference":
        if reference is None:
            raise CaptureError("alignment='reference' needs a loopback reference capture")
        max_lag = min(cap.size, body.size + seconds_to_samples(2.0, samplerate))
        delay = estimate_delay(
            np.asarray(reference, dtype=float).reshape(-1), body, max_lag=max_lag, mode="reference"
        )
        anchor = delay.lag_samples
    else:
        # 'self' anchors on the nominal sweep onset - or on a measured one when a caller
        # has one - and the deconvolution below then finds where the arrival actually is,
        # which is the honest time of flight.
        onset = float(lead) if anchored_start is None else float(anchored_start)
        delay = DelayEstimate(
            lag_samples=onset,
            peak_correlation=0.0,
            noise_correlation=0.0,
            mode=opts.alignment,
        )
        anchor = onset

    noise_samples = int(noise_floor_samples)
    noise_floor_dbfs = None
    if noise_samples > 16:
        noise_floor_dbfs = quietest_floor_dbfs(cap[:noise_samples], samplerate=samplerate)

    pre_roll = seconds_to_samples(opts.pre_roll_s, samplerate)
    # A deconvolved sweep is not a delta: its main lobe is about 1/B wide, where B is
    # the swept bandwidth.  Asking for 2 ms of pre-roll on a 10-150 Hz sub sweep would
    # cut the wavelet off before it starts, so the pre-roll is widened to at least one
    # lobe whenever the measurement band is known.
    bandwidth = _bandwidth_hz(opts.band_hz, samplerate)
    if bandwidth is not None:
        pre_roll = max(pre_roll, seconds_to_samples(1.0 / bandwidth, samplerate))
    full = deconvolve_full(
        cap,
        body,
        samplerate,
        start=anchor,
        band_hz=opts.band_hz,
        regularization=opts.regularization,
    )
    flight = unwrap_peak(full)
    h = cut_window(
        full, flight, pre_roll_samples=pre_roll, ir_length_s=opts.ir_length_s, samplerate=samplerate
    )
    arrival = find_arrival(h, threshold_db=opts.threshold_db, pre_roll_samples=pre_roll)
    # Two estimators, picked by how well the band resolves a wavelet front:
    #  * wide band (>= ONSET_MIN_BANDWIDTH_HZ): the envelope crosses the "peak minus N
    #    dB" floor sharply a couple of samples before the peak, which is REW's rule and
    #    is sub-sample accurate;
    #  * narrow band (a 10-150 Hz sub sweep): band limiting smears the front over
    #    ~1/B seconds, the walk-back lands in that pre-ring and is biased by many ms,
    #    so the (unbiased) peak is used and the uncertainty says how vague that is.
    onset_based = bandwidth is None or bandwidth >= ONSET_MIN_BANDWIDTH_HZ
    if onset_based and arrival.onset_sample > 0.5:
        flight += float(arrival.onset_sample) - pre_roll
    if opts.alignment != "reference":
        peak_level = float(arrival.peak_envelope)
        ring_level = float(np.median(np.abs(full))) or 1e-15
        delay = DelayEstimate(
            lag_samples=float(anchor) + flight,
            peak_correlation=peak_level,
            noise_correlation=ring_level,
            mode=opts.alignment,
        )

    # Two different quality numbers:
    #  * dynamic range of the impulse response itself (peak versus the level in the
    #    tail region a few ms after the arrival), and
    #  * capture SNR (sweep Leq above the room/device noise in the lead-in), which
    #    is what the quality gate uses because it means the same thing for a 10 Hz
    #    subsonic sweep and a 20 kHz one.
    env = envelope(h)
    tail_start = min(env.size - 1, int(arrival.onset_sample) + seconds_to_samples(0.01, samplerate))
    tail_noise = (
        float(np.median(env[tail_start:])) if tail_start < env.size else float(np.median(env))
    )
    dynamic_range_db = float(
        lin_to_db(max(float(arrival.peak_envelope), 1e-15)) - lin_to_db(max(tail_noise, 1e-15))
    )
    snr = dynamic_range_db
    if noise_floor_dbfs is not None and h.size > noise_samples:
        signal_dbfs = float(lin_to_db(max(float(rms(cap[max(noise_samples, 1) :])), 1e-12)))
        snr = signal_dbfs - noise_floor_dbfs
    uncertainty_ms = arrival_uncertainty_ms(bandwidth, snr_linear=db_to_lin(snr))
    if not onset_based and uncertainty_ms is not None:
        # Peak-based: the wavelet's own width dominates, SNR barely helps.
        uncertainty_ms = arrival_uncertainty_ms(bandwidth, snr_linear=1.0)

    if opts.windowing:
        assert opts.window_flat_s is not None
        h = window_ir(
            h,
            samplerate,
            flat_s=opts.window_flat_s,
            taper_s=opts.window_taper_s,
            start_index=int(round(arrival.onset_sample)),
        )

    ir = ImpulseResponse(
        h=h,
        samplerate=samplerate,
        arrival_sample=arrival.onset_sample,
        onset_sample=arrival.onset_sample,
        peak_sample=arrival.peak_sample,
        lag_samples=delay.lag_samples,
        flight_samples=flight,
        alignment=opts.alignment,
        clip=clip,
        noise_floor_dbfs=noise_floor_dbfs,
        snr_db=snr,
        meta=dict(meta or {}),
    )
    ir.meta.setdefault("alignment_detail", delay.to_json_dict())
    ir.meta.setdefault("threshold_db", opts.threshold_db)
    ir.meta["ir_dynamic_range_db"] = round(dynamic_range_db, 2)
    ir.meta["bandwidth_hz"] = None if bandwidth is None else round(bandwidth, 1)
    ir.meta["pre_roll_samples"] = int(pre_roll)
    ir.meta["arrival_ref"] = "onset" if onset_based else "peak"
    if uncertainty_ms is not None:
        ir.meta["arrival_uncertainty_ms"] = round(uncertainty_ms, 4)
    if opts.windowing:
        ir.window = {
            "flat_s": opts.window_flat_s,
            "taper_s": opts.window_taper_s,
            "taper": "raised_cosine",
        }
    if ir.peak <= 0:
        raise CaptureError("deconvolution produced a silent impulse response")
    return ir


def sweep_body(sweep: np.ndarray, spec: SweepSpec, samplerate: int) -> tuple[np.ndarray, int]:
    """Split a played buffer into ``(body, lead_samples)`` using ``spec``."""
    lead = spec.samples_at(samplerate)[0]
    return np.asarray(sweep, dtype=float).reshape(-1)[lead:], lead


def snr_db(signal_dbfs: float, noise_dbfs: float) -> float:
    """Plain level difference used in reports (deliberately simple)."""
    return float(signal_dbfs - noise_dbfs)


def impulse_quality_warnings(
    ir: ImpulseResponse, *, min_snr_db: float = 20.0, max_pre_arrival_ratio: float = 0.5
):
    """Human-readable problems with a measurement (returned, never raised)."""
    problems: list[str] = []
    if ir.clip is not None and ir.clip.clipped:
        problems.append("capture clipped: lower the playback level and re-measure")
    if ir.snr_db is not None and ir.snr_db < min_snr_db:
        problems.append(f"arrival SNR {ir.snr_db:.1f} dB is below {min_snr_db:.0f} dB")
    if ir.h.size:
        pre = int(np.count_nonzero(np.abs(ir.h[: max(int(ir.onset_sample), 0)]) > 0.5 * ir.peak))
        if pre and pre / max(int(ir.onset_sample), 1) > max_pre_arrival_ratio:
            problems.append(
                "energy before the detected arrival: check polarity and arrival threshold"
            )
    return problems


__all__ = [
    "ALIGNMENT_MODES",
    "ArrivalEstimate",
    "ClippingReport",
    "DelayEstimate",
    "ImpulseOptions",
    "ImpulseResponse",
    "check_clipping",
    "deconvolve",
    "deconvolve_note",
    "envelope",
    "estimate_delay",
    "find_arrival",
    "fractional_shift",
    "impulse_quality_warnings",
    "matched_filter",
    "measure_impulse_response",
    "snr_db",
    "sweep_body",
    "window_ir",
]

deconvolve_note = "see deconvolve(); H = X/C with a Wiener regulariser and band mask"
