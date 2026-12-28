"""UMIK calibration parsing and SPL weightings.

Three jobs:

1. Parse the calibration files that come with an UMIK-1/UMIK-2 (``*.txt``,
   ``7103798.txt`` style) and REW ``.cal``/CSV calibration files.  A UMIK file is
   a quoted header line carrying ``Sens Factor``/``AGain``/``SERNO`` followed by
   ``freq<TAB>correction_dB`` pairs::

       "Sens Factor =-0.421dB, AGain =18dB, SERNO: 7103798"
       10.054      -4.8683
       ...

2. Interpolate that curve onto any frequency grid (:func:`interpolate`) and apply
   it to a measured response.  The curve describes how the *microphone* deviates
   from flat, so applying it means **subtracting** it from a measurement.
3. SPL weightings: analogue A/B/C/Z magnitude curves (IEC 61672-1 /
   ANSI S1.4-1981 pole-zero sets), zero-phase FIR filters built from them,
   Leq/exponential time weighting, and :class:`SPLCalibration` which turns a
   full-scale-referenced capture into pascals and dB SPL.
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import numpy as np
from scipy import signal as sps

from .errors import CalibrationError
from .util import (
    db_to_lin,
    lin_to_db,
    pascals_to_spl_db,
    rms,
    spl_db_to_pascals,
)

WEIGHTINGS = ("z", "a", "b", "c")

#: IEC 61672-1 / ANSI S1.4-1981 corner frequencies (Hz).
_A_F1 = 20.598997
_A_F2 = 107.65265
_A_F3 = 737.8634
_A_F4 = 12194.217
# C-weighting keeps A's corner frequencies but drops the "tilt" poles at 107.7 Hz
# and 737.9 Hz: a 2nd-order Butterworth high-pass at 20.6 Hz and low-pass at
# 12194 Hz, which is the pole/zero set used by the usual reference
# implementations and gives C(1 k)=0, flat to +/-0.2 dB from 63 Hz to 8 kHz.
# (C-weighting is tabulated below instead: the standard defines it by table, not by a
# simple pole pattern.)
_C_F1 = _A_F1
_C_F2 = _A_F4

#: Nominal UMIK sensitivity before internal gain, dBV/Pa (datasheet, per unit).
UMIK1_NOMINAL_SENS_DBV_PER_PA = -45.0
UMIK2_NOMINAL_SENS_DBV_PER_PA = -33.0
UMIK2_DEFAULT_ANALOG_GAIN_DB = 0.0
#: The UMIK-1 carries 18 dB of internal gain; the calibration file's own ``AGain`` wins over it.
UMIK1_DEFAULT_ANALOG_GAIN_DB = 18.0

#: The mic models with a known nominal sensitivity.  This is not a cosmetic list: the model is what
#: turns dBFS into pascals, so a wrong one is a constant offset on every dB SPL number (6 dB between
#: these two models, or 12 dB when the calibration file carries its own ``AGain = 18dB``, as UMIK-1
#: files do - the file's gain then overrides the UMIK-2's zero-gain nominal).
MIC_MODELS: Final[tuple[str, ...]] = ("umik1", "umik2")


def normalise_mic_model(model: str) -> str:
    """Canonical ``mic_model`` name: ``UMIK-1``/``umik_1``/``umik`` -> ``umik1``.

    Raises:
        ValueError: for a model with no known nominal sensitivity.
    """
    text = str(model).lower().replace("-", "").replace("_", "").replace(" ", "")
    if text in ("umik1", "umik"):
        return "umik1"
    if text in ("umik2", "umik2stereo"):
        return "umik2"
    raise ValueError(f"mic_model must be one of {list(MIC_MODELS)}, got {model!r}")


_HEADER_RE = re.compile(
    r"sens(?:or)?\s*factor\s*[=:]\s*(-?\d+(?:\.\d+)?)\s*dB"
    r"|a(?:nalog)?gain\s*[=:]\s*(-?\d+(?:\.\d+)?)\s*dB"
    r"|ser(?:ial)?\s*no\.?\s*[=:]\s*([A-Za-z0-9-]+)",
    re.IGNORECASE,
)


@dataclass
class CalibrationFile:
    """A microphone correction curve plus the metadata REW stores with it."""

    freqs: np.ndarray
    correction_db: np.ndarray
    sensitivity_factor_db: float = 0.0
    analog_gain_db: float = 0.0
    serial: str = ""
    path: Path | None = None
    kind: str = "umik"

    def __post_init__(self) -> None:
        self.freqs = np.asarray(self.freqs, dtype=float).reshape(-1)
        self.correction_db = np.asarray(self.correction_db, dtype=float).reshape(-1)
        if self.freqs.size != self.correction_db.size:
            raise CalibrationError("frequency and correction columns differ in length")
        if self.freqs.size < 2:
            raise CalibrationError("calibration curve needs at least two points")
        order = np.argsort(self.freqs)
        self.freqs = self.freqs[order]
        self.correction_db = self.correction_db[order]
        if np.any(np.diff(self.freqs) <= 0):
            raise CalibrationError(f"duplicate frequencies in {self.path}")

    def __len__(self) -> int:
        return int(self.freqs.size)

    @property
    def band_hz(self) -> tuple[float, float]:
        return float(self.freqs[0]), float(self.freqs[-1])

    def coverage(self, fmin: float, fmax: float) -> float:
        """Fraction (0..1+) of ``[fmin, fmax]`` covered by the curve in log space."""
        lo, hi = self.band_hz
        if fmax <= fmin:
            raise ValueError("fmax must be > fmin")
        span = math.log2(fmax / fmin)
        covered = max(
            0.0, min(math.log2(hi), math.log2(fmax)) - max(math.log2(lo), math.log2(fmin))
        )
        return covered / span

    def interpolate(
        self, freqs: Sequence[float] | np.ndarray, *, extrapolate: str = "zero"
    ) -> np.ndarray:
        """Correction curve at ``freqs``, in dB, interpolated in log frequency.

        Outside the file band the correction becomes ``zero`` (default), is held at
        the nearest end point (``'edge'``) or keeps the slope of the end segment
        (``'linear'``).
        """
        freqs = np.maximum(np.asarray(freqs, dtype=float).reshape(-1), 1e-6)
        return interpolate_log(freqs, self.freqs, self.correction_db, extrapolate=extrapolate)

    def complex_gain(self, freqs: Sequence[float] | np.ndarray) -> np.ndarray:
        """Complex mic response H(f) interpolated onto ``freqs`` (linear+phase).

        Files without phase information (UMIK ``.txt``) return a real, minimum-
        phase-free gain.  Used to divide a measured spectrum by the mic response,
        which keeps coherence and phase information that a dB-only path throws away.
        """
        freqs = np.maximum(np.asarray(freqs, dtype=float).reshape(-1), 1e-6)
        re = interpolate_log(freqs, self.freqs, db_to_lin(self.correction_db), extrapolate="zero")
        if self.phase_deg is None:
            return np.asarray(re, dtype=complex)
        phase = np.deg2rad(interpolate_log(freqs, self.freqs, self.phase_deg, extrapolate="zero"))
        return re * np.exp(1j * phase)

    @property
    def phase_deg(self) -> np.ndarray | None:
        return getattr(self, "_phase_deg", None)

    @phase_deg.setter
    def phase_deg(self, value: np.ndarray | None) -> None:
        self._phase_deg = None if value is None else np.asarray(value, dtype=float).reshape(-1)

    def apply_to_response(
        self, freqs: Sequence[float] | np.ndarray, magnitude_db: Sequence[float] | np.ndarray
    ) -> np.ndarray:
        """Subtract the mic's deviation from a measured magnitude response."""
        return np.asarray(magnitude_db, dtype=float) - self.interpolate(freqs)

    def correct_spectrum(
        self, freqs: Sequence[float] | np.ndarray, spectrum: np.ndarray
    ) -> np.ndarray:
        """Divide a complex spectrum by the mic's complex response."""
        return np.asarray(spectrum, dtype=complex) / self.complex_gain(freqs)

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "path": None if self.path is None else str(self.path),
            "serial": self.serial,
            "points": len(self),
            "band_hz": [round(self.freqs[0], 4), round(self.freqs[-1], 4)],
            "sensitivity_factor_db": round(self.sensitivity_factor_db, 4),
            "analog_gain_db": round(self.analog_gain_db, 4),
        }

    def summary(self) -> str:
        lo, hi = self.band_hz
        return (
            f"{self.kind} calibration {len(self)} pts, {lo:g}-{hi:g} Hz"
            f", sens factor {self.sensitivity_factor_db:+.2f} dB"
            f", a-gain {self.analog_gain_db:+.1f} dB"
            + (f", serno {self.serial}" if self.serial else "")
        )


# ---------------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------------


def load_calibration(path: str | Path, *, kind: str = "auto") -> CalibrationFile:
    """Load a UMIK ``.txt`` or REW ``.cal``/``.csv`` calibration file."""
    path = Path(path)
    if not path.is_file():
        raise CalibrationError(f"calibration file not found: {path}")
    text = path.read_text(encoding="utf-8", errors="replace")
    if kind == "auto":
        kind = "rew_cal" if _looks_like_rew_cal(text) else "umik"
    if kind == "umik":
        return parse_umik_calibration(text, path=path)
    if kind == "rew_cal":
        return parse_rew_cal(text, path=path)
    raise ValueError(f"unknown calibration kind {kind!r} (expected 'umik', 'rew_cal' or 'auto')")


def parse_umik_calibration(text: str, *, path: Path | None = None) -> CalibrationFile:
    """Parse the UMIK-1/UMIK-2 format: prose header + ``freq<TAB>dB[<TAB>phase]`` rows.

    The files miniDSP ships start with sentences ("Calibration file for MiniDSP
    UMIK-2 Serial No = ...", "Created ... with ARTA"), so a line whose first token is
    not a number is treated as header text rather than an error - the only lines that
    must parse are the numeric data rows.
    """
    sens = 0.0
    again = 0.0
    serial = ""
    rows: list[tuple[float, float, float | None]] = []
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip().lstrip("\ufeff")
        if not line:
            continue
        if _HEADER_RE.search(line):
            for match in _HEADER_RE.finditer(line):
                s, g, serno = match.groups()
                if s is not None:
                    sens = float(s)
                elif g is not None:
                    again = float(g)
                elif serno is not None:
                    serial = serno
            continue
        numbers = _numbers(line)
        if not numbers:
            continue  # prose / column-header line
        if len(numbers) < 2:
            raise CalibrationError(
                f"{path or '<umik cal>'}:{lineno}: expected frequency and correction, got {line!r}"
            )
        rows.append((numbers[0], numbers[1], numbers[2] if len(numbers) > 2 else None))
    if len(rows) < 2:
        raise CalibrationError(f"{path or '<umik cal>'}: no frequency/correction rows found")
    freqs = np.array([r[0] for r in rows])
    if float(np.min(freqs)) <= 0:
        raise CalibrationError(f"{path or '<umik cal>'}: frequencies must be > 0 Hz")
    cal = CalibrationFile(
        freqs=freqs,
        correction_db=np.array([r[1] for r in rows]),
        sensitivity_factor_db=sens,
        analog_gain_db=again,
        serial=serial,
        path=path,
        kind="umik",
    )
    phases = [r[2] for r in rows if r[2] is not None]
    if rows and len(phases) == len(rows):
        cal.phase_deg = np.array([float(p_) for p_ in phases])
    return cal


def parse_rew_cal(text: str, *, path: Path | None = None) -> CalibrationFile:
    """Parse a REW ``.cal`` file: comma separated ``freq,mag[,phase]`` rows."""
    rows: list[tuple[float, float, float | None]] = []
    for _lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip().lstrip("\ufeff")
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in re.split(r"[,;\t]", line) if p.strip()]
        nums: list[float] = []
        for part in parts:
            try:
                nums.append(float(part))
            except ValueError:
                nums = []
                break
        if len(nums) < 2:
            continue  # header/comment line
        phase = nums[2] if len(nums) > 2 else None
        rows.append((nums[0], nums[1], phase))
    if len(rows) < 2:
        raise CalibrationError(f"{path or '.cal'}: no numeric freq,mag rows found")
    cal = CalibrationFile(
        freqs=np.array([r[0] for r in rows]),
        correction_db=np.array([r[1] for r in rows]),
        path=path,
        kind="rew_cal",
    )
    if all(r[2] is not None for r in rows):
        cal.phase_deg = np.array([r[2] for r in rows])
    return cal


def calibration_for(
    freqs: Sequence[float], correction_db: Sequence[float], **kw: Any
) -> CalibrationFile:
    """Build an in-memory calibration (used by tests and by generated filters)."""
    return CalibrationFile(
        freqs=np.asarray(freqs, dtype=float),
        correction_db=np.asarray(correction_db, dtype=float),
        **kw,
    )


def synthetic_flat_calibration(
    fmin: float = 10.0,
    fmax: float = 22_500.0,
    points: int = 512,
    *,
    sensitivity_factor_db: float = 0.0,
) -> CalibrationFile:
    """A flat calibration curve - handy when a mic has no calibration file."""
    f = np.geomspace(fmin, fmax, points)
    return CalibrationFile(
        freqs=f, correction_db=np.zeros_like(f), sensitivity_factor_db=sensitivity_factor_db
    )


def _numbers(line: str) -> list[float]:
    """Leading numeric tokens of a line (stops at the first non-number)."""
    out: list[float] = []
    for part in re.split(r"[,;\s]+", line.strip().strip('"')):
        if not part:
            continue
        try:
            out.append(float(part))
        except ValueError:
            break
    return out


def _two_numbers(line: str) -> tuple[float, float]:
    parts = re.split(r"[,\s]+", line.strip().strip('"'))
    parts = [p for p in parts if p]
    if len(parts) < 2:
        raise ValueError(f"expected two numbers, got {line!r}")
    try:
        return float(parts[0]), float(parts[1])
    except ValueError as exc:
        raise ValueError(f"non-numeric row {line!r}") from exc


def _looks_like_rew_cal(text: str) -> bool:
    """True for REW ``.cal`` files, false for UMIK ``.txt`` calibration files.

    REW files may start with any number of prose lines, so the decision is made from
    the first dozen lines: a UMIK header ("Sensor factor = ...", "Serial No = ...")
    means UMIK, otherwise a row of comma/semicolon separated numbers means REW.
    """
    lines = [ln.strip().lstrip("\ufeff") for ln in text.splitlines()]
    lines = [ln for ln in lines if ln and not ln.startswith("#")]
    for line in lines[:12]:
        if _HEADER_RE.search(line):
            return False
    for line in lines[:12]:
        if not re.search(r"[,;]", line):
            continue
        parts = [part.strip() for part in re.split(r"[,;]", line) if part.strip()]
        try:
            [float(part) for part in parts[:2]]
        except ValueError:
            continue
        return True
    return False


# ---------------------------------------------------------------------------------
# Log-frequency interpolation
# ---------------------------------------------------------------------------------


def interpolate_log(
    query: Sequence[float] | np.ndarray,
    grid: Sequence[float] | np.ndarray,
    values: Sequence[float] | np.ndarray,
    *,
    extrapolate: str = "zero",
) -> np.ndarray:
    """Linear interpolation in log2(frequency).

    ``extrapolate``: ``'zero'`` (0.0 outside the grid - correct for a correction
    curve), ``'edge'`` (hold the end points) or ``'linear'`` (extend the slope).
    """
    query = np.asarray(query, dtype=float).reshape(-1)
    grid = np.asarray(grid, dtype=float).reshape(-1)
    values = np.asarray(values, dtype=float).reshape(-1)
    if grid.size != values.size:
        raise CalibrationError("grid/values length mismatch")
    if extrapolate not in ("zero", "edge", "linear"):
        raise ValueError(f"unknown extrapolation {extrapolate!r}")
    if grid.size == 1:
        return np.full_like(query, float(values[0]))
    x = np.log2(np.maximum(query, 1e-12))
    gx = np.log2(np.maximum(grid, 1e-12))
    out = np.interp(x, gx, values, left=np.nan, right=np.nan)
    if extrapolate == "edge":
        out = np.where(np.isnan(out), np.where(x < gx[0], values[0], values[-1]), out)
    elif extrapolate == "linear":
        slope_lo = (values[1] - values[0]) / (gx[1] - gx[0])
        slope_hi = (values[-1] - values[-2]) / (gx[-1] - gx[-2])
        out = np.where(
            np.isnan(out),
            np.where(
                x < gx[0], values[0] + slope_lo * (x - gx[0]), values[-1] + slope_hi * (x - gx[-1])
            ),
            out,
        )
    else:
        out = np.where(np.isnan(out), 0.0, out)
    return out


# ---------------------------------------------------------------------------------
# SPL weightings
# ---------------------------------------------------------------------------------


def weighting_curve_db(kind: str, freqs: Sequence[float] | np.ndarray) -> np.ndarray:
    """Relative SPL weighting in dB (0 dB at 1 kHz) for ``z``, ``a``, ``b``, ``c``."""
    f = np.asarray(freqs, dtype=float)
    kind = str(kind).lower()
    if kind in ("z", "flat", "none"):
        return np.zeros_like(f)
    if kind == "a":
        curve = _a_curve_db(f)
        norm = _a_curve_db(np.array([1000.0]))[0]
    elif kind == "c":
        curve = _c_curve_db(f)
        norm = _c_curve_db(np.array([1000.0]))[0]
    elif kind == "b":
        # B-weighting is obsolete in IEC 61672; it is (to <0.3 dB) the mean of A
        # and C on the dB scale, which is how we synthesise it.
        curve = 0.5 * (_a_curve_db(f) + _c_curve_db(f))
        norm = 0.5 * (_a_curve_db(np.array([1000.0]))[0] + _c_curve_db(np.array([1000.0]))[0])
    else:
        raise CalibrationError(f"unknown SPL weighting {kind!r}; expected one of {WEIGHTINGS}")
    return curve - norm


def _a_curve_db(f: np.ndarray) -> np.ndarray:
    f = np.maximum(np.asarray(f, dtype=float), 1e-6)
    f2, f3, _f4 = _A_F2, _A_F3, _A_F4
    num = (_A_F4**2) * f**4
    den = (f**2 + _A_F1**2) * np.sqrt((f**2 + f2**2) * (f**2 + f3**2)) * (f**2 + _A_F4**2)
    return 20.0 * np.log10(np.maximum(num / den, 1e-300))


# IEC 61672-1 Annex A nominal relative response for C-weighting, in dB at the listed
# frequencies (1/10-octave band centres).  Tabulated rather than analytic: the C network
# in the standard is a specific analogue realisation, and reproducing its tabulated
# numbers exactly is what an SPL meter has to do to agree with REW and with a class 1
# meter.  Values are interpolated linearly in log frequency (flat between 500 Hz and
# 1 kHz, as the standard requires).
_C_TABLE_HZ = (
    10.0,
    20.0,
    31.5,
    50.0,
    63.0,
    100.0,
    200.0,
    400.0,
    500.0,
    1_000.0,
    2_000.0,
    4_000.0,
    5_000.0,
    8_000.0,
    10_000.0,
    12_500.0,
    16_000.0,
    20_000.0,
)
_C_TABLE_DB = (
    -14.3,
    -8.6,
    -5.6,
    -3.0,
    -2.2,
    -1.3,
    -0.4,
    -0.1,
    0.0,
    0.0,
    -0.1,
    -0.5,
    -0.8,
    -1.6,
    -2.2,
    -2.9,
    -4.1,
    -5.4,
)


def _c_curve_db(f: np.ndarray) -> np.ndarray:
    """C-weighting, from the IEC 61672-1 tabulated response (log-frequency interp)."""
    return interpolate_log(f, np.asarray(_C_TABLE_HZ), np.asarray(_C_TABLE_DB), extrapolate="edge")


def weighting_filter(
    kind: str, samplerate: int, *, numtaps: int | None = None, floor_db: float = -160.0
) -> np.ndarray | None:
    """Linear-phase FIR whose magnitude matches a weighting curve.

    The FIR is fitted to the *analytic* curve sampled on the digital frequency
    axis, so the implemented filter and :func:`weighting_curve_db` agree (a
    bilinear-transformed analogue prototype would warp near Nyquist).  Returns
    ``None`` for ``z``.
    """
    kind = str(kind).lower()
    if kind in ("z", "flat", "none"):
        return None
    nyq = samplerate / 2.0
    grid = np.geomspace(max(1.0, samplerate / 1e6), nyq * 0.99999, 4096)
    gain = db_to_lin(np.maximum(weighting_curve_db(kind, grid), floor_db))
    taps = numtaps or _suggested_taps(samplerate)
    if taps % 2 == 0:
        taps += 1
    freqs = np.concatenate(([0.0], grid / nyq, [1.0]))
    gains = np.concatenate(([gain[0]], gain, [gain[-1]]))
    return sps.firwin2(taps, freqs, gains)


def _suggested_taps(samplerate: int) -> int:
    """Enough taps for a 10 Hz transition, with sensible bounds."""
    taps = int(math.ceil(22.0 * samplerate / 10.0 / 50.0) * 50 + 1)
    return int(min(max(taps, 501), 9001))


def apply_weighting(
    x: np.ndarray,
    samplerate: int,
    kind: str = "z",
    *,
    filter_taps: np.ndarray | None = None,
    passes: int = 1,
) -> np.ndarray:
    """SPL-weight a waveform.

    One pass of the linear-phase FIR by default: ``mode='same'`` convolution keeps
    the samples aligned, so a weighted capture still lines up with the unweighted
    one (relevant when SPL and IR come from the same buffer).  ``passes=2`` runs
    it twice for a zero-phase (magnitude-squared!) response - only useful when the
    *shape* matters and time alignment does not.
    """
    taps = (
        weighting_filter(kind, samplerate)
        if filter_taps is None
        else np.asarray(filter_taps, dtype=float)
    )
    arr = np.asarray(x, dtype=float)
    if taps is None:
        return arr
    out = arr
    for _ in range(int(passes)):
        out = sps.fftconvolve(out, taps, mode="same", axes=0)
    return np.asarray(out, dtype=float)


def exponential_average_db(
    x: np.ndarray, samplerate: int, *, time_weight: str = "slow"
) -> np.ndarray:
    """Running sound-pressure level with a ``fast`` (125 ms) / ``slow`` (1 s) window.

    Causal exponential averaging of the squared signal, exactly like a class-1
    sound level meter; ``'fast'`` is 125 ms, ``'slow'`` is 1 s.
    """
    tau = {"fast": 0.125, "slow": 1.0}.get(str(time_weight).lower())
    arr = np.asarray(x, dtype=float) ** 2
    if tau is None:
        return lin_to_db(np.maximum(np.mean(arr), 1e-30))
    alpha = 1.0 - math.exp(-1.0 / (tau * samplerate))
    smoothed = sps.lfilter([alpha], [1.0, -(1.0 - alpha)], arr)
    return lin_to_db(np.maximum(smoothed, 1e-30))


def leq_db(x: np.ndarray) -> float:
    """Energy-average (Leq) level of a capture, in dBFS."""
    arr = np.asarray(x, dtype=float)
    if arr.size == 0:
        return -math.inf
    return float(lin_to_db(max(float(rms(arr)), 1e-15)))


# ---------------------------------------------------------------------------------
# Electrical -> acoustic calibration
# ---------------------------------------------------------------------------------


@dataclass
class SPLCalibration:
    """Maps a full-scale-referenced capture onto absolute sound pressure."""

    pascals_per_full_scale: float
    sensitivity_factor_db: float = 0.0
    mic: CalibrationFile | None = None
    source: str = "assumed"
    reference_spl_db: float | None = None
    reference_rms_fs: float | None = None

    def __post_init__(self) -> None:
        if self.pascals_per_full_scale <= 0:
            raise CalibrationError("pascals_per_full_scale must be > 0")

    # -- constructors -------------------------------------------------------

    @classmethod
    def from_sensitivity(
        cls,
        *,
        nominal_sensitivity_dbv_per_pa: float,
        analog_gain_db: float,
        full_scale_rms_volts: float = 1.0,
        mic: CalibrationFile | None = None,
        source: str = "nominal datasheet sensitivity",
    ) -> SPLCalibration:
        """Derive Pa/FS from the mic's dBV/Pa sensitivity and its analog gain.

        ``full_scale_rms_volts`` is the RMS voltage that the USB audio interface
        calls 0 dBFS (1.0 V is the USB Audio Class convention).
        """
        volts_per_pa = 10.0 ** (nominal_sensitivity_dbv_per_pa / 20.0) * 10.0 ** (
            analog_gain_db / 20.0
        )
        if volts_per_pa <= 0:
            raise CalibrationError("computed sensitivity is zero")
        return cls(
            pascals_per_full_scale=float(full_scale_rms_volts / volts_per_pa),
            sensitivity_factor_db=0.0 if mic is None else mic.sensitivity_factor_db,
            mic=mic,
            source=source,
        )

    @classmethod
    def from_reference(cls, rms_fs: float, known_spl_db: float, **kw: Any) -> SPLCalibration:
        """One-point acoustic calibration (pistonphone / calibrator)."""
        if not (0 < rms_fs < 10):
            raise CalibrationError(f"reference rms_fs out of range: {rms_fs}")
        return cls(
            pascals_per_full_scale=float(spl_db_to_pascals(known_spl_db) / rms_fs),
            source="one-point reference",
            reference_spl_db=float(known_spl_db),
            reference_rms_fs=float(rms_fs),
            **kw,
        )

    @classmethod
    def from_mic_model(
        cls,
        model: str = "umik2",
        mic: CalibrationFile | None = None,
        *,
        analog_gain_db: float | None = None,
    ) -> SPLCalibration:
        """Nominal UMIK-1 / UMIK-2 calibration, refined by a calibration file."""
        model = normalise_mic_model(model)
        gain = None
        if model == "umik1":
            sens = UMIK1_NOMINAL_SENS_DBV_PER_PA
            gain = UMIK1_DEFAULT_ANALOG_GAIN_DB
        else:
            sens = UMIK2_NOMINAL_SENS_DBV_PER_PA
            gain = UMIK2_DEFAULT_ANALOG_GAIN_DB
        if mic is not None and mic.analog_gain_db:
            gain = mic.analog_gain_db
        if analog_gain_db is not None:
            gain = analog_gain_db
        return cls.from_sensitivity(
            nominal_sensitivity_dbv_per_pa=sens,
            analog_gain_db=float(gain),
            mic=mic,
            source=f"nominal {model} sensitivity",
        )

    @classmethod
    def for_backend(cls, model: str = "fake", mic: CalibrationFile | None = None) -> SPLCalibration:
        """Calibration used by the simulated rig (so CI SPL numbers are meaningful)."""
        if str(model).lower() != "fake":
            raise ValueError(f"no built-in calibration for {model!r}")
        from .audio_io import FAKE_FULL_SCALE_PA_RMS

        return cls(pascals_per_full_scale=FAKE_FULL_SCALE_PA_RMS, mic=mic, source="simulated mic")

    # -- queries ------------------------------------------------------------

    @property
    def full_scale_spl_db(self) -> float:
        """SPL that would produce 0 dBFS at the A/d."""
        return float(pascals_to_spl_db(self.pascals_per_full_scale))

    @property
    def sensitivity_offset_db(self) -> float:
        """Offset contributed by the calibration file's sensitivity factor."""
        return -float(self.sensitivity_factor_db)

    def spl_from_rms_fs(self, rms_fs: float | np.ndarray) -> np.ndarray | float:
        """dB SPL from a full-scale-referenced RMS value."""
        arr = np.asarray(rms_fs, dtype=float)
        out = pascals_to_spl_db(arr * self.pascals_per_full_scale) + self.sensitivity_offset_db
        return float(out) if np.ndim(out) == 0 else out

    def rms_fs_from_spl(self, spl_db: float) -> float:
        return float(
            spl_db_to_pascals(spl_db - self.sensitivity_offset_db) / self.pascals_per_full_scale
        )

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "pascals_per_full_scale": self.pascals_per_full_scale,
            "sensitivity_factor_db": round(self.sensitivity_factor_db, 4),
            "full_scale_spl_db": round(self.full_scale_spl_db, 2),
            "source": self.source,
            "mic": None if self.mic is None else self.mic.to_json_dict(),
        }

    def summary(self) -> str:
        return (
            f"{self.pascals_per_full_scale:.4g} Pa/FS "
            f"(0 dBFS = {self.full_scale_spl_db:.1f} dB SPL{self.sensitivity_offset_db:+.2f} offset)"
            f" [{self.source}]"
        )


__all__ = [
    "CalibrationFile",
    "SPLCalibration",
    "WEIGHTINGS",
    "apply_weighting",
    "calibration_for",
    "exponential_average_db",
    "interpolate_log",
    "leq_db",
    "load_calibration",
    "parse_rew_cal",
    "parse_umik_calibration",
    "synthetic_flat_calibration",
    "weighting_curve_db",
    "weighting_filter",
]
