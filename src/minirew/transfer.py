"""Transfer function, fractional-octave smoothing and plotting/export data prep.

A measurement is stored as an impulse response; everything downstream (plots, PEQ
fitting, target-curve comparison, REW/MSO import) works on the *transfer function*
derived from it, so the conversions live here:

* :func:`ir_to_transfer` - FFT of the impulse response into
  :class:`TransferFunction` (magnitude dB, phase degrees, group delay ms).
* :func:`smooth_fractional_octave` - 1/12, 1/6, 1/3 ... octave smoothing with the
  classic ``smoothFract`` window: same number of points out, averaging done in
  the linear domain with mirrored edges.
* :func:`minimum_phase_deg` - minimum-phase reconstruction from a magnitude curve
  (Kramers-Kronig/Hilbert), which is how REW turns a smoothed curve back into a
  phase/fir for listening checks.
* REW-compatible text export/import so an minirew run can be dropped straight into
  MSO (the vendored ``target_curve.txt`` uses the same three-column shape).
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import numpy as np
from scipy.fft import rfft

from .calibration import interpolate_log
from .errors import MinirewError
from .util import (
    DB_FLOOR,
    atomic_write,
    fft_len,
    lin_to_db,
    logspace_freqs,
)

#: Smoothing options accepted by :meth:`TransferFunction.smoothed` (bands per octave).
SMOOTHING_FRACTIONS = (1, 2, 3, 6, 12, 24)
_SMOOTHING_ALIASES = {
    "none": None,
    "1/1": 1,
    "1/3": 3,
    "1/6": 6,
    "1/12": 12,
    "1/24": 24,
    "third": 3,
    "sixth": 6,
}


def normalize_smoothing(value: str | float | int | None) -> int | None:
    """Accept ``'1/6'``, ``6``, ``'none'`` or ``None`` and return bands/octave."""
    if value is None:
        return None
    if isinstance(value, str):
        key = value.strip().lower()
        if key in ("", "none", "off", "raw"):
            return None
        if key in _SMOOTHING_ALIASES:
            return _SMOOTHING_ALIASES[key]
        try:
            value = float(key)
        except ValueError as exc:  # pragma: no cover - defensive
            raise MinirewError(f"unknown smoothing option {value!r}") from exc
    value = float(value)
    if value <= 0:
        raise MinirewError(f"smoothing must be > 0 bands/octave, got {value}")
    return int(round(value))


@dataclass
class TransferFunction:
    """Frequency response: magnitude (dB), phase (deg) and optional group delay."""

    freqs: np.ndarray
    magnitude_db: np.ndarray
    phase_deg: np.ndarray | None = None
    group_delay_ms: np.ndarray | None = None
    samplerate: int | None = None
    meta: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.freqs = np.asarray(self.freqs, dtype=float).reshape(-1)
        self.magnitude_db = np.asarray(self.magnitude_db, dtype=float).reshape(-1)
        if self.freqs.size != self.magnitude_db.size:
            raise MinirewError("freqs and magnitude_db must have the same length")
        if self.freqs.size and np.any(np.diff(self.freqs) <= 0):
            raise MinirewError("freqs must be strictly increasing")
        for name in ("phase_deg", "group_delay_ms"):
            value = getattr(self, name)
            if value is not None:
                value = np.asarray(value, dtype=float).reshape(-1)
                if value.size != self.freqs.size:
                    raise MinirewError(
                        f"{name} has {value.size} points, expected {self.freqs.size}"
                    )
                setattr(self, name, value)

    def __len__(self) -> int:
        return int(self.freqs.size)

    # -- transforms ---------------------------------------------------------

    def smoothed(
        self, fraction: str | int | None = "1/6", *, average: str = "energy"
    ) -> TransferFunction:
        """Fractional-octave smoothed copy (magnitude and group delay smoothed)."""
        n = normalize_smoothing(fraction)
        if n is None or self.freqs.size < 3:
            return replace(self, meta={**self.meta, "smoothing": None})
        mag = smooth_fractional_octave(self.freqs, self.magnitude_db, n, average=average)
        gd = None
        if self.group_delay_ms is not None:
            gd = smooth_fractional_octave(self.freqs, self.group_delay_ms, n, average="db")
        phase = None
        if self.phase_deg is not None:
            # Phase is smoothed with the same window so the two curves stay
            # comparable, but always in the dB/degree domain (linear phase values).
            phase = smooth_fractional_octave(self.freqs, self.phase_deg, n, average="db")
        return TransferFunction(
            freqs=self.freqs.copy(),
            magnitude_db=mag,
            phase_deg=phase,
            group_delay_ms=gd,
            samplerate=self.samplerate,
            meta={**self.meta, "smoothing": f"1/{n}"},
        )

    def resampled(
        self,
        *,
        fmin: float | None = None,
        fmax: float | None = None,
        points_per_octave: float = 48.0,
    ) -> TransferFunction:
        """Interpolate onto a clean log-frequency grid (what plots use)."""
        fmin = float(fmin if fmin is not None else max(self.freqs[0], 1e-3))
        fmax = float(fmax if fmax is not None else self.freqs[-1])
        if not (0 < fmin < fmax):
            raise MinirewError(f"invalid band {fmin}..{fmax}")
        grid = logspace_freqs(fmin, fmax, points_per_octave)
        mag = interpolate_log(grid, self.freqs, self.magnitude_db, extrapolate="edge")
        phase = (
            None
            if self.phase_deg is None
            else interpolate_log(grid, self.freqs, self.phase_deg, extrapolate="edge")
        )
        gd = (
            None
            if self.group_delay_ms is None
            else interpolate_log(grid, self.freqs, self.group_delay_ms, extrapolate="edge")
        )
        return TransferFunction(
            freqs=grid,
            magnitude_db=mag,
            phase_deg=phase,
            group_delay_ms=gd,
            samplerate=self.samplerate,
            meta={**self.meta, "resampled_points_per_octave": points_per_octave},
        )

    def cropped(self, fmin: float, fmax: float) -> TransferFunction:
        mask = (self.freqs >= fmin) & (self.freqs <= fmax)
        if not np.any(mask):
            raise MinirewError(f"no frequencies in {fmin}..{fmax} Hz")
        return TransferFunction(
            freqs=self.freqs[mask],
            magnitude_db=self.magnitude_db[mask],
            phase_deg=None if self.phase_deg is None else self.phase_deg[mask],
            group_delay_ms=None if self.group_delay_ms is None else self.group_delay_ms[mask],
            samplerate=self.samplerate,
            meta=self.meta,
        )

    def shifted(self, delay_s: float) -> TransferFunction:
        """Subtract a pure delay from the phase (REW's "align delay" on a plot)."""
        if self.phase_deg is None:
            return self
        phase = self.phase_deg - 360.0 * self.freqs * delay_s
        return replace(self, phase_deg=wrap_phase(phase))

    def with_minimum_phase(self) -> TransferFunction:
        """Replace the phase with the minimum-phase phase of the magnitude."""
        return replace(self, phase_deg=minimum_phase_deg(self.freqs, self.magnitude_db))

    def magnitude_at(self, freqs: Sequence[float] | np.ndarray) -> np.ndarray:
        return interpolate_log(
            np.asarray(freqs, dtype=float), self.freqs, self.magnitude_db, extrapolate="edge"
        )

    def in_band_mean_db(
        self, fmin: float, fmax: float, *, smoothing: str | int | None = None
    ) -> float:
        """Energy average of the response over a band (used by the trim solver)."""
        tf = self if smoothing is None else self.smoothed(smoothing)
        mask = (tf.freqs >= fmin) & (tf.freqs <= fmax)
        if not np.any(mask):
            raise MinirewError(f"no frequencies in {fmin}..{fmax} Hz")
        return float(10.0 * math.log10(float(np.mean(10.0 ** (tf.magnitude_db[mask] / 10.0)))))

    # -- export -------------------------------------------------------------

    def to_rows(self) -> np.ndarray:
        """``(n, 3)`` array of frequency / magnitude / phase, zeros where unknown."""
        phase = np.zeros_like(self.freqs) if self.phase_deg is None else self.phase_deg
        return np.column_stack([self.freqs, self.magnitude_db, phase])

    def write_rew_txt(self, path: str | Path, *, header: str | None = None) -> Path:
        """Write the three-column text format REW and MSO import."""
        rows = self.to_rows()
        head = header or "Freq(Hz) Magnitude(dB) Phase(degrees)"
        body = "\n".join(f"{f:.6g} {m:.6g} {p:.6g}" for f, m, p in rows)
        return atomic_write(path, f"# {head}\n{body}\n".encode())

    def write_csv(self, path: str | Path) -> Path:
        """Richer CSV for downstream tooling (freq, mag, phase, group delay)."""
        gd = (
            self.group_delay_ms
            if self.group_delay_ms is not None
            else np.full_like(self.freqs, np.nan)
        )
        phase = self.phase_deg if self.phase_deg is not None else np.full_like(self.freqs, np.nan)
        rows = "\n".join(
            f"{f:.6g},{m:.5g},{p:.5g},{g:.5g}"
            for f, m, p, g in zip(self.freqs, self.magnitude_db, phase, gd, strict=True)
        )
        return atomic_write(
            path, f"freq_hz,magnitude_db,phase_deg,group_delay_ms\n{rows}\n".encode()
        )

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "samplerate": self.samplerate,
            "points": len(self),
            "band_hz": [float(self.freqs[0]), float(self.freqs[-1])] if len(self) else None,
            "smoothing": self.meta.get("smoothing"),
            "meta": self.meta or None,
        }

    def summary(self) -> str:
        band = f"{self.freqs[0]:g}-{self.freqs[-1]:g} Hz" if len(self) else "empty"
        return (
            f"TF {len(self)} pts {band}"
            + (f" (smoothing {self.meta['smoothing']})" if self.meta.get("smoothing") else ", raw")
            + (" +phase" if self.phase_deg is not None else "")
        )


# ---------------------------------------------------------------------------------
# Construction
# ---------------------------------------------------------------------------------


def ir_to_transfer(
    h: np.ndarray,
    samplerate: int,
    *,
    n_fft: int | None = None,
    fmin: float | None = None,
    fmax: float | None = None,
    group_delay: bool = True,
    meta: dict[str, Any] | None = None,
) -> TransferFunction:
    """FFT an impulse response into a transfer function.

    The phase is referenced to sample 0 of ``h``, i.e. the impulse response's own
    arrival convention is preserved (callers align by :attr:`ImpulseResponse`
    metadata, not here).
    """
    h = np.asarray(h, dtype=float).reshape(-1)
    if h.size == 0:
        raise MinirewError("empty impulse response")
    n = int(n_fft or fft_len(max(2 * h.size, 256)))
    spec = rfft(h, n)
    freqs = np.linspace(0.0, samplerate / 2.0, spec.size)
    mag = lin_to_db(np.abs(spec), floor=DB_FLOOR)
    phase = wrap_phase(np.rad2deg(np.angle(spec)))
    mag[0] = mag[min(1, mag.size - 1)]  # DC bin carries no acoustic information
    mask = np.ones(freqs.size, dtype=bool)
    if fmin is not None:
        mask &= freqs >= fmin
    if fmax is not None:
        mask &= freqs <= fmax
    mask[0] = False
    freqs, mag, phase = freqs[mask], mag[mask], phase[mask]
    gd = group_delay_from_phase(freqs, phase) if group_delay else None
    return TransferFunction(
        freqs=freqs,
        magnitude_db=mag,
        phase_deg=phase,
        group_delay_ms=gd,
        samplerate=samplerate,
        meta=dict(meta or {}),
    )


def transfer_from_spectrum(
    freqs: np.ndarray, spectrum: np.ndarray, *, samplerate: int | None = None
) -> TransferFunction:
    """Build a transfer function from an arbitrary complex response."""
    freqs = np.asarray(freqs, dtype=float).reshape(-1)
    spec = np.asarray(spectrum, dtype=complex).reshape(-1)
    order = np.argsort(freqs)
    freqs, spec = freqs[order], spec[order]
    phase = wrap_phase(np.rad2deg(np.angle(spec)))
    return TransferFunction(
        freqs=freqs,
        magnitude_db=lin_to_db(np.abs(spec), floor=DB_FLOOR),
        phase_deg=phase,
        group_delay_ms=group_delay_from_phase(freqs, phase),
        samplerate=samplerate,
    )


def group_delay_from_phase(freqs: np.ndarray, phase_deg: np.ndarray) -> np.ndarray:
    """Group delay in milliseconds from unwrapped phase (negative slope)."""
    freqs = np.asarray(freqs, dtype=float)
    if freqs.size < 3:
        return np.zeros_like(freqs)
    phase = np.unwrap(np.deg2rad(np.asarray(phase_deg, dtype=float)))
    # np.gradient handles non-uniform frequency spacing.
    dphi_df = np.gradient(phase, freqs, edge_order=2)
    return -dphi_df / (2.0 * math.pi) * 1000.0


def wrap_phase(phase_deg: np.ndarray) -> np.ndarray:
    """Wrap phase into (-180, +180] degrees."""
    return (np.asarray(phase_deg, dtype=float) + 180.0) % 360.0 - 180.0


# ---------------------------------------------------------------------------------
# Smoothing
# ---------------------------------------------------------------------------------


def smooth_fractional_octave(
    freqs: Sequence[float] | np.ndarray,
    values: Sequence[float] | np.ndarray,
    fraction: int = 3,
    *,
    average: str = "energy",
    edge: str = "mirror",
) -> np.ndarray:
    """Fractional-octave smoothing that keeps the input grid.

    ``fraction`` is bands per octave (3 = 1/3 octave), i.e. the averaging window
    around each centre frequency spans ``1/fraction`` octaves.  Following the
    classic ``smoothFract`` recipe the average is taken over the *linear* values
    (``average='energy'``, correct for magnitudes in dB), with mirrored data
    outside the band edges so the end points do not sag.  ``average='db'`` keeps
    the arithmetic mean of the values themselves (right for phase and group
    delay), ``'power'`` averages in power.
    """
    freqs = np.asarray(freqs, dtype=float).reshape(-1)
    values = np.asarray(values, dtype=float).reshape(-1)
    if freqs.size != values.size:
        raise MinirewError("freqs/values length mismatch")
    n = freqs.size
    if n < 3:
        return values.copy()
    if edge not in ("mirror", "hold", "zero", "truncate"):
        raise ValueError(f"unknown edge handling {edge!r}")
    half = 0.5 / float(fraction)
    logf = np.log2(freqs)

    if average == "energy":
        work = 10.0 ** (values / 20.0)
    elif average == "power":
        work = 10.0 ** (values / 10.0)
    elif average == "db":
        work = values.astype(float)
    else:
        raise ValueError(f"unknown averaging {average!r}")

    # Pad first so a band centred on a first/last bin still sees data: a mirrored
    # copy of the end segments, reflected in log frequency (the same trick
    # smoothFract uses, so the curves do not sag at both ends).
    pad = 0 if edge == "truncate" else min(n - 1, max(1, int(np.median(_band_widths(logf, half)))))
    if pad and edge == "mirror":
        pad_logf = np.concatenate(
            [2 * logf[0] - logf[1 : pad + 1][::-1], logf, 2 * logf[-1] - logf[-1 - pad : -1][::-1]]
        )
        pad_values = np.concatenate([work[1 : pad + 1][::-1], work, work[-1 - pad : -1][::-1]])
    elif pad and edge == "hold":
        pad_logf = np.concatenate(
            [
                logf[0] - (logf[1 : pad + 1][::-1] - logf[0]),
                logf,
                logf[-1] + (logf[-1] - logf[-1 - pad : -1][::-1]),
            ]
        )
        pad_values = np.concatenate([np.full(pad, work[0]), work, np.full(pad, work[-1])])
    elif pad:
        pad_logf = np.concatenate(
            [
                logf[0] - (logf[1 : pad + 1][::-1] - logf[0]),
                logf,
                logf[-1] + (logf[-1] - logf[-1 - pad : -1][::-1]),
            ]
        )
        pad_values = np.concatenate([np.zeros(pad), work, np.zeros(pad)])
    else:
        pad_logf, pad_values = logf, work
    pad_values = np.nan_to_num(pad_values, nan=0.0, posinf=0.0, neginf=0.0)

    lo = np.searchsorted(pad_logf, logf - half, side="left")
    hi = np.searchsorted(pad_logf, logf + half, side="right")
    csum = np.concatenate(([0.0], np.cumsum(pad_values)))
    counts = np.maximum(hi - lo, 1)
    out = (csum[hi] - csum[lo]) / counts

    if average == "energy":
        return 20.0 * np.log10(np.maximum(out, 10.0 ** (DB_FLOOR / 20.0)))
    if average == "power":
        return 10.0 * np.log10(np.maximum(out, 10.0 ** (DB_FLOOR / 10.0)))
    return out


def _band_widths(logf: np.ndarray, half: float) -> np.ndarray:
    """Number of bins inside the smoothing band, per centre bin."""
    lo = np.searchsorted(logf, logf - half, side="left")
    hi = np.searchsorted(logf, logf + half, side="right")
    return np.maximum(hi - lo, 1)


def band_edges(
    freqs: Sequence[float] | np.ndarray, fraction: int = 3
) -> tuple[np.ndarray, np.ndarray]:
    """Lower/upper edge of the smoothing band around each centre frequency."""
    freqs = np.asarray(freqs, dtype=float)
    half = 0.5 / float(fraction)
    return freqs / 2.0**half, freqs * 2.0**half


# ---------------------------------------------------------------------------------
# Minimum phase
# ---------------------------------------------------------------------------------


def minimum_phase_deg(freqs: np.ndarray, magnitude_db: np.ndarray) -> np.ndarray:
    """Minimum-phase phase (degrees) implied by a magnitude curve.

    Real-cepstrum reconstruction (Oppenheim & Schafer 12.3, the same trick used to
    design minimum-phase FIRs from a magnitude spec): the magnitude is placed on a
    uniform linear-frequency grid, made Hermitian, inverse-transformed to the real
    cepstrum, liftered (positive quefrency doubled), then transformed back; the
    imaginary part of the result is the minimum-phase phase.

    ``freqs`` may be any strictly increasing grid; it is interpolated onto a uniform
    one first.  The output is relative (an arbitrary constant phase offset is
    expected) - compare shapes, not absolute values.
    """
    freqs = np.asarray(freqs, dtype=float).reshape(-1)
    magnitude_db = np.asarray(magnitude_db, dtype=float).reshape(-1)
    if freqs.size < 8:
        raise MinirewError("minimum_phase_deg needs at least 8 points")
    n = int(freqs.size)
    grid = np.linspace(freqs[0], freqs[-1], n)
    log_mag = np.asarray(
        interpolate_log(grid, freqs, magnitude_db, extrapolate="edge"), dtype=float
    ) * (math.log(10.0) / 20.0)  # ln|H|
    # Hermitian extension of the log magnitude, then cepstrum.
    spec = np.concatenate([log_mag, log_mag[-2:0:-1]])
    cepstrum = np.fft.ifft(spec).real
    m = spec.size
    liftered = np.zeros(m)
    liftered[0] = cepstrum[0]
    liftered[1 : m // 2] = 2.0 * cepstrum[1 : m // 2]
    liftered[m // 2] = cepstrum[m // 2]
    complex_log = np.fft.fft(liftered)
    phase = np.rad2deg(complex_log[:n].imag)
    return wrap_phase(phase)


# ---------------------------------------------------------------------------------
# Import
# ---------------------------------------------------------------------------------


def read_response_txt(path: str | Path, *, columns: str = "auto") -> TransferFunction:
    """Read a REW/MSO exported response (whitespace/comma separated ``f mag [phase]``)."""
    path = Path(path)
    freqs: list[float] = []
    mags: list[float] = []
    phases: list[float] = []
    have_phase = False
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip().lstrip("\ufeff")
        if not line or line.startswith(("#", "%", "//")):
            continue
        parts = [p for p in line.replace(",", " ").split() if p]
        try:
            nums = [float(p) for p in parts[:4]]
        except ValueError:
            continue
        if len(nums) < 2:
            continue
        freqs.append(nums[0])
        mags.append(nums[1])
        if columns == "phase" or (columns == "auto" and len(nums) >= 3):
            have_phase = True
            phases.append(nums[2])
    if len(freqs) < 2:
        raise MinirewError(f"{path}: no numeric frequency/magnitude rows found")
    order = np.argsort(freqs)
    return TransferFunction(
        freqs=np.array(freqs)[order],
        magnitude_db=np.array(mags)[order],
        phase_deg=np.array(phases)[order] if have_phase else None,
        meta={"source": str(path)},
    )


def merge_curves(curves: Sequence[tuple[TransferFunction, float]]) -> TransferFunction:
    """Splice overlapping curves (e.g. a low-band and a high-band measurement).

    Each curve carries a weight in dB; inside the overlap the two are cross-faded
    linearly in log frequency, weighted accordingly.
    """
    if not curves:
        raise MinirewError("merge_curves() needs at least one curve")
    # One common grid spanning every curve, so the result does not depend on the
    # order the curves are handed over.
    low = float(min(float(np.min(tf.freqs)) for tf, _ in curves))
    high = float(max(float(np.max(tf.freqs)) for tf, _ in curves))
    points = max(64, int(round(48.0 * max(math.log2(high / max(low, 1e-3)), 1.0))))
    grid = np.geomspace(low, high, points)
    total = None
    weight_sum = None
    refs = [(tf.resampled(points_per_octave=48.0), float(weight)) for tf, weight in curves]
    for ref, weight in refs:
        values = ref.magnitude_at(grid) + weight
        # Taper to zero weight outside the curve's own band.
        edge = 0.15
        inside = (grid >= ref.freqs[0]) & (grid <= ref.freqs[-1])
        ramp = np.zeros_like(grid)
        ramp[inside] = 1.0
        lo_edge = (grid < ref.freqs[0]) & (grid >= ref.freqs[0] * (1 - edge))
        ramp[lo_edge] = 0.5 * (1 + np.cos(np.pi * (ref.freqs[0] / grid[lo_edge] - 1) / edge))
        hi_edge = (grid > ref.freqs[-1]) & (grid <= ref.freqs[-1] * (1 + edge))
        ramp[hi_edge] = 0.5 * (1 + np.cos(np.pi * (grid[hi_edge] / ref.freqs[-1] - 1) / edge))
        w = np.maximum(ramp, 1e-9)
        total = values * w if total is None else total + values * w
        weight_sum = w.copy() if weight_sum is None else weight_sum + w
    assert total is not None and weight_sum is not None
    return TransferFunction(
        freqs=grid, magnitude_db=total / weight_sum, meta={"merged_curves": len(curves)}
    )


def plot_payload(
    tf: TransferFunction,
    *,
    target: TransferFunction | None = None,
    smoothing: str | int | None = None,
) -> dict[str, Any]:
    """JSON-ready arrays for a plot (magnitude, phase, group delay, target error)."""
    curve = tf if smoothing is None else tf.smoothed(smoothing)
    out: dict[str, Any] = {
        "freqs": curve.freqs.tolist(),
        "magnitude_db": curve.magnitude_db.tolist(),
        "phase_deg": None if curve.phase_deg is None else curve.phase_deg.tolist(),
        "group_delay_ms": None if curve.group_delay_ms is None else curve.group_delay_ms.tolist(),
        "band_hz": [float(curve.freqs[0]), float(curve.freqs[-1])] if len(curve) else None,
        "smoothing": curve.meta.get("smoothing"),
    }
    if target is not None:
        err = curve.magnitude_db - target.magnitude_at(curve.freqs)
        out["target_error_db"] = err.tolist()
        out["target_band_hz"] = [float(target.freqs[0]), float(target.freqs[-1])]
    return out


def band_levels(
    tf: TransferFunction,
    bands: Sequence[tuple[str, float, float]],
    *,
    smoothing: str | int | None = None,
) -> list[dict[str, Any]]:
    """Mean level per named band - the table the SPL/trim reports use."""
    rows = []
    for name, fmin, fmax in bands:
        rows.append(
            {
                "band": name,
                "fmin_hz": fmin,
                "fmax_hz": fmax,
                "mean_db": round(tf.in_band_mean_db(fmin, fmax, smoothing=smoothing), 2),
            }
        )
    return rows


__all__ = [
    "SMOOTHING_FRACTIONS",
    "TransferFunction",
    "band_edges",
    "band_levels",
    "group_delay_from_phase",
    "ir_to_transfer",
    "merge_curves",
    "minimum_phase_deg",
    "normalize_smoothing",
    "plot_payload",
    "read_response_txt",
    "smooth_fractional_octave",
    "transfer_from_spectrum",
    "transfer_from_spectrum_note",
]

transfer_from_spectrum_note = "build a TransferFunction from any complex spectrum"
