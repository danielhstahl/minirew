"""Test-signal generation: log sweeps, tones and noise with explicit level control.

The signal generator is the only place that decides *how loud* minirew plays, so
headroom management lives here:

* every generator takes a ``level_dbfs`` (peak, relative to digital full scale)
  and returns float64 samples in ``[-1, 1]``;
* :func:`level_report` measures what was actually generated (peak, RMS, crest
  factor and the resulting digital headroom) so a session can refuse or shrink a
  signal that would clip either the D/A or the A/d;
* :class:`SweepSpec` carries the sweep parameters used by a measurement channel,
  including the defaults taken from the reference workflow (see
  ``docs/quickstart.md``): ``-20 dBFS``, 100 Hz - 20 kHz for satellites and
  10 - 150 Hz for subwoofers.

Sweeps are exponential ("log") sine sweeps in the Farina sense; the *exact*
array returned here is the array that is played, and the same array is what
:mod:`minirew.impulse` divides by during deconvolution, so fades and DC handling
never introduce a mismatch.
"""

from __future__ import annotations

import math
from collections.abc import Sequence  # noqa: F401  (re-exported for typing convenience)
from dataclasses import dataclass, replace
from typing import Any

import numpy as np
from scipy import signal as sps

from .util import db_to_lin, fft_len, lin_to_db, rms, seconds_to_samples

#: Sweep defaults taken from the reference REW workflow (see docs/quickstart.md).
DEFAULT_SWEEPS: dict[str, SweepSpec] = {}


@dataclass(frozen=True)
class SweepSpec:
    """An exponential sine sweep.

    Parameters
    ----------
    fstart, fend:
        Sweep band in Hz.  ``fend < fstart`` (a downsweep, as REW uses by
        default) is supported and handled by working in log-frequency.
    duration_s:
        Sweep duration, excluding leading/trailing silence.
    level_dbfs:
        Target *peak* level in dBFS (0 = full scale).
    leading_silence_s, trailing_silence_s:
        Digital silence wrapped around the sweep.  The lead lets the DAC and the
        output device settle; the tail is what the impulse response rings out in,
        so it must be at least as long as the analysis window.
    fade_ms:
        Raised-cosine fade applied to the first/last ``fade_ms`` of the sweep
        itself to keep spectral splatter out of the deconvolution.
    oversample:
        Generate at ``oversample * samplerate`` and resample back.  Sub-sample
        accurate endpoints at the cost of a little CPU; ``1`` is exact enough for
        48 kHz measurements.
    """

    fstart: float = 100.0
    fend: float = 20_000.0
    duration_s: float = 6.0
    level_dbfs: float = -20.0
    leading_silence_s: float = 0.05
    trailing_silence_s: float = 0.30
    fade_ms: float = 5.0
    oversample: int = 1
    name: str = "log_sweep"

    def __post_init__(self) -> None:
        if self.fstart <= 0 or self.fend <= 0:
            raise ValueError("sweep band edges must be > 0 Hz")
        if math.isclose(self.fstart, self.fend):
            raise ValueError("sweep band edges must differ")
        if self.duration_s <= 0:
            raise ValueError("duration_s must be > 0")
        if self.level_dbfs > 0:
            raise ValueError(f"level_dbfs must be <= 0 dBFS, got {self.level_dbfs}")
        if self.oversample < 1 or int(self.oversample) != self.oversample:
            raise ValueError("oversample must be a positive integer")

    # -- constructors -------------------------------------------------------

    @classmethod
    def for_kind(cls, kind: str) -> SweepSpec:
        """Reference sweeps for a channel kind (``satellite``, ``sub``, ``full``)."""
        spec = {
            # REW workflow of record: -20 dBFS, 100 Hz-20 kHz mains, 10-150 Hz subs.
            "satellite": cls(fstart=100.0, fend=20_000.0, duration_s=6.0),
            "sub": cls(fstart=10.0, fend=150.0, duration_s=8.0, trailing_silence_s=0.5),
            "full": cls(fstart=20.0, fend=20_000.0, duration_s=8.0),
        }.get(str(kind).lower())
        if spec is None:
            raise ValueError(
                f"unknown channel kind {kind!r}; expected one of {sorted(DEFAULT_SWEEPS)}"
            )
        return spec

    @classmethod
    def from_mapping(cls, data: dict[str, Any], base: SweepSpec | None = None) -> SweepSpec:
        """Build from a rig-file mapping; unknown keys raise."""
        base = base or cls()
        allowed = set(cls.__dataclass_fields__)
        unknown = set(data) - allowed
        if unknown:
            raise ValueError(f"unknown sweep option(s): {sorted(unknown)}")
        return replace(base, **data)

    # -- helpers ------------------------------------------------------------

    @property
    def low_hz(self) -> float:
        return min(self.fstart, self.fend)

    @property
    def high_hz(self) -> float:
        return max(self.fstart, self.fend)

    def samples_at(self, samplerate: int) -> tuple[int, int, int]:
        """Return ``(lead, sweep, tail)`` sample counts at ``samplerate``."""
        return (
            seconds_to_samples(self.leading_silence_s, samplerate),
            seconds_to_samples(self.duration_s, samplerate),
            seconds_to_samples(self.trailing_silence_s, samplerate),
        )

    def with_level(self, level_dbfs: float) -> SweepSpec:
        """Copy at a different play level (used to back off after a clip)."""
        return replace(self, level_dbfs=level_dbfs)

    def lowered(self, db: float) -> SweepSpec:
        return self.with_level(self.level_dbfs - float(db))

    def to_json_dict(self) -> dict[str, Any]:
        from dataclasses import asdict

        return asdict(self)

    def total_seconds(self) -> float:
        return self.leading_silence_s + self.duration_s + self.trailing_silence_s


DEFAULT_SWEEPS = {k: SweepSpec.for_kind(k) for k in ("satellite", "sub", "full")}


def make_log_sweep(spec: SweepSpec, samplerate: int) -> np.ndarray:
    """Render ``spec`` into a float64 array at ``samplerate``.

    The sweep is generated in log-frequency (constant Q) form::

        phase(t) = 2*pi*f0 * L * (exp(t/L) - 1),   L = T / ln(f1/f0)

    which sweeps exponentially from ``f0`` to ``f1`` in ``T`` seconds.  Downward
    sweeps are produced by negating the log ratio, so both directions share the
    same code path.
    """
    sr = int(samplerate) * int(spec.oversample)
    lead = seconds_to_samples(spec.leading_silence_s, sr)
    n = seconds_to_samples(spec.duration_s, sr)
    tail = seconds_to_samples(spec.trailing_silence_s, sr)
    if n < 8:
        raise ValueError("sweep is too short to render")

    t = np.arange(n, dtype=float) / sr
    log_ratio = math.log(spec.fend / spec.fstart)
    k = log_ratio / spec.duration_s  # rad-less sweep rate, 1/s
    # Farina exponential sweep: dphase/dt = 2*pi*fstart*exp(k*t), so the
    # instantaneous frequency runs fstart -> fend in exactly duration_s.
    # For a downsweep k < 0 and the expression stays real and positive.
    phase = 2.0 * math.pi * spec.fstart * np.expm1(k * t) / k
    sweep = np.sin(phase)

    sweep = _dc_block(sweep)
    fade = seconds_to_samples(spec.fade_ms / 1000.0, sr)
    if fade > 1:
        ramp = 0.5 * (1.0 - np.cos(np.pi * np.arange(fade) / (fade - 1)))
        sweep[:fade] *= ramp
        sweep[-fade:] *= ramp[::-1]

    if spec.oversample > 1:
        sweep = _resample(sweep, sr, int(samplerate))
        lead = seconds_to_samples(spec.leading_silence_s, samplerate)
        tail = seconds_to_samples(spec.trailing_silence_s, samplerate)

    sweep = sweep / max(float(np.max(np.abs(sweep))), 1e-12)
    body = db_to_lin(spec.level_dbfs) * sweep
    out = np.zeros(lead + body.size + tail, dtype=float)
    out[lead : lead + body.size] = body
    return out


def sweep_length_samples(spec: SweepSpec, samplerate: int) -> int:
    """Total played length (lead + sweep + tail) in samples."""
    lead, n, tail = spec.samples_at(samplerate)
    return lead + n + tail


def sweep_start_index(spec: SweepSpec, samplerate: int) -> int:
    """Index inside the played buffer where the sweep energy actually starts."""
    return spec.samples_at(samplerate)[0]


def make_sine(
    freq_hz: float,
    duration_s: float,
    samplerate: int,
    *,
    level_dbfs: float = -20.0,
    phase_deg: float = 0.0,
    fade_ms: float = 5.0,
    offset_samples: int = 0,
) -> np.ndarray:
    """A single sine tone with a raised-cosine envelope (no clicks)."""
    if freq_hz <= 0 or freq_hz >= samplerate / 2:
        raise ValueError(f"freq_hz={freq_hz} is outside (0, nyquist) for sr={samplerate}")
    n = seconds_to_samples(duration_s, samplerate)
    t = np.arange(n, dtype=float) / samplerate
    x = np.sin(2.0 * np.pi * freq_hz * t + math.radians(phase_deg))
    fade = min(seconds_to_samples(fade_ms / 1000.0, samplerate), max(n // 2, 1))
    if fade > 1:
        ramp = 0.5 * (1.0 - np.cos(np.pi * np.arange(fade) / (fade - 1)))
        x[:fade] *= ramp
        x[-fade:] *= ramp[::-1]
    x = db_to_lin(level_dbfs) * x / max(float(np.max(np.abs(x))), 1e-12)
    if offset_samples:
        x = np.concatenate([np.zeros(int(offset_samples)), x])
    return x


def make_burst(
    freq_hz: float,
    cycles: int,
    samplerate: int,
    *,
    level_dbfs: float = -20.0,
    tone: str = "sine",
) -> np.ndarray:
    """An integer number of cycles of a tone (``sine`` or square-ish ``click``)."""
    n = int(cycles * samplerate / freq_hz)
    if n < 4:
        raise ValueError("burst too short")
    t = np.arange(n, dtype=float) / samplerate
    if tone == "sine":
        x = np.sin(2.0 * np.pi * freq_hz * t)
    elif tone == "pulse":
        x = np.where(np.arange(n) == 0, 1.0, 0.0)
    else:
        raise ValueError(f"unknown burst tone {tone!r}")
    return db_to_lin(level_dbfs) * x / max(float(np.max(np.abs(x))), 1e-12)


def make_noise(
    duration_s: float,
    samplerate: int,
    *,
    color: str = "pink",
    rms_level_dbfs: float = -30.0,
    seed: int = 0,
    band_hz: tuple[float, float] | None = None,
    fade_ms: float = 10.0,
) -> np.ndarray:
    """Deterministic noise generator.

    ``color`` is one of ``white``, ``pink`` (-3 dB/oct), ``brown`` (-6 dB/oct) or
    ``blue`` (+3 dB/oct).  ``band_hz`` applies a smooth brick-wall mask, which is
    what the channel-identification probes use.  Output RMS is exactly
    ``10**(rms_level_dbfs/20)`` whenever the colour/band leaves energy behind.
    """
    n = seconds_to_samples(duration_s, samplerate)
    if n < 16:
        raise ValueError("noise window too short")
    rng = np.random.default_rng(seed)
    n_fft = fft_len(n)
    white = rng.standard_normal(n_fft)
    freqs = np.fft.rfftfreq(n_fft, 1.0 / samplerate)
    color = color.lower()
    with np.errstate(divide="ignore"):
        if color == "white":
            shape = np.ones_like(freqs)
        elif color == "pink":
            shape = 1.0 / np.sqrt(np.maximum(freqs, 1.0))
        elif color == "brown":
            shape = 1.0 / np.maximum(freqs, 1.0)
        elif color == "blue":
            shape = np.sqrt(np.maximum(freqs, 1.0))
        else:
            raise ValueError(f"unknown noise colour {color!r}")
    shape[0] = 0.0
    spectrum = np.fft.rfft(white) * shape
    if band_hz is not None:
        low, high = float(min(band_hz)), float(max(band_hz))
        if not (0 < low < high <= samplerate / 2):
            raise ValueError(f"band {band_hz} invalid for sr={samplerate}")
        mask = np.zeros_like(freqs)
        edge = 0.1  # 10 % cosine taper keeps the mask from ringing
        in_band = (freqs >= low) & (freqs <= high)
        mask[in_band] = 1.0
        ramp_lo = (freqs >= low * (1 - edge)) & (freqs < low)
        mask[ramp_lo] = 0.5 * (1 - np.cos(np.pi * (freqs[ramp_lo] / low - (1 - edge)) / edge))
        ramp_hi = (freqs > high) & (freqs <= high * (1 + edge))
        mask[ramp_hi] = 0.5 * (1 + np.cos(np.pi * (freqs[ramp_hi] / high - 1.0) / edge))
        spectrum = spectrum * mask
    x = np.fft.irfft(spectrum, n=n_fft)[:n]
    x = x - float(np.mean(x))
    current = float(rms(x))
    if current <= 0:
        raise ValueError("noise generator produced silence (band too narrow?)")
    x = x * (db_to_lin(rms_level_dbfs) / current)
    fade = min(seconds_to_samples(fade_ms / 1000.0, samplerate), max(n // 4, 1))
    if fade > 1:
        ramp = 0.5 * (1.0 - np.cos(np.pi * np.arange(fade) / (fade - 1)))
        x[:fade] *= ramp
        x[-fade:] *= ramp[::-1]
    return x


def make_impulse(n: int, *, level_dbfs: float = 0.0, index: int = 0) -> np.ndarray:
    """Unit sample scaled to ``level_dbfs`` - useful for backend self-tests."""
    out = np.zeros(int(n))
    out[int(index)] = float(db_to_lin(level_dbfs))
    return out


def place_in_channels(
    signal: np.ndarray,
    channels: int,
    index: int,
    *,
    length: int | None = None,
    others: dict[int, np.ndarray] | None = None,
) -> np.ndarray:
    """Wrap ``signal`` into a ``(samples, channels)`` buffer with only ``index`` active.

    ``others`` lets a session put a copy of the sweep on a second output (the
    electrical timing reference) in the same buffer.
    """
    if not 0 <= index < channels:
        raise ValueError(f"channel index {index} out of range for {channels} channels")
    sig = np.asarray(signal, dtype=float).reshape(-1)
    n = int(length) if length is not None else sig.size
    out = np.zeros((n, int(channels)), dtype=float)
    if n < sig.size:
        raise ValueError(f"target length {n} shorter than signal {sig.size}")
    out[: sig.size, index] = sig
    for other_idx, other in (others or {}).items():
        other = np.asarray(other, dtype=float).reshape(-1)
        out[: other.size, int(other_idx)] = other[:n]
    return out


# ---------------------------------------------------------------------------------
# The timing chirp (ADR 0005 §2)
# ---------------------------------------------------------------------------------

#: The kinds of timing signal :class:`TimingChirp` can render.
TIMING_KINDS = ("chirp", "click")

#: Band of the timing chirp.  It is deliberately *not* the measurement band: the chirp's
#: job is to say *when*, so it wants as much bandwidth as possible (the matched-filter
#: main lobe is about ``1/bandwidth`` wide, so 400 Hz - 16 kHz is ~3 samples at 48 kHz),
#: and it wants to be far above the band a subwoofer can reproduce, because a timing
#: signal a sub cannot play is a timing signal that never arrives.
DEFAULT_TIMING_BAND_HZ: tuple[float, float] = (400.0, 16_000.0)

#: Chirp duration in ms.  Longer is louder without being sharper - the matched filter
#: narrows with *bandwidth*, not duration - so this is a signal-to-noise knob.
DEFAULT_TIMING_CHIRP_MS = 8.0

#: Peak level, dBFS.  A timing signal must not be the thing that clips the capture, and it
#: is detected by correlation rather than by level, so it can be quiet.
DEFAULT_TIMING_LEVEL_DBFS = -24.0


@dataclass(frozen=True)
class TimingChirp:
    """The short broadband burst that carries the timing, played out of the reference speaker.

    ``chirp`` is the default and it is a *short log sweep*: one template, so
    :func:`~minirew.impulse.matched_filter` detects it with no special handling, and its
    matched filter is its own ambiguity function - a narrow main lobe with ringing that
    falls off next to it rather than ghost peaks some milliseconds away.  (A Golay pair is
    the other usual answer and was rejected: its sidelobe cancellation is exact only for
    two separate transmissions; a single concatenated ``[A; B]`` transmission leaves
    cross-correlation ghosts about 18 dB down, which is worse than what this gives.)

    ``click`` is a one-cycle tone burst of the band centre - the minimal version, useful
    when something in the path cannot settle from a click but can follow 8 ms of chirp.
    """

    kind: str = "chirp"
    band_hz: tuple[float, float] = DEFAULT_TIMING_BAND_HZ
    duration_ms: float = DEFAULT_TIMING_CHIRP_MS
    level_dbfs: float = DEFAULT_TIMING_LEVEL_DBFS

    def __post_init__(self) -> None:
        if self.kind not in TIMING_KINDS:
            raise ValueError(f"timing kind must be one of {TIMING_KINDS}, got {self.kind!r}")
        band = tuple(float(value) for value in self.band_hz)
        if len(band) != 2:
            raise ValueError(f"band_hz must be a pair of Hz, got {self.band_hz}")
        low, high = min(band), max(band)
        # Order is not meaningful here (unlike a sweep, which can be a downsweep): a chirp
        # is characterised by the band it covers, so a descending pair is normalised.
        object.__setattr__(self, "band_hz", (low, high))
        if low <= 0 or high <= low:
            raise ValueError(f"timing band must span two distinct positive Hz, got {self.band_hz}")
        if self.duration_ms <= 0:
            raise ValueError("duration_ms must be > 0")
        if self.level_dbfs > 0:
            raise ValueError("level_dbfs must be <= 0 dBFS")

    @classmethod
    def from_mapping(cls, data: dict[str, Any]) -> TimingChirp:
        """Build from a config mapping (``[timing] chirp = {...}``); unknown keys raise."""
        allowed = set(cls.__dataclass_fields__)
        unknown = set(data) - allowed
        if unknown:
            raise ValueError(f"unknown timing-chirp option(s): {sorted(unknown)}")
        band = data.get("band_hz")
        if band is not None:
            data = {**data, "band_hz": (float(band[0]), float(band[1]))}
        return cls(**data)

    def render(self, samplerate: int) -> np.ndarray:
        """The exact samples that are played; the same array is the matched-filter template."""
        fs = int(samplerate)
        if fs <= 0:
            raise ValueError(f"samplerate must be positive, got {samplerate}")
        low, high = self.band_hz
        high = min(high, 0.49 * fs)
        if self.kind == "click":
            centre = math.sqrt(low * high)
            cycles = max(1, round(centre * self.duration_ms / 1000.0))
            return make_burst(centre, cycles, fs, level_dbfs=self.level_dbfs)
        fade = min(2.0, max(0.2, self.duration_ms / 4.0))
        spec = SweepSpec(
            fstart=low,
            fend=high,
            duration_s=self.duration_ms / 1000.0,
            level_dbfs=self.level_dbfs,
            leading_silence_s=0.0,
            trailing_silence_s=0.0,
            fade_ms=fade,
            oversample=2,
            name="timing_chirp",
        )
        return make_log_sweep(spec, fs)

    def lobe_ms(self, samplerate: int) -> float:
        """Width of the matched-filter main lobe, ms - the chirp's intrinsic timing blur."""
        fs = int(samplerate)
        low, high = self.band_hz
        bandwidth = max(min(high, 0.49 * fs) - low, 1.0)
        return 1000.0 / bandwidth

    def describe(self, samplerate: int) -> str:
        samples = self.render(int(samplerate)).size
        return (
            f"{self.kind} {self.duration_ms:g} ms ({samples} samples)"
            f" {self.band_hz[0]:g}-{self.band_hz[1]:g} Hz at {self.level_dbfs:g} dBFS,"
            f" matched-filter lobe {self.lobe_ms(int(samplerate)):.3f} ms"
        )

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "band_hz": [self.band_hz[0], self.band_hz[1]],
            "duration_ms": self.duration_ms,
            "level_dbfs": self.level_dbfs,
        }


# ---------------------------------------------------------------------------------
# Level / headroom management
# ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class LevelReport:
    """What a signal actually does to the digital signal path."""

    peak_dbfs: float
    rms_dbfs: float
    crest_factor_db: float
    headroom_db: float
    clipped_samples: int = 0

    @property
    def would_clip(self) -> bool:
        return self.clipped_samples > 0 or self.peak_dbfs > 0.0

    @property
    def headroom_limited(self) -> bool:
        """True when there is less than 1 dB of digital headroom left."""
        return self.headroom_db < 1.0

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "peak_dbfs": round(self.peak_dbfs, 3),
            "rms_dbfs": round(self.rms_dbfs, 3),
            "crest_factor_db": round(self.crest_factor_db, 3),
            "headroom_db": round(self.headroom_db, 3),
            "clipped_samples": self.clipped_samples,
        }

    def __str__(self) -> str:
        return (
            f"peak {self.peak_dbfs:6.1f} dBFS  rms {self.rms_dbfs:6.1f} dBFS  "
            f"crest {self.crest_factor_db:5.1f} dB  headroom {self.headroom_db:5.1f} dB"
        )


def level_report(x: np.ndarray, *, clip_threshold: float = 0.999) -> LevelReport:
    """Peak/RMS/crest/headroom summary of a float signal."""
    arr = np.asarray(x, dtype=float)
    if arr.size == 0:
        raise ValueError("level_report() needs a non-empty signal")
    peak = float(np.max(np.abs(arr)))
    rms_val = float(rms(arr))
    peak_db = lin_to_db(max(peak, 1e-12))
    rms_db = lin_to_db(max(rms_val, 1e-12))
    return LevelReport(
        peak_dbfs=peak_db,
        rms_dbfs=rms_db,
        crest_factor_db=peak_db - rms_db,
        headroom_db=-peak_db,
        clipped_samples=int(np.count_nonzero(np.abs(arr) >= clip_threshold)),
    )


def fit_level(
    signal: np.ndarray,
    target_level_dbfs: float,
    *,
    mode: str = "peak",
    safety_db: float = 0.0,
) -> np.ndarray:
    """Rescale ``signal`` so its peak (or RMS) lands on ``target_level_dbfs``."""
    if mode == "peak":
        current = lin_to_db(float(np.max(np.abs(signal))))
    elif mode == "rms":
        current = lin_to_db(float(rms(signal)))
    else:
        raise ValueError(f"unknown mode {mode!r}")
    return signal * db_to_lin(target_level_dbfs + safety_db - current)


def clamp_to_headroom(signal: np.ndarray, limit_dbfs: float = 0.0) -> np.ndarray:
    """Scale down (never up) so the signal cannot clip the output."""
    report = level_report(signal)
    if report.peak_dbfs <= limit_dbfs:
        return signal
    return signal * db_to_lin(limit_dbfs - report.peak_dbfs)


def describe_sweep(spec: SweepSpec, samplerate: int) -> str:
    """One-line human summary of a sweep, used in CLI output and run logs."""
    lead, n, tail = spec.samples_at(samplerate)
    rate = abs(math.log2(spec.fend / spec.fstart)) / spec.duration_s
    return (
        f"{spec.name} {spec.low_hz:g}-{spec.high_hz:g} Hz in {spec.duration_s:g} s "
        f"({rate:.2f} oct/s), {spec.level_dbfs:g} dBFS peak, "
        f"{(lead + n + tail) / samplerate:.2f} s @ {samplerate} Hz"
    )


def _dc_block(x: np.ndarray) -> np.ndarray:
    """Remove the DC term.

    A plain mean subtraction is used on purpose: a ramp/high-pass style blocker
    adds low-frequency energy inside the band that a subwoofer sweep measures
    (10 Hz and up), which would show up as a phantom near-DC impulse response.
    Combined with the fades the residual click energy is negligible.
    """
    return x - float(np.mean(x))


def _resample(x: np.ndarray, sr_in: int, sr_out: int) -> np.ndarray:
    if sr_in == sr_out:
        return x
    from math import gcd

    g = gcd(int(sr_in), int(sr_out))
    return sps.resample_poly(x, int(sr_out) // g, int(sr_in) // g)


__all__ = [
    "DEFAULT_SWEEPS",
    "DEFAULT_TIMING_BAND_HZ",
    "DEFAULT_TIMING_CHIRP_MS",
    "DEFAULT_TIMING_LEVEL_DBFS",
    "TIMING_KINDS",
    "LevelReport",
    "SweepSpec",
    "TimingChirp",
    "clamp_to_headroom",
    "describe_sweep",
    "fit_level",
    "level_report",
    "make_burst",
    "make_impulse",
    "make_log_sweep",
    "make_noise",
    "make_sine",
    "place_in_channels",
    "sweep_length_samples",
    "sweep_start_index",
]
