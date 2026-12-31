"""Shared numeric and I/O helpers.

Kept deliberately small: everything here is used by at least two of the
acquisition modules (sweep generation, capture, deconvolution, transfer
functions, SPL, session bookkeeping).

:func:`utc_now` is also the package's only clock seam (``mini-hv3.6``): every module that
wants "now" reads it through here, so a test can freeze the whole of ``minirew`` by
replacing two bindings in this module and the ones imported from it - which is what makes
run ids, manifests and report goldens byte-comparable between two runs of CI.
"""

from __future__ import annotations

import dataclasses
import json
import math
import os
import re
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, overload

import numpy as np
from scipy.fft import next_fast_len

# ---------------------------------------------------------------------------------
# Acoustic / level constants
# ---------------------------------------------------------------------------------

#: 0 dB SPL reference pressure, in pascals.
REF_PA = 20e-6
#: Speed of sound in dry air at 20 degC, in m/s.
SOUND_SPEED_M_S = 343.0
#: Smallest value used inside ``log10`` to keep ``-inf`` out of the data model.
DB_FLOOR = -300.0


@overload
def db_to_lin(db: float) -> float: ...  # type: ignore[overload-overlap]
@overload
def db_to_lin(db: np.ndarray | Sequence[float]) -> np.ndarray: ...
def db_to_lin(db: float | np.ndarray | Sequence[float]) -> float | np.ndarray:
    """Convert a *field* quantity in dB to linear amplitude (scalar in, scalar out)."""
    return np.power(10.0, np.asarray(db, dtype=float) / 20.0)


@overload
def lin_to_db(value: float, floor: float = ...) -> float: ...  # type: ignore[overload-overlap]
@overload
def lin_to_db(value: np.ndarray | Sequence[float], floor: float = ...) -> np.ndarray: ...
def lin_to_db(
    value: float | np.ndarray | Sequence[float], floor: float = DB_FLOOR
) -> float | np.ndarray:
    """Convert linear amplitude to dB, clamping zeros to ``floor`` (scalar in, scalar out)."""
    arr = np.asarray(value, dtype=float)
    out = 20.0 * np.log10(np.maximum(arr, 10.0 ** (floor / 20.0)))
    return float(out) if out.ndim == 0 else out


def rms(x: np.ndarray, axis: int | None = None) -> np.ndarray:
    """Root-mean-square, robust for empty slices."""
    arr = np.asarray(x, dtype=float)
    if arr.size == 0:
        return np.zeros(()) if axis is None else np.zeros(arr.shape[:axis] + arr.shape[axis + 1 :])
    return np.sqrt(np.mean(np.square(arr), axis=axis))


def rms_dbfs(x: np.ndarray, axis: int | None = None) -> np.ndarray:
    """RMS level of a full-scale-referenced signal, in dBFS."""
    return lin_to_db(rms(x, axis=axis))


def peak_dbfs(x: np.ndarray, axis: int | None = None) -> np.ndarray:
    """Peak (0 dBFS = full scale) level of a signal, in dBFS."""
    return lin_to_db(np.max(np.abs(np.asarray(x, dtype=float)), axis=axis))


def energy_mean_db(values: Sequence[float] | np.ndarray) -> float:
    """Energy (power) average of dB values, e.g. several SPL readings."""
    arr = np.asarray(values, dtype=float)
    if arr.size == 0:
        raise ValueError("energy_mean_db() needs at least one value")
    return float(10.0 * math.log10(float(np.mean(np.power(10.0, arr / 10.0)))))


@overload
def pascals_to_spl_db(pa: float) -> float: ...  # type: ignore[overload-overlap]
@overload
def pascals_to_spl_db(pa: np.ndarray | Sequence[float]) -> np.ndarray: ...
def pascals_to_spl_db(pa: float | np.ndarray | Sequence[float]) -> float | np.ndarray:
    """Sound pressure level in dB re 20 uPa (scalar in, scalar out)."""
    arr = np.asarray(pa, dtype=float)
    out = 20.0 * np.log10(np.maximum(np.abs(arr), 1e-30) / REF_PA)
    return float(out) if out.ndim == 0 else out


def spl_db_to_pascals(db: float) -> float:
    """RMS pressure in pascals for a sound pressure level in dB re 20 uPa."""
    return float(REF_PA * 10.0 ** (db / 20.0))


# ---------------------------------------------------------------------------------
# Time / frequency helpers
# ---------------------------------------------------------------------------------


def delay_ms_for_distance(meters: float) -> float:
    """Propagation delay in milliseconds for a path of ``meters``."""
    return 1000.0 * meters / SOUND_SPEED_M_S


def distance_for_delay(ms: float) -> float:
    """Path length in meters travelled in ``ms``."""
    return SOUND_SPEED_M_S * ms / 1000.0


def samples_to_seconds(samples: float, samplerate: int) -> float:
    return float(samples) / float(samplerate)


def seconds_to_samples(seconds: float, samplerate: int) -> int:
    return int(round(float(seconds) * samplerate))


def fft_len(n: int) -> int:
    """Next FFT-friendly transform length >= ``n``."""
    return int(next_fast_len(int(n)))


def ensure_2d(x: np.ndarray | None, channels: int) -> np.ndarray:
    """Return ``x`` as ``(samples, channels)``, broadcasting ``None`` to silence."""
    if x is None:
        return np.zeros((0, channels), dtype=float)
    arr = np.asarray(x, dtype=float)
    if arr.ndim == 1:
        arr = arr[:, None]
    if arr.ndim != 2:
        raise ValueError(f"expected a 1-D or 2-D array, got shape {arr.shape}")
    if arr.shape[1] < channels:
        arr = np.pad(arr, ((0, 0), (0, channels - arr.shape[1])))
    elif arr.shape[1] > channels:
        arr = arr[:, :channels]
    return arr


def fit_linear(x: np.ndarray, y: np.ndarray) -> tuple[float, float]:
    """Least-squares line fit returning ``(slope, intercept)``."""
    x = np.asarray(x, dtype=float)
    y = np.asarray(y, dtype=float)
    if x.size < 2:
        return 0.0, float(y[0]) if y.size else 0.0
    slope, intercept = np.polyfit(x, y, 1)
    return float(slope), float(intercept)


def parabolic_vertex(left: float, center: float, right: float) -> float:
    """Sub-sample offset of the vertex of a parabola through three samples.

    ``left/center/right`` are samples around a peak; the return value is added to
    the integer peak index.  Result is clamped to +/-1 sample.
    """
    denom = left - 2.0 * center + right
    if abs(denom) < 1e-30:
        return 0.0
    return float(np.clip(0.5 * (left - right) / denom, -1.0, 1.0))


def octave_bands(fmin: float, fmax: float, fraction: float) -> np.ndarray:
    """Centre frequencies of ``fraction``-octave bands covering ``[fmin, fmax]``."""
    if fmin <= 0 or fmax <= fmin:
        raise ValueError(f"invalid band {fmin}..{fmax}")
    step = 1.0 / float(fraction)
    n = int(math.floor(math.log2(fmax / fmin) / step)) + 1
    return fmin * 2.0 ** (step * np.arange(n))


def logspace_freqs(fmin: float, fmax: float, points_per_octave: float) -> np.ndarray:
    """Log-spaced frequency grid, at least ``points_per_octave`` points/octave."""
    n = max(2, int(math.ceil(points_per_octave * math.log2(fmax / fmin))) + 1)
    return np.geomspace(fmin, fmax, n)


# ---------------------------------------------------------------------------------
# JSON / filesystem helpers
# ---------------------------------------------------------------------------------


def json_default(obj: Any) -> Any:
    """``json.dump(default=...)`` that understands numpy, paths and dataclasses."""
    if isinstance(obj, np.ndarray):
        return obj.tolist()
    if isinstance(obj, (np.floating, float)):
        val = float(obj)
        return val if math.isfinite(val) else None
    if isinstance(obj, (np.integer, int)):
        return int(obj)
    if isinstance(obj, np.bool_):
        return bool(obj)
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, datetime):
        return obj.isoformat(timespec="seconds")
    if hasattr(obj, "to_json_dict"):
        return obj.to_json_dict()
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return dataclasses.asdict(obj)
    return str(obj)


def dumps(obj: Any, indent: int | None = None) -> str:
    return json.dumps(obj, default=json_default, indent=indent, sort_keys=False)


def write_json(path: Path | str, payload: Any, indent: int | None = 2) -> Path:
    """Atomically write ``payload`` as JSON (temp file + rename)."""
    return atomic_write(path, (dumps(payload, indent) + "\n").encode("utf-8"))


def read_json(path: Path | str) -> Any:
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def atomic_write(path: Path | str, data: bytes) -> Path:
    """Write bytes through a temp file in the destination dir, then rename."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.tmp{os.getpid()}")
    tmp.write_bytes(data)
    os.replace(tmp, target)
    return target


def utc_now() -> datetime:
    """The instant, in UTC.  The one place ``minirew`` asks a clock what time it is.

    Anything that stamps a file, names a run or fills a ``generated_at`` goes through this
    function (or :func:`iso_now`, which calls it) so the frozen-clock fixture in
    ``tests/conftest.py`` can stop time; a bare ``datetime.now()`` in the package is a bug,
    and ``tests/test_determinism.py`` says so.
    """
    return datetime.now(UTC)


def iso_now() -> str:
    """UTC now as ISO-8601 with second resolution: the stamp every document carries."""
    return utc_now().isoformat(timespec="seconds")


_SLUG_RE = re.compile(r"[^a-zA-Z0-9_.-]+")


def slug(text: str, *, maxlen: int = 48) -> str:
    """Filesystem-safe token from arbitrary text (channel and position names)."""
    out = _SLUG_RE.sub("-", str(text)).strip("-").lower()
    return (out or "x")[:maxlen]


#: Characters an id (profile, plan, preset, run) may use.  Everything else is refused
#: before it becomes a filename, which is also what keeps ``..``, ``/`` and ``\`` out of a
#: store.  Both doors into the store - the CLI and :mod:`minirew.server.store` - check this
#: one rule, because a name that parses in one and not the other is a name nobody can use.
SAFE_NAME_CHARS = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-"
#: The one sentence every refusal of a bad id quotes.
SAFE_NAME_RULE = "letters, digits, dot, dash or underscore, and must not start with a dot"


def is_safe_name(text: Any, *, maxlen: int = 64) -> bool:
    """Whether ``text`` is a usable id: non-empty, bounded, and only :data:`SAFE_NAME_CHARS`."""
    value = str(text).strip()
    if not value or len(value) > maxlen or value.startswith("."):
        return False
    return not value.strip(SAFE_NAME_CHARS)


def unique(values: Iterable[str]) -> list[str]:
    """Order-preserving de-duplication."""
    seen: set[str] = set()
    out: list[str] = []
    for value in values:
        if value not in seen:
            seen.add(value)
            out.append(value)
    return out


# ---------------------------------------------------------------------------------
# CLI table rendering (kept here so scripts and the CLI share one implementation)
# ---------------------------------------------------------------------------------


def format_table(
    headers: Sequence[str], rows: Iterable[Sequence[Any]], align: str | None = None, sep: str = "  "
) -> str:
    """Render a fixed-width text table.  ``align`` is a string of ``<``, ``^``, ``>``."""
    rows = [["" if v is None else str(v) for v in row] for row in rows]
    if not rows:
        return sep.join(str(h) for h in headers)
    widths = [max(len(str(h)), max(len(r[i]) for r in rows)) for i, h in enumerate(headers)]
    pattern = align or "<" * len(headers)

    def line(cells: Sequence[str]) -> str:
        out = []
        for i, cell in enumerate(cells):
            mark = pattern[i] if i < len(pattern) else "<"
            out.append(format(cell, f"{mark}{widths[i]}"))
        return sep.join(out)

    lines = [line([str(h) for h in headers]), line(["-" * w for w in widths])]
    lines.extend(line(r) for r in rows)
    return "\n".join(lines)


@dataclass(frozen=True)
class Duration:
    """Wall-clock helper used by progress reporting and benchmarks."""

    started: float
    label: str = ""

    @classmethod
    def start(cls, label: str = "") -> Duration:
        return cls(started=_monotonic(), label=label)

    @property
    def seconds(self) -> float:
        return _monotonic() - self.started

    def __str__(self) -> str:
        return f"{self.label}{self.seconds:.3f}s" if self.label else f"{self.seconds:.3f}s"


def _monotonic() -> float:
    return time.monotonic()


def as_mapping(obj: Any) -> dict[str, Any]:
    """Best-effort mapping view of a dataclass / dict-like object."""
    if isinstance(obj, Mapping):
        return dict(obj)
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return dataclasses.asdict(obj)
    raise TypeError(f"cannot convert {type(obj).__name__} to a mapping")


__all__ = [
    "DB_FLOOR",
    "REF_PA",
    "SOUND_SPEED_M_S",
    "Duration",
    "as_mapping",
    "atomic_write",
    "db_to_lin",
    "delay_ms_for_distance",
    "distance_for_delay",
    "dumps",
    "energy_mean_db",
    "ensure_2d",
    "fft_len",
    "fit_linear",
    "format_table",
    "iso_now",
    "json_default",
    "lin_to_db",
    "logspace_freqs",
    "octave_bands",
    "parabolic_vertex",
    "pascals_to_spl_db",
    "peak_dbfs",
    "read_json",
    "rms",
    "rms_dbfs",
    "rms_to_dbfs",
    "samples_to_seconds",
    "seconds_to_samples",
    "slug",
    "spl_db_to_pascals",
    "unique",
    "utc_now",
    "write_json",
]

rms_to_dbfs = rms_dbfs
