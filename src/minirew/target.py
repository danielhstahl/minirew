"""Target curves: what the optimiser aims at, per channel class.

A *target* is a magnitude-only curve in dB that a measured response is asked to follow.
Four things live here, and each one exists because the optimizer needs it:

1. **Loading** (:func:`load_target_curve`) - the files REW/MSO actually write.  The
   vendored user curve ``tests/fixtures/target/harman_target_curve.txt`` is the reference
   example; its contract is three whitespace-separated columns with a ``#`` header::

       # Freq(Hz) Magnitude(dB) Phase(degrees)
       20 5.99147 -5.55119
       ...

   A file whose columns are not the documented ones is refused with a message naming the
   documented columns (``TargetCurveError``) rather than interpolated into nonsense.  The
   **phase column is read and then dropped** by default: this is a magnitude-only
   optimizer, and keeping a phase that was never measured would invite the fitter to chase
   it.  ``keep_phase=True`` stores it as metadata for a later ticket that wants it.

2. **Shaping** (:class:`Shaping`) - the parametric variants on top of any curve: a bass
   shelf (level, corner, skirt slope), a presence bump (level, centre, width) and a
   wideband tilt (dB per octave around a reference frequency).  The library default is
   the shape the user's own notes describe - a Harman house curve with **+6 dB of bass
   lift** (``REW/README.md`` in the vendored rig: *"I use the Harman curve (which boosts
   bass by 6db)"*), and :func:`harman_target` reproduces the vendored MSO file to within
   a tenth of a dB over the band that file covers.

3. **Per channel class** (:class:`TargetSet`, :class:`TargetAssignment`) - satellites and
   subwoofers do not aim at the same thing.  Bass management sends everything under the
   crossover to the subs, so a satellite's target is the curve *above* the crossover (the
   bass lift is not its job and a filter cannot fix what the driver is high-passed around)
   while a sub's target is the curve *below* it, which is exactly where the lift lives.  A
   channel that carries the LFE (a sub in a 5.x layout, or the mains of a 2.0 rig run
   "Large") additionally records :attr:`TargetAssignment.lfe_offset_db`: the LFE arrives
   10 dB above bass-managed content, which is a headroom fact, not a shape, so it is
   exposed through :meth:`TargetAssignment.lfe_level_db` and deliberately *not* folded
   into the curve the PEQ fitter minimises against.

   Every curve is interpolated onto the caller's grid: :meth:`TargetCurve.evaluate` takes
   the measurement grid and returns dB on it, :meth:`TargetCurve.on_grid` (and
   :meth:`TargetSet.gridded`) return curves *whose grid is* the measurement grid.

4. **Reference-level normalization** (:func:`offset_by_reference_level`) - the measured
   level minus the target level, reduced to the one number a channel trim moves by, plus
   the normalized curve that is left over.  That is REW's "offset by reference level":
   ``measured dB SPL - target dB SPL``, averaged over the band, so the trim is settled
   before the PEQ fitter is asked to spend filters on a level error.

Curves, sets and assignments are serializable (``to_json_dict``/``write_json`` plus a
:attr:`TargetCurve.fingerprint`), so a run directory can record the exact target it
optimized against and a later report can prove which curve produced which filter set.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from typing import Any, NoReturn

import numpy as np
from scipy.special import expit

from .calibration import interpolate_log
from .errors import TargetCurveError
from .util import format_table, logspace_freqs

__all__ = [
    "COLUMN_DOC",
    "CURVE_PRESETS",
    "DEFAULT_CROSSOVER_HZ",
    "HARMAN_BASS_LIFT",
    "LFE_BAND_HZ",
    "LFE_OFFSET_DB",
    "TARGET_SCHEMA",
    "ChannelClass",
    "ReferenceOffset",
    "Shaping",
    "TargetAssignment",
    "TargetCurve",
    "TargetSet",
    "bass_shelf_db",
    "curve_preset",
    "flat_target",
    "harman_target",
    "load_target_curve",
    "offset_by_reference_level",
    "parse_target_curve",
    "presence_bell_db",
    "wideband_tilt_db",
]

#: Schema tag stored with every serialized curve/set/assignment, so a run directory can
#: say which revision of this module wrote the file it is reading back.
TARGET_SCHEMA = "minirew.target.v1"
#: Default satellite/sub crossover.  100 Hz is what the vendored Flex HT preset uses for
#: every satellite (``tests/fixtures/expected.json``: ``expected.crossover.satellites_hz``).
DEFAULT_CROSSOVER_HZ = 100.0
#: The LFE channel is re-embedded 10 dB above bass-managed content by the decoder
#: (``tests/fixtures/expected.json``: ``expected.mso.lfe_compensation_db``).
LFE_OFFSET_DB = 10.0
#: The band Dolby defines the LFE channel to occupy (20-120 Hz).
LFE_BAND_HZ = (20.0, 120.0)
#: What a curve file's columns have to be, quoted in every rejection message.
COLUMN_DOC = '"# Freq(Hz) Magnitude(dB) [Phase(degrees)]"'
#: Grid :func:`harman_target` and :func:`flat_target` are sampled on when the caller does
#: not hand them a measurement grid: 12 points per octave is smooth enough to draw a shelf
#: and small enough to sit in a run manifest without swamping it.
DEFAULT_GRID_HZ = tuple(float(v) for v in logspace_freqs(20.0, 20_000.0, 12.0))
#: A "frequency" column above this is not hertz (radians/s, or the wrong column entirely).
MAX_PLAUSIBLE_HZ = 100_000.0


def _grid(freqs: Sequence[float] | np.ndarray) -> np.ndarray:
    """Query frequencies as a float vector, floored so ``log2`` cannot see zero."""
    values = np.asarray(freqs, dtype=float).reshape(-1)
    if values.size == 0:
        raise TargetCurveError("empty frequency grid")
    return np.maximum(values, 1e-6)


# =================================================================================
# shaping: the parametric knobs
# =================================================================================


def bass_shelf_db(
    freqs: Sequence[float] | np.ndarray,
    gain_db: float,
    corner_hz: float = 105.0,
    slope_db_per_octave: float = 24.0,
) -> np.ndarray:
    """Low-shelf contribution, in dB: ``gain_db`` flat below ``corner_hz``.

    The shelf is a logistic in log-frequency, ``gain / (1 + (f/fc)**(s/6.02))`` (written
    as :func:`scipy.special.expit` so a steep skirt cannot overflow), which is smooth,
    monotone decreasing, and exactly ``gain_db/2`` at the corner.  The divisor is
    ``20*log10(2)``, so ``slope_db_per_octave`` *is* the asymptotic skirt slope: 12 is a
    first-order-looking shelf and 24 the steeper skirt a 4th-order shelf (or MSO's fitted
    one) actually has.
    """
    f = _grid(freqs)
    exponent = max(float(slope_db_per_octave), 1.0) / (20.0 * np.log10(2.0))
    return float(gain_db) * expit(-exponent * np.log(f / float(corner_hz)))


def presence_bell_db(
    freqs: Sequence[float] | np.ndarray,
    gain_db: float,
    centre_hz: float = 3_000.0,
    width_oct: float = 2.0,
) -> np.ndarray:
    """Presence bump: a Gaussian in log-frequency, ``gain_db`` high at ``centre_hz``.

    ``width_oct`` is the half-gain width in octaves, so the default 2-octave bump is at
    ``gain_db/2`` one octave either side of the centre.  A Gaussian-in-log-f is the shape
    a wide peaking filter makes, which is what a target curve describes - the target is
    not a filter, so nothing here needs a Q.
    """
    f = _grid(freqs)
    sigma_oct = max(float(width_oct), 1e-3) / (2.0 * np.sqrt(2.0 * np.log(2.0)))
    u = np.log2(f / float(centre_hz)) / sigma_oct
    return float(gain_db) * np.exp(-0.5 * u * u)


def wideband_tilt_db(
    freqs: Sequence[float] | np.ndarray,
    db_per_octave: float,
    reference_hz: float = 1_000.0,
) -> np.ndarray:
    """Wideband tilt: a straight line of ``db_per_octave`` through ``reference_hz``.

    Negative is "darker" (treble down), which is the knob most people reach for after the
    bass shelf is right.  Zero at the reference by construction, so a tilt never changes
    the level the channel was trimmed at.
    """
    f = _grid(freqs)
    return float(db_per_octave) * np.log2(f / float(reference_hz))


@dataclass(frozen=True)
class Shaping:
    """The parametric variants applied on top of a base curve.

    Every gain is a *delta in dB* and every default is neutral, so ``Shaping()`` composes
    nothing and a loaded file stays exactly as written.  The house default is
    :data:`HARMAN_BASS_LIFT`; each knob is monotone in its own gain (see the monotonicity
    tests), which is what makes a sweep of variants predictable.
    """

    #: Low-frequency shelf level, dB (positive = bass lift).
    bass_gain_db: float = 0.0
    #: Where that shelf is down half its level.
    bass_corner_hz: float = 105.0
    #: Asymptotic skirt slope of the shelf, dB per octave.
    bass_slope_db_per_octave: float = 24.0
    #: Presence bump level, dB.
    presence_gain_db: float = 0.0
    #: Presence bump centre frequency.
    presence_hz: float = 3_000.0
    #: Presence bump half-gain width, octaves.
    presence_width_oct: float = 2.0
    #: Wideband tilt, dB per octave around ``tilt_reference_hz``.
    tilt_db_per_octave: float = 0.0
    #: The frequency the tilt pivots on (normally the trim/reference frequency).
    tilt_reference_hz: float = 1_000.0

    def __post_init__(self) -> None:
        for name in self.__dataclass_fields__:
            value = getattr(self, name)
            try:
                number = float(value)
            except (TypeError, ValueError) as exc:
                raise TargetCurveError(f"Shaping.{name} is not a number: {value!r}") from exc
            object.__setattr__(self, name, number)
        for name in (
            "bass_corner_hz",
            "bass_slope_db_per_octave",
            "presence_hz",
            "presence_width_oct",
            "tilt_reference_hz",
        ):
            if not np.isfinite(getattr(self, name)) or getattr(self, name) <= 0.0:
                raise TargetCurveError(f"Shaping.{name} must be a positive number")
        for name in ("bass_gain_db", "presence_gain_db", "tilt_db_per_octave"):
            if not np.isfinite(getattr(self, name)):
                raise TargetCurveError(f"Shaping.{name} must be finite")
        if abs(self.bass_gain_db) > 48.0 or abs(self.presence_gain_db) > 24.0:
            raise TargetCurveError(
                "shaping gains above 48 dB (24 for the bump) are a typo, not a target"
            )
        if not 3.0 <= self.bass_slope_db_per_octave <= 96.0:
            raise TargetCurveError(
                f"bass_slope_db_per_octave must be 3-96, got {self.bass_slope_db_per_octave:g}"
            )
        if not 0.05 <= self.presence_width_oct <= 12.0:
            raise TargetCurveError(
                f"presence_width_oct must be 0.05-12 octaves, got {self.presence_width_oct:g}"
            )
        if abs(self.tilt_db_per_octave) > 12.0:
            raise TargetCurveError(
                f"tilt_db_per_octave must be +/-12 dB/oct, got {self.tilt_db_per_octave:g}"
            )

    # -- the two shapes worth naming -----------------------------------------

    @classmethod
    def neutral(cls) -> Shaping:
        """Nothing at all: the base curve, unchanged."""
        return cls()

    @classmethod
    def harman_bass_lift(cls) -> Shaping:
        """The user's house shaping: +6 dB of bass, flat above ~400 Hz."""
        return replace(cls.neutral(), bass_gain_db=6.0)

    @property
    def is_neutral(self) -> bool:
        """True when no term can move the base curve."""
        return not (self.bass_gain_db or self.presence_gain_db or self.tilt_db_per_octave)

    def apply(self, freqs: Sequence[float] | np.ndarray) -> np.ndarray:
        """Total shaping at ``freqs``, in dB (the three terms added)."""
        f = _grid(freqs)
        out = np.zeros(f.shape, dtype=float)
        if self.bass_gain_db:
            out += bass_shelf_db(
                f, self.bass_gain_db, self.bass_corner_hz, self.bass_slope_db_per_octave
            )
        if self.presence_gain_db:
            out += presence_bell_db(
                f, self.presence_gain_db, self.presence_hz, self.presence_width_oct
            )
        if self.tilt_db_per_octave:
            out += wideband_tilt_db(f, self.tilt_db_per_octave, self.tilt_reference_hz)
        return out

    def with_(self, **changes: float) -> Shaping:
        """A copy with ``changes`` applied (``shape.with_(bass_gain_db=9.0)``)."""
        return replace(self, **changes)  # type: ignore[arg-type]

    def to_json_dict(self) -> dict[str, Any]:
        return {name: float(getattr(self, name)) for name in self.__dataclass_fields__}

    @classmethod
    def from_json_dict(cls, data: Mapping[str, Any]) -> Shaping:
        known = set(cls.__dataclass_fields__)
        unknown = sorted(set(data) - known)
        if unknown:
            raise TargetCurveError(f"unknown shaping key(s): {', '.join(unknown)}")
        return cls(**{key: value for key, value in data.items() if key in known})

    def describe(self) -> str:
        """One-line human description (used in reports and ``summary``)."""
        parts: list[str] = []
        if self.bass_gain_db:
            parts.append(
                f"bass {self.bass_gain_db:+g} dB below {self.bass_corner_hz:g} Hz"
                f" ({self.bass_slope_db_per_octave:g} dB/oct)"
            )
        if self.presence_gain_db:
            parts.append(
                f"presence {self.presence_gain_db:+g} dB at {self.presence_hz:g} Hz"
                f" ({self.presence_width_oct:g} oct)"
            )
        if self.tilt_db_per_octave:
            parts.append(
                f"tilt {self.tilt_db_per_octave:+g} dB/oct about {self.tilt_reference_hz:g} Hz"
            )
        return ", ".join(parts) if parts else "neutral"


#: The shipped house shaping: the Harman house-curve bass lift the user's notes describe.
HARMAN_BASS_LIFT = Shaping.harman_bass_lift()


# =================================================================================
# the curve itself
# =================================================================================


@dataclass
class TargetCurve:
    """One target: a frequency grid, the level to aim at on it, and where it came from.

    Levels are relative dB (the curve's own reference, normally "flat at 1 kHz"), so a
    curve carries no absolute SPL; the channel trim supplies the level and
    :func:`offset_by_reference_level` is where the two meet.

    ``shaping`` records the :class:`Shaping` already folded into ``magnitude_db``.  It is
    provenance, not a second computation: :meth:`evaluate` never applies it again.
    """

    freqs: np.ndarray
    magnitude_db: np.ndarray
    name: str = "target"
    source: str = ""
    shaping: Shaping = field(default_factory=Shaping)
    #: Only set by a loader told to ``keep_phase``; magnitude-only paths ignore it.
    phase_deg: np.ndarray | None = None
    meta: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        freqs = np.asarray(self.freqs, dtype=float).reshape(-1)
        magnitude = np.asarray(self.magnitude_db, dtype=float).reshape(-1)
        if freqs.size != magnitude.size:
            raise TargetCurveError(
                f"{self.name}: {freqs.size} frequencies but {magnitude.size} levels"
            )
        if freqs.size < 2:
            raise TargetCurveError(f"{self.name}: a target curve needs at least two points")
        if not np.all(np.isfinite(freqs)) or not np.all(np.isfinite(magnitude)):
            raise TargetCurveError(f"{self.name}: frequencies and levels must all be finite")
        if np.any(freqs <= 0.0):
            bad = float(freqs[np.argmax(freqs <= 0.0)])
            raise TargetCurveError(f"{self.name}: frequency must be > 0 Hz (got {bad:g} Hz)")
        if np.any(freqs > MAX_PLAUSIBLE_HZ):
            raise TargetCurveError(
                f"{self.name}: {float(freqs.max()):g} Hz is not a plausible frequency in hertz"
            )
        order = np.argsort(freqs, kind="stable")
        freqs, magnitude = freqs[order], magnitude[order]
        if np.any(np.diff(freqs) <= 0.0):
            bad = float(freqs[np.argmax(np.diff(freqs) <= 0.0)])
            raise TargetCurveError(f"{self.name}: duplicate frequency {bad:g} Hz")
        self.freqs = freqs
        self.magnitude_db = magnitude
        if self.phase_deg is not None:
            phase = np.asarray(self.phase_deg, dtype=float).reshape(-1)
            if phase.size != freqs.size:
                raise TargetCurveError(
                    f"{self.name}: phase has {phase.size} points, expected {freqs.size}"
                )
            self.phase_deg = phase[order]

    def __len__(self) -> int:
        return int(self.freqs.size)

    def __eq__(self, other: object) -> bool:
        """Same curve: same grid, same levels, same provenance (numpy-safe)."""
        if not isinstance(other, TargetCurve):
            return NotImplemented
        return (
            np.array_equal(self.freqs, other.freqs)
            and np.array_equal(self.magnitude_db, other.magnitude_db)
            and self.name == other.name
            and self.source == other.source
            and self.shaping == other.shaping
            and (self.phase_deg is None) == (other.phase_deg is None)
            and (
                self.phase_deg is None
                or other.phase_deg is None
                or np.array_equal(self.phase_deg, other.phase_deg)
            )
            and self.meta == other.meta
        )

    # an array bag is not a dict key, and equal curves would not hash equal
    __hash__ = None  # type: ignore[assignment]

    # -- reading it -----------------------------------------------------------

    @property
    def band_hz(self) -> tuple[float, float]:
        """Lowest and highest frequency the curve defines."""
        return float(self.freqs[0]), float(self.freqs[-1])

    @property
    def range_db(self) -> tuple[float, float]:
        """Quietest and loudest level on the curve."""
        return float(self.magnitude_db.min()), float(self.magnitude_db.max())

    def evaluate(self, freqs: Sequence[float] | np.ndarray) -> np.ndarray:
        """Target level, in dB, on ``freqs`` (log-frequency interpolation, edges held).

        Holding the end points is the right extrapolation for a target: a curve that ends
        flat at 400 Hz (the vendored MSO file) means "stay flat above 400 Hz", not "drop
        to zero".
        """
        return interpolate_log(_grid(freqs), self.freqs, self.magnitude_db, extrapolate="edge")

    def gain_at(self, freq_hz: float) -> float:
        """Target level at one frequency."""
        return float(self.evaluate([float(freq_hz)])[0])

    def in_band(self, freqs: Sequence[float] | np.ndarray) -> np.ndarray:
        """Boolean mask of the ``freqs`` the curve actually defines (no extrapolation)."""
        f = _grid(freqs)
        lo, hi = self.band_hz
        return (f >= lo) & (f <= hi)

    # -- transforms ----------------------------------------------------------

    def on_grid(
        self, freqs: Sequence[float] | np.ndarray, *, name: str | None = None
    ) -> TargetCurve:
        """A copy whose grid *is* ``freqs`` - the measurement grid of the run."""
        grid = np.asarray(freqs, dtype=float).reshape(-1)
        return TargetCurve(
            freqs=grid,
            magnitude_db=self.evaluate(grid),
            name=name or self.name,
            source=self.source,
            shaping=self.shaping,
            meta={**self.meta, "resampled_from_hz": list(self.band_hz), "points": int(grid.size)},
        )

    def extended_to(self, fmin: float, fmax: float) -> TargetCurve:
        """The curve widened to cover ``[fmin, fmax]`` by holding its end values.

        The vendored MSO file stops at 400 Hz; a measurement runs to 20 kHz.  Extending
        says explicitly in the curve "flat to the top", instead of leaving it to whatever
        extrapolation a caller happens to use.
        """
        lo, hi = self.band_hz
        extra = [value for value in (float(fmin), float(fmax)) if not lo <= value <= hi]
        if not extra:
            return self
        grid = np.unique(np.concatenate([self.freqs, np.asarray(extra, dtype=float)]))
        return TargetCurve(
            freqs=grid,
            magnitude_db=self.evaluate(grid),
            name=self.name,
            source=self.source,
            shaping=self.shaping,
            meta={**self.meta, "extended_to_hz": [float(fmin), float(fmax)]},
        )

    def restricted_to(
        self, band_hz: tuple[float, float], *, name: str | None = None
    ) -> TargetCurve:
        """The curve clipped to ``band_hz``, with the band edges themselves as endpoints."""
        low, high = float(band_hz[0]), float(band_hz[1])
        if not 0.0 < low < high:
            raise TargetCurveError(f"band_hz must satisfy 0 < low < high, got {band_hz}")
        inside = (self.freqs > low) & (self.freqs < high)
        grid = np.concatenate([[low], self.freqs[inside], [high]])
        return TargetCurve(
            freqs=grid,
            magnitude_db=self.evaluate(grid),
            name=name or self.name,
            source=self.source,
            shaping=self.shaping,
            meta={**self.meta, "band_hz": [low, high], "band_source": self.name},
        )

    def smoothed(self, fraction: str | int | None = "1/6") -> TargetCurve:
        """Fractional-octave smoothed copy (``None``/``"none"`` returns a clone)."""
        from .transfer import normalize_smoothing, smooth_fractional_octave

        n = normalize_smoothing(fraction)
        if n is None or self.freqs.size < 3:
            return replace(self, meta={**self.meta, "smoothing": None})
        return TargetCurve(
            freqs=self.freqs.copy(),
            magnitude_db=smooth_fractional_octave(self.freqs, self.magnitude_db, n),
            name=self.name,
            source=self.source,
            shaping=self.shaping,
            meta={**self.meta, "smoothing": f"1/{n}"},
        )

    def to_transfer(self):  # noqa: ANN201 - TransferFunction, imported lazily (no cycle)
        """A :class:`~minirew.transfer.TransferFunction` for plotting and REW-text export."""
        from .transfer import TransferFunction

        return TransferFunction(
            freqs=self.freqs.copy(),
            magnitude_db=self.magnitude_db.copy(),
            phase_deg=None if self.phase_deg is None else self.phase_deg.copy(),
            meta={"kind": "target", "name": self.name, "source": self.source, **self.meta},
        )

    # -- comparing a measurement to it ---------------------------------------

    def error_db(
        self,
        measured_db: Sequence[float] | np.ndarray,
        freqs: Sequence[float] | np.ndarray | None = None,
        *,
        band_hz: tuple[float, float] | None = None,
    ) -> np.ndarray:
        """``measured - target`` in dB on ``freqs`` (defaults to this curve's grid).

        With ``band_hz`` the error outside the band is reported as ``0.0`` - "nothing to
        fix here" - so a fitter can minimise the whole vector without inventing a filter
        for a region the crossover removes.
        """
        grid = self.freqs if freqs is None else np.asarray(freqs, dtype=float).reshape(-1)
        measured = np.asarray(measured_db, dtype=float).reshape(-1)
        if measured.size != grid.size:
            raise TargetCurveError(
                f"measured has {measured.size} points, expected {grid.size} to match the grid"
            )
        error = measured - self.evaluate(grid)
        if band_hz is not None:
            low, high = float(band_hz[0]), float(band_hz[1])
            error = np.where((grid >= low) & (grid <= high), error, 0.0)
        return error

    def offset_by_reference_level(
        self,
        measured_db: Sequence[float] | np.ndarray,
        freqs: Sequence[float] | np.ndarray,
        *,
        band_hz: tuple[float, float] | None = None,
        method: str = "mean",
    ) -> ReferenceOffset:
        """:func:`offset_by_reference_level` with this curve as the target."""
        return offset_by_reference_level(
            measured_db,
            freqs,
            target=self,
            band_hz=band_hz,
            method=method,
        )

    # -- serialization -------------------------------------------------------

    def to_json_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema": TARGET_SCHEMA,
            "kind": "curve",
            "name": self.name,
            "source": self.source,
            "freqs": self.freqs.tolist(),
            "magnitude_db": self.magnitude_db.tolist(),
            "shaping": self.shaping.to_json_dict(),
            "meta": dict(self.meta),
        }
        if self.phase_deg is not None:
            payload["phase_deg"] = self.phase_deg.tolist()
        return payload

    @classmethod
    def from_json_dict(cls, data: Mapping[str, Any]) -> TargetCurve:
        if not isinstance(data, Mapping):
            raise TargetCurveError(f"expected a JSON object, got {type(data).__name__}")
        schema = str(data.get("schema", ""))
        if schema and schema != TARGET_SCHEMA:
            raise TargetCurveError(f"written by another target schema: {schema!r}")
        shaping = data.get("shaping")
        return cls(
            freqs=_numbers(data, "freqs"),
            magnitude_db=_numbers(data, "magnitude_db"),
            name=str(data.get("name", "target")),
            source=str(data.get("source", "")),
            shaping=Shaping.neutral() if shaping is None else Shaping.from_json_dict(shaping),
            phase_deg=None if data.get("phase_deg") is None else _numbers(data, "phase_deg"),
            meta=dict(data.get("meta") or {}),
        )

    def to_json(self, *, indent: int | None = None) -> str:
        return json.dumps(self.to_json_dict(), indent=indent, sort_keys=True)

    def write_json(self, path: str | Path, *, indent: int | None = 2) -> Path:
        """Write the curve as JSON (atomic: temp file + rename)."""
        from .util import atomic_write

        return atomic_write(path, (self.to_json(indent=indent) + "\n").encode("utf-8"))

    @classmethod
    def read_json(cls, path: str | Path) -> TargetCurve:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        curve = cls.from_json_dict(data)
        return curve if curve.source else replace(curve, source=str(path))

    @property
    def fingerprint(self) -> str:
        """Short hash of the curve's grid and levels: two curves that aim the same way match."""
        digest = hashlib.sha256(
            json.dumps(
                {
                    "schema": TARGET_SCHEMA,
                    "name": self.name,
                    "freqs": [float(v) for v in self.freqs.tolist()],
                    "magnitude_db": [float(v) for v in self.magnitude_db.tolist()],
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        return digest[:16]

    def summary(self) -> str:
        lo, hi = self.band_hz
        floor, top = self.range_db
        return (
            f"{self.name}: {len(self)} points, {lo:g}-{hi:g} Hz, "
            f"{floor:+.2f}..{top:+.2f} dB, shaping {self.shaping.describe()}"
        )

    def table(self, *, every: int = 1, headers: Sequence[str] | None = None) -> str:
        """The curve as a text table (``minirew report``-style; ``every`` thins the rows)."""
        rows = [
            [f"{f:g}", f"{m:+.3f}"]
            for f, m in zip(self.freqs[::every], self.magnitude_db[::every], strict=True)
        ]
        return format_table(headers or ("Hz", "dB"), rows, align="<<")


def _numbers(data: Mapping[str, Any], key: str) -> np.ndarray:
    """One required numeric array of a stored curve payload."""
    value = data.get(key)
    if value is None:
        raise TargetCurveError(f"stored curve is missing {key!r}")
    try:
        return np.asarray(value, dtype=float).reshape(-1)
    except (TypeError, ValueError) as exc:
        raise TargetCurveError(f"stored curve {key!r} is not all numeric") from exc


# =================================================================================
# offset by reference level
# =================================================================================


#: How a difference curve is collapsed into one number.  ``mean`` is the arithmetic mean
#: of (measured - target); ``median`` is the same thing robust to a couple of huge room
#: modes the PEQ will fix instead of the trim.
OFFSET_METHODS = ("mean", "median")


@dataclass
class ReferenceOffset:
    """Measured level minus target level: one offset, the normalized curve, the residual.

    This is REW's "offset by reference level" arithmetic made explicit and recordable:
    :attr:`offset_db` is what a channel trim moves by, :attr:`curve_db` is the measurement
    after that trim (so it sits on the target on average), and :attr:`residual_db` is what
    is left for the PEQ fitter to spend filters on.
    """

    freqs: np.ndarray
    curve_db: np.ndarray
    residual_db: np.ndarray
    offset_db: float
    method: str = "mean"
    band_hz: tuple[float, float] | None = None
    target_name: str = "target"
    meta: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.freqs = np.asarray(self.freqs, dtype=float).reshape(-1)
        self.curve_db = np.asarray(self.curve_db, dtype=float).reshape(-1)
        self.residual_db = np.asarray(self.residual_db, dtype=float).reshape(-1)
        if not self.curve_db.size == self.residual_db.size == self.freqs.size:
            raise TargetCurveError("ReferenceOffset arrays must all be the same length")
        self.offset_db = float(self.offset_db)
        if self.band_hz is not None:
            low, high = float(self.band_hz[0]), float(self.band_hz[1])
            if not 0.0 < low < high:
                raise TargetCurveError(f"band_hz must satisfy 0 < low < high, got {self.band_hz}")
            self.band_hz = (low, high)

    def __len__(self) -> int:
        return int(self.freqs.size)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, ReferenceOffset):
            return NotImplemented
        return (
            np.array_equal(self.freqs, other.freqs)
            and np.array_equal(self.curve_db, other.curve_db)
            and np.array_equal(self.residual_db, other.residual_db)
            and self.offset_db == other.offset_db
            and self.method == other.method
            and self.band_hz == other.band_hz
            and self.target_name == other.target_name
        )

    __hash__ = None  # type: ignore[assignment]

    @property
    def mean_abs_residual_db(self) -> float:
        """Average size of what is left - the number to watch across an iteration."""
        return float(np.mean(np.abs(self.residual_db))) if self.residual_db.size else 0.0

    @property
    def max_abs_residual_db(self) -> float:
        """Worst single-band error left over."""
        return float(np.max(np.abs(self.residual_db))) if self.residual_db.size else 0.0

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "schema": TARGET_SCHEMA,
            "kind": "reference_offset",
            "target": self.target_name,
            "method": self.method,
            "offset_db": self.offset_db,
            "band_hz": None if self.band_hz is None else [self.band_hz[0], self.band_hz[1]],
            "freqs": self.freqs.tolist(),
            "curve_db": self.curve_db.tolist(),
            "residual_db": self.residual_db.tolist(),
            "mean_abs_residual_db": self.mean_abs_residual_db,
            "max_abs_residual_db": self.max_abs_residual_db,
            "meta": dict(self.meta),
        }

    @classmethod
    def from_json_dict(cls, data: Mapping[str, Any]) -> ReferenceOffset:
        if not isinstance(data, Mapping):
            raise TargetCurveError(f"expected a JSON object, got {type(data).__name__}")
        schema = str(data.get("schema", ""))
        if schema and schema != TARGET_SCHEMA:
            raise TargetCurveError(f"written by another target schema: {schema!r}")
        band = data.get("band_hz")
        return cls(
            freqs=_numbers(data, "freqs"),
            curve_db=_numbers(data, "curve_db"),
            residual_db=_numbers(data, "residual_db"),
            offset_db=float(data.get("offset_db", 0.0)),
            method=str(data.get("method", "mean")),
            band_hz=None if band is None else (float(band[0]), float(band[1])),
            target_name=str(data.get("target", "target")),
            meta=dict(data.get("meta") or {}),
        )

    def summary(self) -> str:
        band = "" if self.band_hz is None else f" over {self.band_hz[0]:g}-{self.band_hz[1]:g} Hz"
        return (
            f"{self.offset_db:+.2f} dB ({self.method}{band}) vs {self.target_name}; "
            f"residual mean {self.mean_abs_residual_db:.2f} dB, "
            f"max {self.max_abs_residual_db:.2f} dB"
        )


def offset_by_reference_level(
    measured_db: Sequence[float] | np.ndarray,
    freqs: Sequence[float] | np.ndarray,
    *,
    target: TargetCurve,
    band_hz: tuple[float, float] | None = None,
    method: str = "mean",
) -> ReferenceOffset:
    """Reduce "measured dB SPL minus target dB SPL" to the level offset the trim moves by.

    ``measured_db`` is the measured magnitude on ``freqs`` (dB SPL from
    :mod:`minirew.spl`, or relative dB - only the *difference* is used).  With
    ``band_hz``, out-of-band samples neither contribute to the offset nor appear in the
    residual, which is how a satellite's 30 dB bass-mode measurement stops dragging its
    trim down.  ``method`` is one of :data:`OFFSET_METHODS`.
    """
    grid = np.asarray(freqs, dtype=float).reshape(-1)
    measured = np.asarray(measured_db, dtype=float).reshape(-1)
    if measured.size != grid.size:
        raise TargetCurveError(
            f"measured has {measured.size} points, expected {grid.size} to match the grid"
        )
    if method not in OFFSET_METHODS:
        raise TargetCurveError(
            f"unknown method {method!r} (use one of {', '.join(OFFSET_METHODS)})"
        )
    if band_hz is None:
        inside = np.ones(grid.shape, dtype=bool)
        band = None
    else:
        low, high = float(band_hz[0]), float(band_hz[1])
        if not 0.0 < low < high:
            raise TargetCurveError(f"band_hz must satisfy 0 < low < high, got {band_hz}")
        inside = (grid >= low) & (grid <= high)
        band = (low, high)
    difference = measured - target.evaluate(grid)
    kept = difference[inside]
    if kept.size == 0:
        raise TargetCurveError(
            f"no measurement samples in band {band or (float(grid.min()), float(grid.max()))}"
        )
    offset = float(np.mean(kept)) if method == "mean" else float(np.median(kept))
    return ReferenceOffset(
        freqs=grid,
        curve_db=measured - offset,
        residual_db=np.where(inside, difference - offset, 0.0),
        offset_db=offset,
        method=method,
        band_hz=band,
        target_name=target.name,
    )


# =================================================================================
# per channel class
# =================================================================================


class ChannelClass(StrEnum):
    """What a channel *is*, as far as a target is concerned: satellite or subwoofer.

    ``str``-derived so a class is also the text a config file or a report uses, and
    :meth:`parse` accepts the vocabulary the rest of the repo already speaks
    (``rig.CHANNEL_KINDS`` is ``satellite``/``sub``/``full``, a config ``Speaker.role`` is
    ``satellite``/``sub``).
    """

    SATELLITE = "satellite"
    SUBWOOFER = "subwoofer"

    @classmethod
    def parse(cls, value: str | ChannelClass) -> ChannelClass:
        """The class a word means (``sub``, ``subwoofer``, ``satellite``, ``main``, ...)."""
        if isinstance(value, cls):
            return value
        text = str(value).strip().lower().replace(" ", "")
        if text in {"sub", "subwoofer", "sub-woofer", "woofer", "s", "lfe"}:
            return cls.SUBWOOFER
        if text in {
            "satellite",
            "sat",
            "main",
            "mains",
            "center",
            "centre",
            "full",
            "fullrange",
            "full-range",
        }:
            return cls.SATELLITE
        raise TargetCurveError(
            f"unknown channel class {value!r} (expected 'satellite' or 'subwoofer'; "
            f"'sub' and 'full' from a rig file are understood too)"
        )


def _describe_channel(channel: Any) -> tuple[str, str, bool | None]:
    """``(name, class word, carries_lfe or None)`` for a str, a mapping or a rig/config object.

    Duck-typed on purpose: ``rig.ChannelSpec`` carries ``kind``, ``config.Speaker`` carries
    ``role``, and a plan file is a plain dict.  ``minirew.target`` must not import either
    module (``config`` imports *it*), so the bridge is structural.
    """
    if isinstance(channel, str):
        return channel, ChannelClass.SATELLITE.value, None
    if isinstance(channel, Mapping):
        name = str(channel.get("name", ""))
        kind = channel.get("kind") or channel.get("role") or ChannelClass.SATELLITE.value
        carries = channel.get("carries_lfe")
    else:
        name = str(getattr(channel, "name", ""))
        kind = (
            getattr(channel, "kind", None)
            or getattr(channel, "role", None)
            or ChannelClass.SATELLITE.value
        )
        carries = getattr(channel, "carries_lfe", None)
    if not name:
        raise TargetCurveError(f"channel has no name: {channel!r}")
    return name, str(kind), None if carries is None else bool(carries)


@dataclass
class TargetAssignment:
    """The target one channel is measured against: curve + class + band + LFE role.

    This is the object a PEQ fit is run against, and the object worth recording: it names
    the curve, its fingerprint, the band the crossover leaves that channel with, and
    whether it carries LFE.
    """

    channel: str
    channel_class: ChannelClass
    curve: TargetCurve
    band_hz: tuple[float, float]
    carries_lfe: bool = False
    lfe_offset_db: float = LFE_OFFSET_DB
    lfe_band_hz: tuple[float, float] = LFE_BAND_HZ

    def __post_init__(self) -> None:
        self.channel_class = ChannelClass.parse(self.channel_class)
        low, high = float(self.band_hz[0]), float(self.band_hz[1])
        if not 0.0 < low < high:
            raise TargetCurveError(f"{self.channel}: band_hz must satisfy 0 < low < high")
        self.band_hz = (low, high)
        self.lfe_offset_db = float(self.lfe_offset_db)
        lo, hi = float(self.lfe_band_hz[0]), float(self.lfe_band_hz[1])
        if not 0.0 < lo < hi:
            raise TargetCurveError(f"{self.channel}: lfe_band_hz must satisfy 0 < low < high")
        self.lfe_band_hz = (lo, hi)

    def __len__(self) -> int:
        return len(self.curve)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, TargetAssignment):
            return NotImplemented
        return (
            self.channel == other.channel
            and self.channel_class is other.channel_class
            and self.curve == other.curve
            and self.band_hz == other.band_hz
            and self.carries_lfe == other.carries_lfe
            and self.lfe_offset_db == other.lfe_offset_db
            and self.lfe_band_hz == other.lfe_band_hz
        )

    __hash__ = None  # type: ignore[assignment]

    @property
    def fingerprint(self) -> str:
        return self.curve.fingerprint

    def evaluate(self, freqs: Sequence[float] | np.ndarray) -> np.ndarray:
        """The band-restricted target level at ``freqs``."""
        return self.curve.evaluate(freqs)

    def error_db(
        self,
        measured_db: Sequence[float] | np.ndarray,
        freqs: Sequence[float] | np.ndarray | None = None,
    ) -> np.ndarray:
        """``measured - target`` for this channel, zero outside its band."""
        return self.curve.error_db(measured_db, freqs, band_hz=self.band_hz)

    def offset_by_reference_level(
        self,
        measured_db: Sequence[float] | np.ndarray,
        freqs: Sequence[float] | np.ndarray,
        *,
        method: str = "mean",
    ) -> ReferenceOffset:
        """The trim this channel needs, measured against this channel's band."""
        return offset_by_reference_level(
            measured_db,
            freqs,
            target=self.curve,
            band_hz=self.band_hz,
            method=method,
        )

    def lfe_level_db(self, freqs: Sequence[float] | np.ndarray) -> np.ndarray:
        """What LFE content has to reach: the curve **+ ``lfe_offset_db``** in the LFE band.

        An LFE-carrying channel must be able to play the curve's shape 10 dB hotter when
        the decoder sends LFE instead of bass-managed content.  That is a level/headroom
        requirement, so it lives here and never in :attr:`curve` - folding +10 dB into the
        magnitude target would have the PEQ fitter equalize a slope that is not there.
        Raises for a channel that does not carry LFE.
        """
        if not self.carries_lfe:
            raise TargetCurveError(
                f"channel {self.channel} does not carry LFE; list it in lfe_channels to aim at LFE level"
            )
        grid = _grid(freqs)
        low, high = self.lfe_band_hz
        inside = (grid >= low) & (grid <= high)
        return self.curve.evaluate(grid) + np.where(inside, self.lfe_offset_db, 0.0)

    def on_grid(self, freqs: Sequence[float] | np.ndarray) -> TargetAssignment:
        """Copy with the curve resampled to a measurement grid."""
        return replace(self, curve=self.curve.on_grid(freqs))

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "schema": TARGET_SCHEMA,
            "kind": "assignment",
            "channel": self.channel,
            "channel_class": self.channel_class.value,
            "band_hz": [self.band_hz[0], self.band_hz[1]],
            "carries_lfe": self.carries_lfe,
            "lfe_offset_db": self.lfe_offset_db,
            "lfe_band_hz": [self.lfe_band_hz[0], self.lfe_band_hz[1]],
            "fingerprint": self.fingerprint,
            "curve": self.curve.to_json_dict(),
        }

    @classmethod
    def from_json_dict(cls, data: Mapping[str, Any]) -> TargetAssignment:
        if not isinstance(data, Mapping):
            raise TargetCurveError(f"expected a JSON object, got {type(data).__name__}")
        curve = data.get("curve")
        if not isinstance(curve, Mapping):
            raise TargetCurveError("stored assignment is missing its 'curve'")
        band = data.get("band_hz") or curve.get("band_hz")
        if band is None or len(band) != 2:
            raise TargetCurveError(
                f"stored assignment for {data.get('channel', '?')} does not say which band it aims at"
            )
        lfe_band = data.get("lfe_band_hz") or list(LFE_BAND_HZ)
        assignment = cls(
            channel=str(data.get("channel", "")),
            channel_class=ChannelClass.parse(str(data.get("channel_class", "satellite"))),
            curve=TargetCurve.from_json_dict(curve),
            band_hz=(float(band[0]), float(band[1])),
            carries_lfe=bool(data.get("carries_lfe", False)),
            lfe_offset_db=float(data.get("lfe_offset_db", LFE_OFFSET_DB)),
            lfe_band_hz=(float(lfe_band[0]), float(lfe_band[1])),
        )
        stored = data.get("fingerprint")
        if stored and str(stored) != assignment.fingerprint:
            raise TargetCurveError(
                f"stored curve for {assignment.channel} does not match its fingerprint "
                f"({stored} != {assignment.fingerprint}): the file was edited after it was written"
            )
        return assignment

    def write_json(self, path: str | Path, *, indent: int | None = 2) -> Path:
        from .util import atomic_write

        return atomic_write(
            path,
            (json.dumps(self.to_json_dict(), indent=indent, sort_keys=True) + "\n").encode("utf-8"),
        )

    def summary(self) -> str:
        lo, hi = self.band_hz
        lfe = "" if not self.carries_lfe else f", LFE {self.lfe_offset_db:+g} dB"
        return (
            f"{self.channel} [{self.channel_class.value}] {lo:g}-{hi:g} Hz "
            f"-> {self.curve.name}@{self.fingerprint}{lfe}"
        )


@dataclass
class TargetSet:
    """One curve, cut per channel class: what each kind of speaker is asked to play.

    Bass management is the whole idea: the crossover splits the curve between the classes,
    so the satellite target starts where the sub's stops and neither is asked for the
    other's octaves.  ``lfe_channels=None`` means "every subwoofer carries LFE" (the 5.x
    default); pass a list to say exactly which channels do.
    """

    curve: TargetCurve
    crossover_hz: float = DEFAULT_CROSSOVER_HZ
    lfe_offset_db: float = LFE_OFFSET_DB
    lfe_band_hz: tuple[float, float] = LFE_BAND_HZ
    #: Channel names that carry LFE; ``None`` = every subwoofer.
    lfe_channels: tuple[str, ...] | None = None
    name: str = "target-set"
    meta: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.crossover_hz = float(self.crossover_hz)
        if not 0.0 < self.crossover_hz <= MAX_PLAUSIBLE_HZ:
            raise TargetCurveError(
                f"crossover_hz must be a plausible frequency, got {self.crossover_hz}"
            )
        self.lfe_offset_db = float(self.lfe_offset_db)
        low, high = float(self.lfe_band_hz[0]), float(self.lfe_band_hz[1])
        if not 0.0 < low < high:
            raise TargetCurveError(
                f"lfe_band_hz must satisfy 0 < low < high, got {self.lfe_band_hz}"
            )
        self.lfe_band_hz = (low, high)
        if self.lfe_channels is not None:
            self.lfe_channels = tuple(str(name) for name in self.lfe_channels)

    # -- the two class bands -------------------------------------------------

    def band_for(self, channel_class: str | ChannelClass) -> tuple[float, float]:
        """The band a class is responsible for: subs under the crossover, sats above it.

        The crossover is clamped inside the curve's own band, so a curve that stops at
        400 Hz still yields two sane bands when someone asks for an 800 Hz crossover.
        """
        kind = ChannelClass.parse(channel_class)
        lo, hi = self.curve.band_hz
        cross = min(max(self.crossover_hz, lo), hi)
        if kind is ChannelClass.SUBWOOFER:
            return lo, cross
        return cross, hi

    def carries_lfe(self, channel: str, channel_class: str | ChannelClass) -> bool:
        """Whether a channel is expected to reproduce the LFE channel."""
        if self.lfe_channels is None:
            return ChannelClass.parse(channel_class) is ChannelClass.SUBWOOFER
        return str(channel) in self.lfe_channels

    # -- resolving one channel ----------------------------------------------

    def curve_for(
        self,
        channel_class: str | ChannelClass,
        *,
        carries_lfe: bool = False,
        band_hz: tuple[float, float] | None = None,
        name: str | None = None,
    ) -> TargetCurve:
        """The curve one class is measured against, clipped to that class's band."""
        kind = ChannelClass.parse(channel_class)
        band = self.band_for(kind) if band_hz is None else (float(band_hz[0]), float(band_hz[1]))
        if not band[0] < band[1]:
            raise TargetCurveError(
                f"the {self.crossover_hz:g} Hz crossover leaves {kind.value}s no band to aim at: "
                f"this curve spans {self.curve.band_hz[0]:g}-{self.curve.band_hz[1]:g} Hz"
            )
        return self.curve.restricted_to(
            band,
            name=name or f"{self.curve.name}-{kind.value}",
        )

    def assignment(
        self,
        channel: Any,
        kind: str | ChannelClass | None = None,
        *,
        carries_lfe: bool | None = None,
        band_hz: tuple[float, float] | None = None,
    ) -> TargetAssignment:
        """Resolve one channel (a name, a dict, a ``config.Speaker`` or a ``rig.ChannelSpec``)."""
        name, word, declared_lfe = _describe_channel(channel)
        word = ChannelClass.parse(kind if kind is not None else word).value
        lfe = declared_lfe if carries_lfe is None else bool(carries_lfe)
        if lfe is None:
            lfe = self.carries_lfe(name, word)
        return TargetAssignment(
            channel=name,
            channel_class=ChannelClass.parse(word),
            curve=self.curve_for(word, band_hz=band_hz),
            band_hz=self.band_for(word)
            if band_hz is None
            else (float(band_hz[0]), float(band_hz[1])),
            carries_lfe=bool(lfe),
            lfe_offset_db=self.lfe_offset_db,
            lfe_band_hz=self.lfe_band_hz,
        )

    def assignments_for(self, channels: Iterable[Any]) -> tuple[TargetAssignment, ...]:
        """Resolve a whole layout / rig at once, in the order given."""
        return tuple(self.assignment(channel) for channel in channels)

    def gridded(self, freqs: Sequence[float] | np.ndarray) -> TargetSet:
        """Copy with the curve resampled to ``freqs`` (every class band follows)."""
        grid = np.asarray(freqs, dtype=float).reshape(-1)
        return replace(
            self,
            curve=self.curve.on_grid(grid),
            meta={**self.meta, "grid_hz": [float(grid.min()), float(grid.max())]},
        )

    # -- serialization -------------------------------------------------------

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "schema": TARGET_SCHEMA,
            "kind": "set",
            "name": self.name,
            "crossover_hz": self.crossover_hz,
            "lfe_offset_db": self.lfe_offset_db,
            "lfe_band_hz": [self.lfe_band_hz[0], self.lfe_band_hz[1]],
            "lfe_channels": None if self.lfe_channels is None else list(self.lfe_channels),
            "curve": self.curve.to_json_dict(),
            "meta": dict(self.meta),
        }

    @classmethod
    def from_json_dict(cls, data: Mapping[str, Any]) -> TargetSet:
        if not isinstance(data, Mapping):
            raise TargetCurveError(f"expected a JSON object, got {type(data).__name__}")
        schema = str(data.get("schema", ""))
        if schema and schema != TARGET_SCHEMA:
            raise TargetCurveError(f"written by another target schema: {schema!r}")
        curve = data.get("curve")
        if not isinstance(curve, Mapping):
            raise TargetCurveError("stored target set is missing its 'curve'")
        band = data.get("lfe_band_hz") or list(LFE_BAND_HZ)
        channels = data.get("lfe_channels")
        return cls(
            curve=TargetCurve.from_json_dict(curve),
            crossover_hz=float(data.get("crossover_hz", DEFAULT_CROSSOVER_HZ)),
            lfe_offset_db=float(data.get("lfe_offset_db", LFE_OFFSET_DB)),
            lfe_band_hz=(float(band[0]), float(band[1])),
            lfe_channels=None if channels is None else tuple(str(name) for name in channels),
            name=str(data.get("name", "target-set")),
            meta=dict(data.get("meta") or {}),
        )

    def to_json(self, *, indent: int | None = None) -> str:
        return json.dumps(self.to_json_dict(), indent=indent, sort_keys=True)

    def write_json(self, path: str | Path, *, indent: int | None = 2) -> Path:
        from .util import atomic_write

        return atomic_write(path, (self.to_json(indent=indent) + "\n").encode("utf-8"))

    @classmethod
    def read_json(cls, path: str | Path) -> TargetSet:
        return cls.from_json_dict(json.loads(Path(path).read_text(encoding="utf-8")))

    @property
    def fingerprint(self) -> str:
        """Hash of everything that decides the aim (the curve hashes its own grid)."""
        digest = hashlib.sha256(
            json.dumps(
                {
                    "schema": TARGET_SCHEMA,
                    "curve": self.curve.fingerprint,
                    "crossover_hz": self.crossover_hz,
                    "lfe_offset_db": self.lfe_offset_db,
                    "lfe_band_hz": [self.lfe_band_hz[0], self.lfe_band_hz[1]],
                    "lfe_channels": None if self.lfe_channels is None else list(self.lfe_channels),
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        return digest[:16]

    def table(self, channels: Iterable[Any] = ()) -> str:
        """Per-class table (plus one row per channel when a layout is handed in)."""
        rows: list[list[str]] = []
        for kind in ChannelClass:
            curve = self.curve_for(kind)
            lo, hi = self.band_for(kind)
            rows.append(
                [
                    kind.value,
                    f"{lo:g}-{hi:g}",
                    f"{curve.magnitude_db.min():+.2f}..{curve.magnitude_db.max():+.2f}",
                    f"{len(curve)}",
                    self.fingerprint,
                ]
            )
        for assignment in self.assignments_for(channels):
            lo, hi = assignment.band_hz
            rows.append(
                [
                    assignment.channel,
                    f"{lo:g}-{hi:g}",
                    f"{assignment.curve.magnitude_db.min():+.2f}..{assignment.curve.magnitude_db.max():+.2f}",
                    f"{len(assignment.curve)}",
                    assignment.fingerprint + (" LFE" if assignment.carries_lfe else ""),
                ]
            )
        return format_table(
            ("channel/class", "band Hz", "dB", "pts", "target"), rows, align="<<>>>"
        )

    def summary(self) -> str:
        return (
            f"{self.name}: {self.curve.summary()}; crossover {self.crossover_hz:g} Hz, "
            f"LFE {self.lfe_offset_db:+g} dB "
            + (
                "on every sub"
                if self.lfe_channels is None
                else ("on " + ", ".join(self.lfe_channels) if self.lfe_channels else "on nothing")
            )
        )


# =================================================================================
# loading a curve file
# =================================================================================

_COMMENT_MARKERS = ("#", "%", ";", "//")
_FREQ_ROLES = frozenset({"freq", "frequency", "f", "hz", "frequencyhz"})
_MAG_ROLES = frozenset({"mag", "magnitude", "db", "spl", "level", "gain", "depth"})
_PHASE_ROLES = frozenset({"phase", "deg", "degrees", "angle", "phasedeg", "phasedegrees"})


def _column_role(token: str) -> str | None:
    """Which documented column a header word names (``"Magnitude(dB)" -> "mag"``)."""
    text = re.sub(r"\(.*?\)", " ", str(token))
    text = re.sub(r"[^a-zA-Z]", "", text).lower()
    if text in _FREQ_ROLES:
        return "freq"
    if text in _MAG_ROLES:
        return "mag"
    if text in _PHASE_ROLES or text.startswith("phase"):
        return "phase"
    return None


def _reject(where: str, lineno: int | None, detail: str) -> NoReturn:
    place = where if lineno is None else f"{where}:{lineno}"
    raise TargetCurveError(
        f"{place}: {detail}; a target curve file holds {COLUMN_DOC} - one frequency and one "
        f"magnitude per line, an optional third phase column, and a '#' header naming them"
    )


def parse_target_curve(
    text: str,
    *,
    name: str | None = None,
    source: str = "",
    keep_phase: bool = False,
    shaping: Shaping | None = None,
    where: str = "target curve",
) -> TargetCurve:
    """Parse curve text (see :func:`load_target_curve`); ``where`` names the file in errors.

    Rows are whitespace- or comma-separated; ``#``/``%``/``;``/``//`` start a comment.  A
    comment whose word count matches the data columns is read as the column header and has
    to name the documented columns, which is what turns "someone exported the wrong thing"
    into one readable error instead of a curve that looks plausible and is a time axis.
    """
    rows: list[list[float]] = []
    candidates: list[tuple[int, list[str]]] = []
    ncols: int | None = None
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip().lstrip("\ufeff")
        if not line:
            continue
        if line.startswith(_COMMENT_MARKERS):
            tokens = line.lstrip("".join(_COMMENT_MARKERS)).strip().replace(",", " ").split()
            if tokens and not _is_number(tokens[0]):
                candidates.append((lineno, tokens))
            continue
        parts = line.replace(",", " ").split()
        values: list[float] = []
        for token in parts:
            if not _is_number(token):
                _reject(where, lineno, f"column is not a number: {token!r}")
            values.append(float(token))
        if ncols is None:
            ncols = len(values)
        elif len(values) != ncols:
            _reject(where, lineno, f"row has {len(values)} columns, expected {ncols}")
        rows.append(values)
    if not rows or ncols is None:
        _reject(where, None, "no frequency/magnitude rows found")
    assert ncols is not None
    if ncols not in (2, 3):
        _reject(where, None, f"rows have {ncols} columns (two or three are documented)")

    columns: list[str] = ["freq", "mag", "phase"][:ncols]
    phase_index: int | None = 2 if ncols == 3 else None
    # A comment speaks for the columns only if it has one word per column *and* names at
    # least one documented column; anything else is a title ("# Harman curve", "# MSO
    # export, taken 2024-06-14") and is left alone.
    header: tuple[int, list[str]] | None = None
    for candidate_line, candidate_tokens in candidates:
        if len(candidate_tokens) == ncols and any(
            _column_role(token) for token in candidate_tokens
        ):
            header = (candidate_line, candidate_tokens)
            break
    if header is not None:
        lineno, tokens = header
        roles: list[str] = []
        for index, token in enumerate(tokens, start=1):
            role = _column_role(token)
            if role is None:
                _reject(
                    where,
                    lineno,
                    f"column {index} is {token!r}, which is not a documented column name",
                )
            roles.append(role)
        if len(set(roles)) != len(roles):
            _reject(where, lineno, "a column is named twice")
        if roles[0] != "freq":
            _reject(where, lineno, f"the first column must be the frequency, not {tokens[0]!r}")
        if "mag" not in roles:
            _reject(where, lineno, "no magnitude column")
        columns = roles
        phase_index = roles.index("phase") if "phase" in roles else None

    freqs = np.array([row[0] for row in rows], dtype=float)
    magnitudes = np.array([row[columns.index("mag")] for row in rows], dtype=float)
    phase = (
        None
        if (phase_index is None or not keep_phase)
        else np.array([row[phase_index] for row in rows], dtype=float)
    )
    for label, column in (("frequency", freqs), ("magnitude", magnitudes)):
        if not np.all(np.isfinite(column)):
            _reject(where, None, f"{label} column has a non-finite value")
    if np.any(freqs <= 0.0):
        _reject(
            where, None, f"frequency column has {float(freqs.min()):g} Hz, which is not a frequency"
        )
    if np.any(freqs > MAX_PLAUSIBLE_HZ):
        _reject(
            where,
            None,
            f"frequency column reaches {float(freqs.max()):g}, which is not a frequency in hertz",
        )
    if np.unique(freqs).size != freqs.size:
        dups, counts = np.unique(freqs, return_counts=True)
        _reject(where, None, f"frequency {float(dups[counts > 1][0]):g} Hz appears twice")

    applied = Shaping.neutral() if shaping is None else shaping
    return TargetCurve(
        freqs=freqs,
        magnitude_db=magnitudes + applied.apply(freqs),
        name=name or "target",
        source=source,
        shaping=applied,
        phase_deg=phase,
        meta={
            "columns": columns,
            "rows": len(rows),
            "header": " ".join(header[1]) if header else "",
            "phase_column": (
                "absent" if phase_index is None else ("kept" if phase is not None else "ignored")
            ),
            "band_hz": [float(freqs.min()), float(freqs.max())],
            "monotonic_down": bool(np.all(np.diff(magnitudes) <= 0.0)),
        },
    )


def _is_number(token: str) -> bool:
    try:
        float(token)
    except ValueError:
        return False
    return True


def load_target_curve(
    path: str | Path,
    *,
    name: str | None = None,
    keep_phase: bool = False,
    shaping: Shaping | None = None,
    extend_to_hz: tuple[float, float] | None = None,
    smoothing: str | int | None = None,
    encoding: str = "utf-8",
) -> TargetCurve:
    """Read a REW/MSO target-curve file into a :class:`TargetCurve`.

    ``tests/fixtures/target/harman_target_curve.txt`` is the file the vendored rig optimises
    against and the worked example: three columns, +5.99 dB at 20 Hz, back to ~0 dB by
    400 Hz, phase column dropped.  A curve defined over less than the measurement band is
    held flat outside it, or widened explicitly with ``extend_to_hz=(20.0, 20000.0)``.
    ``shaping`` is applied on top of the file (the file itself is never silently re-shaped
    when it is not given), and ``smoothing`` like ``"1/6"`` smooths the result.
    """
    path = Path(path)
    if not path.is_file():
        raise TargetCurveError(f"target curve file not found: {path} (it should hold {COLUMN_DOC})")
    text = path.read_text(encoding=encoding, errors="replace")
    curve = parse_target_curve(
        text,
        name=name or path.stem,
        source=str(path),
        keep_phase=keep_phase,
        shaping=shaping,
        where=str(path),
    )
    if extend_to_hz is not None:
        curve = curve.extended_to(*extend_to_hz)
    if smoothing:
        curve = curve.smoothed(smoothing)
    return curve


# =================================================================================
# the shipped curves
# =================================================================================


def harman_target(
    *,
    grid: Sequence[float] | np.ndarray | None = None,
    shaping: Shaping | None = None,
    name: str = "harman",
) -> TargetCurve:
    """The house target: a Harman-style shelf with +6 dB of bass, generated parametrically.

    This is the shape of the user's MSO target file, expressed in :class:`Shaping` knobs
    instead of a table, so a variant is a number change rather than a new file:
    ``+6 dB`` of bass shelf, half its level at 105 Hz with a 24 dB/oct skirt, flat from
    ~400 Hz up.  Over the 20-400 Hz band the vendored
    ``tests/fixtures/target/harman_target_curve.txt`` follows it to within a tenth of a dB
    (a test says so), which is the only reason these corner and slope numbers are what they
    are.
    """
    grid_array = np.asarray(DEFAULT_GRID_HZ if grid is None else grid, dtype=float).reshape(-1)
    applied = HARMAN_BASS_LIFT if shaping is None else shaping
    return TargetCurve(
        freqs=grid_array,
        magnitude_db=applied.apply(grid_array),
        name=name,
        source="minirew.target.harman_target",
        shaping=applied,
        meta={"preset": "harman", "band_hz": [float(grid_array.min()), float(grid_array.max())]},
    )


def flat_target(
    *,
    level_db: float = 0.0,
    grid: Sequence[float] | np.ndarray | None = None,
    shaping: Shaping | None = None,
    name: str = "flat",
) -> TargetCurve:
    """A flat line (optionally +``level_db``) plus whatever ``shaping`` says."""
    grid_array = np.asarray(DEFAULT_GRID_HZ if grid is None else grid, dtype=float).reshape(-1)
    values = np.full(grid_array.shape, float(level_db))
    applied = Shaping.neutral() if shaping is None else shaping
    return TargetCurve(
        freqs=grid_array,
        magnitude_db=values + applied.apply(grid_array),
        name=name,
        source="minirew.target.flat_target",
        shaping=applied,
        meta={"preset": "flat", "level_db": float(level_db)},
    )


#: Names ``curve_preset`` knows, and the builders behind them.
CURVE_PRESETS: Mapping[str, Any] = {"flat": flat_target, "harman": harman_target}


def curve_preset(name: str, **kwargs: Any) -> TargetCurve:
    """Build a named preset (``"harman"``, ``"flat"``); unknown names list the known ones."""
    builder = CURVE_PRESETS.get(str(name).strip().lower())
    if builder is None:
        raise TargetCurveError(
            f"unknown target curve preset {name!r} (known: {', '.join(sorted(CURVE_PRESETS))})"
        )
    return builder(**kwargs)
