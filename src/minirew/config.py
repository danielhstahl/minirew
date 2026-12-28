"""Operator-facing configuration: TOML/YAML/JSON in, validated models out.

``pyproject.toml`` makes the library installable; this module makes the *rig* and the
behaviour around it configurable without touching code.  One file describes everything
a later ticket needs to read:

``[audio]``     input/output device names, sample rate, block size, backend
``[mic]``       UMIK calibration file path, capsule, SPL weighting
``[layout]``    the speaker layout - the shipped default is 5 satellites + 2 subs
``[target]``    the target curve the optimiser aims at (built-in, points or file)
``[optimizer]`` the limits a generated filter set must respect
``[logging]``   log level and format
``[api]``       ``minirew serve``: bind address, port and bearer token

Load with :func:`load_config` (or ``AppConfig.load``/``AppConfig.find``); every parser
failure is reported as :class:`~minirew.errors.ConfigError` with the offending key in
the message, so the CLI can print one line instead of a pydantic traceback.

The models are deliberately small and total: :meth:`AppConfig.to_rig` turns a config
into the :class:`~minirew.rig.Rig` the acquisition code already uses, so
``minirew measure --config mine.toml`` and ``minirew measure --rig mine.toml`` can
converge.  ``save``/``dump_toml`` write the file back out, so a config round-trips:

    AppConfig.find().with_louder_subs().save("minirew.toml")
"""

from __future__ import annotations

import json
import os
import tomllib
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Self, cast

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from .calibration import normalise_mic_model
from .delay import DEFAULT_HEADROOM_MS
from .errors import ConfigError
from .util import dumps

if TYPE_CHECKING:
    from .target import ChannelClass, TargetSet
    from .target import TargetCurve as LibraryTargetCurve

__all__ = [
    "AUDIO_BACKENDS",
    "CONFIG_SUFFIXES",
    "DEFAULT_CONFIG_NAMES",
    "ENV_CONFIG_PATH",
    "HARMAN_HT_TARGET_POINTS",
    "ApiConfig",
    "BassManagement",
    "Layout",
    "LoggingConfig",
    "MicConfig",
    "OptimizerLimits",
    "Speaker",
    "TargetCurve",
    "AppConfig",
    "AudioConfig",
    "dump_toml",
    "load_config",
]

#: Environment variable that points at a config file (checked by :func:`load_config`).
ENV_CONFIG_PATH = "MINIREW_CONFIG"
#: File names :func:`load_config` looks for in the working directory.
DEFAULT_CONFIG_NAMES = ("minirew.toml", "minirew.yaml", "minirew.yml", "minirew.json")
#: Suffixes :func:`load_config` understands.
CONFIG_SUFFIXES = (".toml", ".tml", ".yaml", ".yml", ".json")
#: Backends ``minirew`` can open; ``fake`` needs no hardware and is what CI runs.
AUDIO_BACKENDS = ("fake", "alsa", "auto")

Capsule = Literal["left", "right", "average"]
Weighting = Literal["z", "a", "c"]
TimeWeight = Literal["fast", "slow", "peak"]
SpeakerRole = Literal["satellite", "sub"]
TargetKind = Literal["flat", "harman", "points", "file"]
FilterKind = Literal["peaking", "lowshelf", "highshelf", "bandpass", "highpass", "lowpass"]


class _Model(BaseModel):
    """Base model: unknown keys are an error, not a silently ignored typo."""

    model_config = ConfigDict(extra="forbid", validate_default=True, validate_assignment=True)

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> Self:
        """Build from a parsed mapping (the ``Rig.from_mapping`` idiom).

        Validation noise becomes one :class:`~minirew.errors.ConfigError` line naming
        the config key that broke, which is what the CLI prints.
        """
        try:
            return cls.model_validate(dict(data))
        except ValidationError as exc:
            raise ConfigError(_format_validation_error(exc)) from exc
        except ValueError as exc:  # the messages our own validators raise
            raise ConfigError(str(exc)) from exc

    def to_mapping(self) -> dict[str, Any]:
        """Plain ``dict``/``list`` tree of this section (JSON-safe, stable key order).

        ``None`` values are dropped: TOML has no null, and every optional field defaults
        to ``None``, so an absent key means exactly what an explicit null would.
        """
        return self.model_dump(mode="json", exclude_none=True)


# ---------------------------------------------------------------------------------
# Sections
# ---------------------------------------------------------------------------------


class AudioConfig(_Model):
    """Sound-card side of the configuration (what ``sounddevice`` is asked to open)."""

    backend: str = "fake"
    output_device: str = "Flex HT"
    input_device: str = "UMIK-2"
    samplerate: int = Field(default=48_000, ge=8_000, le=384_000)
    blocksize: int = Field(default=256, ge=1, le=65_536)
    #: Capture channels to open (the UMIK-2 is stereo; 1 keeps the main capsule only).
    input_channels: int = Field(default=1, ge=1, le=64)
    #: Playback channels to open (a Flex HT presents 8).
    output_channels: int = Field(default=8, ge=1, le=64)
    #: Playback output (1-based) feeding the capture as a timing reference, if wired.
    reference_output: int | None = Field(default=None, ge=1)
    #: Capture channel (1-based) carrying that reference.
    reference_input_channel: int | None = Field(default=None, ge=1)
    #: Playback->capture round trip measured by ``minirew smoke``, in seconds.
    input_latency_correction_s: float = Field(default=0.0, ge=0.0, le=1.0)

    @field_validator("backend")
    @classmethod
    def _known_backend(cls, value: str) -> str:
        if value not in AUDIO_BACKENDS:
            raise ValueError(f"audio.backend must be one of {AUDIO_BACKENDS}, got {value!r}")
        return value

    @model_validator(mode="after")
    def _reference_needs_a_channel(self) -> AudioConfig:
        """A loopback on capture channel 2 needs the capture to be stereo."""
        reference = self.reference_input_channel
        if reference is not None and int(reference) > int(self.input_channels):
            raise ValueError(
                f"audio.reference_input_channel {reference} needs audio.input_channels >= "
                f"{reference} (the UMIK-2 is stereo)"
            )
        return self


class MicConfig(_Model):
    """Measurement microphone: which calibration file and how levels are read."""

    #: Path to the UMIK/REW calibration file (``""``/``None`` = no calibration file).
    calibration_path: str | None = None
    model: str = "umik2"
    capsule: Capsule = "left"
    weighting: Weighting = "c"
    time_weight: TimeWeight = "slow"
    #: Smoothings the report shows, as ``"1/12"``, ``"1/6"``, ``"1/3"``.
    smoothing: tuple[str, ...] = ("1/12", "1/6", "1/3")

    @field_validator("calibration_path", mode="after")
    @classmethod
    def _empty_path_is_none(cls, value: str | None) -> str | None:
        return value or None

    @field_validator("model")
    @classmethod
    def _known_model(cls, value: str) -> str:
        # One vocabulary with the rig file's `mic_model` - the value that actually sets the dB SPL
        # scale - so the two surfaces cannot disagree about what a model name means.
        try:
            return normalise_mic_model(value)
        except ValueError as exc:
            raise ValueError(str(exc)) from exc

    @field_validator("smoothing", mode="before")
    @classmethod
    def _tuple_smoothing(cls, value: Any) -> Any:
        return tuple(str(v) for v in value) if isinstance(value, list | tuple) else value

    def load_calibration(self) -> Any:
        """Parse :attr:`calibration_path` (raises ``ConfigError`` if it is not set)."""
        from .calibration import load_calibration

        if not self.calibration_path:
            raise ConfigError("mic.calibration_path is not set")
        return load_calibration(self.calibration_path)


class Speaker(_Model):
    """One output of the Flex HT and the speaker it drives."""

    name: str
    #: Physical, 1-based output number on the device.
    output: int = Field(ge=1, le=64)
    role: SpeakerRole = "satellite"
    group: str = ""
    spl_target_db: float = 75.0
    #: Speaker position in metres: origin at the main listening position, +x right,
    #: +y towards the front wall, +z up.
    position_m: tuple[float, float, float] = (0.0, 0.0, 0.0)
    #: Crossover-ish band this output is measured over.
    band_hz: tuple[float, float] = (100.0, 20_000.0)
    enabled: bool = True
    notes: str = ""

    @field_validator("position_m", "band_hz", mode="before")
    @classmethod
    def _sequence_to_tuple(cls, value: Any) -> Any:
        return tuple(value) if isinstance(value, list) else value

    @field_validator("band_hz")
    @classmethod
    def _sane_band(cls, value: tuple[float, float]) -> tuple[float, float]:
        low, high = float(value[0]), float(value[1])
        if not 0.0 < low < high <= 192_000.0:
            raise ValueError(f"band_hz must satisfy 0 < low < high, got {value}")
        return (low, high)

    @field_validator("group", mode="after")
    @classmethod
    def _default_group(cls, value: str, info: Any) -> str:
        if value:
            return value
        role = info.data.get("role", "satellite")
        return "subs" if role == "sub" else "mains"

    @property
    def is_sub(self) -> bool:
        return self.role == "sub"

    @property
    def output_index(self) -> int:
        """Zero-based index into a playback buffer."""
        return self.output - 1


def reference_speakers() -> list[Speaker]:
    """The shipped layout: 5 satellites + 2 subwoofers on a miniDSP Flex HT.

    Coordinates match ``rigs/ht52.toml`` so that a config file and a rig file describe
    the same room unless the operator edited one of them.
    """
    return [
        Speaker(name="L", output=1, role="satellite", group="mains", position_m=(-1.5, 2.6, 0.9)),
        Speaker(name="R", output=2, role="satellite", group="mains", position_m=(1.5, 2.6, 0.9)),
        Speaker(name="C", output=3, role="satellite", group="center", position_m=(0.0, 2.7, 0.9)),
        Speaker(
            name="SL", output=4, role="satellite", group="surround", position_m=(-2.9, -1.2, 0.9)
        ),
        Speaker(
            name="SR", output=5, role="satellite", group="surround", position_m=(2.9, -1.2, 0.9)
        ),
        Speaker(
            name="SubFront",
            output=6,
            role="sub",
            group="subs",
            position_m=(-2.2, 3.0, 0.0),
            band_hz=(20.0, 150.0),
        ),
        Speaker(
            name="SubBack",
            output=7,
            role="sub",
            group="subs",
            position_m=(2.7, -2.4, 0.0),
            band_hz=(20.0, 150.0),
        ),
    ]


#: Layout presets ``Layout.preset(...)`` can build.
LAYOUT_PRESETS: dict[str, tuple[tuple[str, SpeakerRole], ...]] = {
    "2.0": tuple((name, "satellite") for name in ("L", "R")),
    "2.1": (("L", "satellite"), ("R", "satellite"), ("Sub", "sub")),
    "5.0": tuple((name, "satellite") for name in ("L", "R", "C", "SL", "SR")),
    "5.2": tuple((name, "satellite") for name in ("L", "R", "C", "SL", "SR"))
    + tuple((name, "sub") for name in ("SubFront", "SubBack")),
    "7.2": tuple((name, "satellite") for name in ("L", "R", "C", "SL", "SR", "SJL", "SJR"))
    + tuple((name, "sub") for name in ("SubFront", "SubBack")),
}


class Layout(_Model):
    """A speaker layout: named outputs with their role and position.

    ``name`` is the conventional channel count (``"5.2"`` = 5 satellites + 2 subs) and
    is *checked* against the speakers, so a layout file cannot quietly disagree with
    its own name.
    """

    name: str = "5.2"
    speakers: list[Speaker] = Field(default_factory=reference_speakers)

    @field_validator("name", mode="before")
    @classmethod
    def _name_is_text(cls, value: Any) -> Any:
        # ``name: 5.2`` is a float to YAML; it means the layout, so keep the text.
        return str(value) if isinstance(value, int | float) else value

    @model_validator(mode="after")
    def _unique_and_named(self) -> Layout:
        names = [s.name for s in self.speakers]
        if len(names) != len(set(names)):
            raise ValueError("layout has duplicate speaker names")
        outputs = [s.output for s in self.speakers]
        if len(outputs) != len(set(outputs)):
            raise ValueError("layout has duplicate output numbers")
        if not names:
            raise ValueError("layout needs at least one speaker")
        counts = {"satellite": 0, "sub": 0}
        for speaker in self.speakers:
            counts[speaker.role] += 1
        declared = _parse_layout_name(self.name)
        if declared is not None and declared != (counts["satellite"], counts["sub"]):
            raise ValueError(
                f"layout name {self.name!r} promises {declared[0]} satellites + "
                f"{declared[1]} subs, but the file has {counts['satellite']} + "
                f"{counts['sub']}"
            )
        return self

    @property
    def satellites(self) -> list[Speaker]:
        return [s for s in self.speakers if not s.is_sub]

    @property
    def subs(self) -> list[Speaker]:
        return [s for s in self.speakers if s.is_sub]

    @property
    def enabled(self) -> list[Speaker]:
        return [s for s in self.speakers if s.enabled]

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(s.name for s in self.speakers)

    def speaker(self, name: str) -> Speaker:
        """The speaker called ``name`` (``ConfigError`` if there is none)."""
        for speaker in self.speakers:
            if speaker.name == name:
                return speaker
        raise ConfigError(f"layout {self.name} has no speaker {name!r}")

    def max_output(self) -> int:
        return max(s.output for s in self.speakers)

    @classmethod
    def preset(cls, name: str = "5.2") -> Layout:
        """A named preset (``"5.2"`` is the shipped 5 satellites + 2 subs rig)."""
        spec = LAYOUT_PRESETS.get(name)
        if spec is None:
            raise ConfigError(
                f"unknown layout {name!r} (known: {', '.join(sorted(LAYOUT_PRESETS))})"
            )
        by_role = {s.role: s for s in reference_speakers()}
        speakers: list[Speaker] = []
        for index, (speaker_name, role) in enumerate(spec, start=1):
            template = by_role.get(role, Speaker(name=speaker_name, output=index, role=role))
            speakers.append(
                template.model_copy(
                    update={
                        "name": speaker_name,
                        "output": index,
                        "role": role,
                        "group": "subs" if role == "sub" else "mains",
                    }
                )
            )
        return cls(name=name, speakers=speakers)


def _parse_layout_name(name: str) -> tuple[int, int] | None:
    """``"5.2"`` -> ``(5, 2)``; anything unparseable -> ``None`` (name is free text)."""
    head, _, tail = str(name).partition(".")
    if not tail:
        return None
    try:
        return int(head), int(tail)
    except ValueError:
        return None


class TargetCurve(_Model):
    """What the optimiser aims at, as (frequency, level) offsets in dB.

    ``kind`` picks the source: ``flat`` (no tilt), ``harman`` (the shipped
    house-curve), ``points`` (the ones in this file) or ``file`` (a two-column
    ``freq<TAB>dB`` curve, REW/miniDSP style).  ``shelf`` and ``tilt`` are applied on
    top of whichever source is chosen.  :meth:`resolve` hands the whole section to the
    curve library in :mod:`minirew.target` and :meth:`target_set` cuts it per channel
    class, which is what the optimiser reads.
    """

    kind: TargetKind = "harman"
    #: Required by ``kind = "file"``.
    path: str | None = None
    #: Used by ``kind = "points"``; other kinds may override the shipped table here.
    points: tuple[tuple[float, float], ...] = ()
    #: Extra low-frequency shelf, dB, applied below ``shelf_hz``.
    shelf_db: float = Field(default=0.0, ge=-24.0, le=24.0)
    shelf_hz: float = Field(default=120.0, gt=0.0, le=20_000.0)
    #: Wideband tilt, dB per octave, applied around 1 kHz (negative = darker).
    tilt_db_per_octave: float = Field(default=0.0, ge=-6.0, le=6.0)
    #: Smooth the curve to this fraction of an octave before handing it to the
    #: optimiser (``None`` = raw).  The curve itself is stored unsmoothed; the report
    #: and :meth:`resolve` apply it.
    smoothing: str | None = "1/6"
    #: Highest frequency the curve is defined for.
    max_frequency_hz: float = Field(default=20_000.0, gt=0.0)

    @field_validator("points", mode="before")
    @classmethod
    def _points_as_tuples(cls, value: Any) -> Any:
        if value is None:
            return ()
        return tuple((float(pair[0]), float(pair[1])) for pair in value)

    @field_validator("path", mode="after")
    @classmethod
    def _empty_path_is_none(cls, value: str | None) -> str | None:
        return value or None

    @model_validator(mode="after")
    def _needs_a_source(self) -> TargetCurve:
        if self.kind == "file" and not self.path:
            raise ValueError('target.kind = "file" needs target.path')
        if self.kind == "points" and not self.points:
            raise ValueError('target.kind = "points" needs a non-empty target.points')
        return self

    def base_points(self) -> tuple[tuple[float, float], ...]:
        """The (freq, dB) table this config resolves to, before shelf/tilt."""
        if self.kind == "points":
            return tuple(sorted(self.points))
        if self.kind == "flat":
            return ((20.0, 0.0), (self.max_frequency_hz, 0.0))
        if self.kind == "file":
            return tuple(load_target_curve_file(str(self.path)))
        return HARMAN_HT_TARGET_POINTS if self.points == () else tuple(sorted(self.points))

    def curve_points(self) -> tuple[tuple[float, float], ...]:
        """Base table plus :attr:`shelf_db`/``tilt_db_per_octave``, on a plottable grid.

        The shaping is a continuous function of frequency, so it is sampled on a
        12-point-per-octave grid rather than only at the base breakpoints; the base
        points are kept so a coarse table still shows the intended anchors.
        """
        base = self.base_points()
        freqs, gains = self._base_arrays(base)
        if self.shelf_db or self.tilt_db_per_octave:
            from .util import logspace_freqs

            grid = np.unique(np.concatenate([freqs, logspace_freqs(freqs[0], freqs[-1], 12.0)]))
        else:
            grid = freqs
        values = np.array(gains, dtype=float)
        if grid.size != values.size:
            from .calibration import interpolate_log

            shaped = interpolate_log(grid, freqs, values, extrapolate="edge")
        else:
            shaped = values
        return tuple(zip(grid.tolist(), (shaped + self.shaping(grid)).tolist(), strict=True))

    def _base_arrays(self, base: tuple[tuple[float, float], ...]) -> tuple[np.ndarray, list[float]]:
        freqs = np.array([f for f, _ in base], dtype=float)
        order = np.argsort(freqs)
        return freqs[order], [base[int(i)][1] for i in order]

    def shaping(self, freqs: np.ndarray) -> np.ndarray:
        """Shelf + tilt contribution at ``freqs``, in dB."""
        f = np.asarray(freqs, dtype=float)
        out = np.zeros_like(f)
        if self.shelf_db:
            # A first-order-ish shelf: full boost an octave below the corner, none above.
            out += self.shelf_db * np.clip(np.log2(self.shelf_hz / np.maximum(f, 1e-6)), 0.0, 1.0)
        if self.tilt_db_per_octave:
            out += self.tilt_db_per_octave * np.log2(np.maximum(f, 1e-6) / 1000.0)
        return out

    def evaluate(self, freqs: Sequence[float] | np.ndarray) -> np.ndarray:
        """Curve level, in dB, at ``freqs`` (base table interpolated in log frequency).

        The shelf and the tilt are added after the interpolation, so they act on the
        requested frequencies rather than on the table's own breakpoints.
        """
        from .calibration import interpolate_log

        query = np.asarray(freqs, dtype=float).reshape(-1)
        grid, values = self._base_arrays(self.base_points())
        curve = interpolate_log(query, grid, values, extrapolate="edge")
        return curve + self.shaping(query)

    def resolve(self) -> LibraryTargetCurve:
        """This section as a :class:`minirew.target.TargetCurve` (the library object).

        :meth:`curve_points` samples the shelf and tilt the same way, so the library curve
        and :meth:`evaluate` cannot disagree - the config file says one thing and this
        returns that thing, widened to :attr:`max_frequency_hz` and smoothed to
        :attr:`smoothing` because that is what an optimiser wants to aim at.  The
        parametric variants (bass shelf slope, presence bump, tilt as a library knob) live
        in :mod:`minirew.target`; a file-based ``[target]`` section reaches them through
        :func:`minirew.target.load_target_curve`.
        """
        from . import target as target_lib
        from .calibration import interpolate_log
        from .util import logspace_freqs

        base_freqs, base_values = self._base_arrays(self.base_points())
        # Sample where the answer changes shape: the table's own breakpoints, the shelf's
        # two corners, and 24 points/octave between.  Between nodes both the interpolated
        # table and the shelf ramp are straight lines in log-frequency, so this reproduces
        # evaluate() rather than approximating it.
        knots = [self.shelf_hz / 2.0, self.shelf_hz] if self.shelf_db else []
        knots = [k for k in knots if base_freqs[0] <= k <= base_freqs[-1]]
        grid = np.unique(
            np.concatenate(
                [
                    base_freqs,
                    logspace_freqs(base_freqs[0], base_freqs[-1], 24.0),
                    np.asarray(knots, dtype=float),
                ]
            )
        )
        levels = interpolate_log(grid, base_freqs, base_values, extrapolate="edge") + self.shaping(
            grid
        )
        curve = target_lib.TargetCurve(
            freqs=grid,
            magnitude_db=levels,
            name=f"config:{self.kind}",
            source=self.path or f'[target] kind = "{self.kind}"',
            meta={
                "kind": self.kind,
                "shelf_db": self.shelf_db,
                "shelf_hz": self.shelf_hz,
                "tilt_db_per_octave": self.tilt_db_per_octave,
            },
        )
        return curve.extended_to(curve.band_hz[0], self.max_frequency_hz).smoothed(self.smoothing)

    def target_set(
        self,
        layout: Layout | None = None,
        *,
        crossover_hz: float | None = None,
    ) -> TargetSet:
        """This section cut per channel class (:class:`minirew.target.TargetSet`).

        ``crossover_hz`` defaults to the widest satellite band in ``layout`` (a satellite's
        ``band_hz`` low edge *is* where its bass management hands over), so a config file
        that says ``band_hz = [100, 20000]`` aims the satellites above 100 Hz without being
        told twice.
        """
        from . import target as target_lib

        if crossover_hz is None:
            edges = [s.band_hz[0] for s in layout.satellites] if layout is not None else []
            crossover_hz = max(edges) if edges else target_lib.DEFAULT_CROSSOVER_HZ
        subs = () if layout is None else tuple(s.name for s in layout.subs if s.is_sub)
        return target_lib.TargetSet(
            curve=self.resolve(),
            crossover_hz=float(crossover_hz),
            name=f"config:{self.kind}",
            lfe_channels=None if layout is None else subs,
        )


#: House curve shipped with minirew: a REW/miniDSP-style home-theatre target, relative
#: to the 1 kHz reference level (bass shelf, mild presence lift, gentle HF roll-off).
HARMAN_HT_TARGET_POINTS: tuple[tuple[float, float], ...] = (
    (20.0, 7.5),
    (40.0, 7.0),
    (80.0, 6.0),
    (120.0, 3.0),
    (200.0, 0.5),
    (500.0, 0.0),
    (1000.0, 0.0),
    (2000.0, 0.5),
    (4000.0, 1.5),
    (6000.0, 1.0),
    (8000.0, -0.5),
    (10000.0, -2.0),
    (16000.0, -4.0),
    (20000.0, -6.0),
)


def load_target_curve_file(path: str | Path) -> list[tuple[float, float]]:
    """Read a two-column ``freq  dB`` curve file (``#`` comments, REW/miniDSP format)."""
    path = Path(path)
    if not path.is_file():
        raise ConfigError(f"target curve file not found: {path}")
    points: list[tuple[float, float]] = []
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        text = line.split("#", 1)[0].strip()
        if not text:
            continue
        parts = text.replace(",", " ").split()
        if len(parts) < 2:
            continue
        try:
            points.append((float(parts[0]), float(parts[1])))
        except ValueError as exc:
            raise ConfigError(f"{path}:{lineno}: not a frequency/level pair: {text!r}") from exc
    if not points:
        raise ConfigError(f"{path}: no frequency/level pairs found")
    return sorted(points)


class OptimizerLimits(_Model):
    """Bounds a generated filter set has to live inside (Flex HT biquad limits).

    :meth:`reject_reason` is the single place those bounds are enforced, so the CLI, the
    optimiser and its tests all agree on what "out of range" means.
    """

    #: Filter frequency range the device accepts.
    min_frequency_hz: float = Field(default=20.0, gt=0.0)
    max_frequency_hz: float = Field(default=8_000.0, gt=0.0)
    #: Per-filter gain range.
    min_gain_db: float = Field(default=-12.0)
    max_gain_db: float = Field(default=12.0)
    #: Q range (a Flex HT peaking filter is useless outside roughly 0.1 - 30).
    min_q: float = Field(default=0.1, gt=0.0)
    max_q: float = Field(default=20.0)
    #: How many biquads one output may spend.
    max_filters_per_output: int = Field(default=10, ge=0, le=64)
    #: Trims and filter gains move in steps of this size.
    gain_step_db: float = Field(default=0.5, gt=0.0, le=6.0)
    #: How closely the optimiser tries to hit the target curve, +/- dB.
    target_tolerance_db: float = Field(default=1.5, gt=0.0, le=24.0)
    #: Give up on a band further off target than this.
    max_target_error_db: float = Field(default=18.0, gt=0.0, le=60.0)
    #: Do not try to correct narrow dips/peaks below this Q (they are mic/artefact).
    min_useful_q: float = Field(default=2.0, gt=0.0)
    filter_kinds: tuple[FilterKind, ...] = (
        "highpass",
        "lowpass",
        "peaking",
        "lowshelf",
        "highshelf",
    )
    #: Total gain the optimiser may add to one output, summed over its filters.
    max_total_gain_db: float = Field(default=18.0, gt=0.0)
    #: Never design a positive-gain filter: the EQ may only take level away.
    #
    # Boost is what costs headroom - a +6 dB bell is 6 dB less before the amplifier clips,
    # and the PEQ's own curve is the first thing a limiter flattens - so the shipped policy
    # is cut-only and a channel that needs level gets a trim instead.  ``minirew``'s owner
    # made that call for satellites; turning this off is a per-room decision, not a default.
    cut_only: bool = True
    #: Band the satellites are equalised over (their crossover decides the bottom).
    satellite_band_hz: tuple[float, float] = (20.0, 20_000.0)
    #: Band the subwoofers are equalised over; the crossover's top end normally sets the rest.
    subwoofer_band_hz: tuple[float, float] = (10.0, 200.0)
    #: Total cut one output may sum to, mirrored from :attr:`max_total_gain_db`.
    max_total_cut_db: float = Field(default=36.0, gt=0.0)
    #: A dip above this frequency is a room null, not an EQ problem (see ``docs/optimizer-peq.md``).
    null_max_hz: float = Field(default=300.0, gt=0.0)
    #: A dip deeper than this is a null wherever it is: cutting around it does not help.
    null_max_depth_db: float = Field(default=12.0, gt=0.0)
    #: Wall-clock budget for fitting one channel; the fitter degrades instead of overrunning.
    time_budget_s: float = Field(default=1.5, gt=0.0, le=60.0)

    @field_validator("filter_kinds", mode="before")
    @classmethod
    def _tuple_kinds(cls, value: Any) -> Any:
        return tuple(str(v) for v in value) if isinstance(value, list | tuple) else value

    @model_validator(mode="after")
    def _ordered(self) -> OptimizerLimits:
        if self.min_frequency_hz >= self.max_frequency_hz:
            raise ValueError("optimizer.min_frequency_hz must be below max_frequency_hz")
        if self.min_gain_db >= self.max_gain_db:
            raise ValueError("optimizer.min_gain_db must be below max_gain_db")
        if self.min_q >= self.max_q:
            raise ValueError("optimizer.min_q must be below max_q")
        if self.min_useful_q > self.max_q:
            raise ValueError("optimizer.min_useful_q must not exceed max_q")
        for name in ("satellite_band_hz", "subwoofer_band_hz"):
            low, high = getattr(self, name)
            if not 0.0 < low < high:
                raise ValueError(f"optimizer.{name} must satisfy 0 < low < high")
        return self

    def band_for(self, channel_class: str | ChannelClass) -> tuple[float, float]:
        """The band a channel class is equalised over (:attr:`satellite_band_hz` or the sub one).

        Accepts the words the rest of the repo uses for a class - ``satellite``/``main``/
        ``full`` and ``sub``/``subwoofer`` - because the caller is holding a rig or layout
        channel, not an enum.
        """
        from .target import ChannelClass  # local: config imports target only for typing

        return getattr(self, f"{ChannelClass.parse(channel_class).value}_band_hz")

    def clamp_gain(self, gain_db: float) -> float:
        """``gain_db`` snapped to :attr:`gain_step_db` and clamped to the gain range."""
        step = self.gain_step_db
        snapped = round(float(gain_db) / step) * step
        return float(min(max(snapped, self.min_gain_db), self.max_gain_db))

    def reject_reason(
        self,
        *,
        kind: str = "peaking",
        frequency_hz: float,
        gain_db: float = 0.0,
        q: float = 1.0,
    ) -> str | None:
        """Why this biquad is out of bounds, or ``None`` when it is allowed."""
        if kind not in self.filter_kinds:
            return f"filter kind {kind!r} is not allowed"
        if not self.min_frequency_hz <= frequency_hz <= self.max_frequency_hz:
            return (
                f"frequency {frequency_hz:g} Hz is outside "
                f"{self.min_frequency_hz:g}-{self.max_frequency_hz:g} Hz"
            )
        if kind != "highpass" and kind != "lowpass":
            if not self.min_gain_db <= gain_db <= self.max_gain_db:
                return (
                    f"gain {gain_db:g} dB is outside {self.min_gain_db:g}-{self.max_gain_db:g} dB"
                )
            if not self.min_q <= q <= self.max_q:
                return f"Q {q:g} is outside {self.min_q:g}-{self.max_q:g}"
        return None


class BassManagement(_Model):
    """Where each channel is crossed, and how the LFE is paid for.

    This section is read by :mod:`minirew.bassmgmt` (``mini-lu3.4``), which turns it into a
    :class:`~minirew.bassmgmt.CrossoverPolicy` plus an
    :class:`~minirew.bassmgmt.LfePath`.  The defaults are the vendored rig's own numbers:
    LR4 at 100 Hz on the satellites and 80 Hz on the centre - the two corners the shipped
    presets actually carry - with the -10 dB bass-management gain and the +10 dB LFE
    compensation they show (``docs/minidsp-xml.md`` §4.1,
    ``docs/bass-management.md``).

    ``sub_hz = 0`` means "the sub's low-pass follows ``crossover_hz``", which is what the
    reference presets do; the per-channel knobs win over both, by name or by output number
    (the output number is the one that survives renaming a speaker).
    """

    #: Corner for a satellite (and, unless ``sub_hz`` says otherwise, for a subwoofer).
    crossover_hz: float = Field(default=100.0, gt=0.0)
    #: Corner for the centre channel, recognised by name (``C``, ``Centre``, ...).
    center_hz: float = Field(default=80.0, gt=0.0)
    #: Corner for the subwoofers' own low-pass; ``0`` follows ``crossover_hz``.
    sub_hz: float = Field(default=0.0, ge=0.0)
    #: Crossover family: ``LR`` is what every reference preset uses.
    family: Literal["LR", "BW"] = "LR"
    #: Crossover order; the device designs 2nd and 4th order (``biquads.ORDERS``).
    order: Literal[2, 4] = 4
    #: ``BM_DGain`` written on every managed output (0 dB on the ones that are not).
    gain_db: float = Field(default=-10.0, le=0.0)
    #: What the LFE is owed (it is mixed 10 dB low).
    lfe_offset_db: float = Field(default=10.0, ge=0.0)
    #: Does the LFE reach the sub bus through that -10 dB stage?  If so the two cancel.
    lfe_through_bm_gain: bool = True
    #: ``{ "C": 80.0 }`` - a per-channel corner that beats every default.
    crossover_hz_by_channel: dict[str, float] = Field(default_factory=dict)
    #: ``{ 4: 90.0 }`` - the same thing, keyed by physical output.
    crossover_hz_by_output: dict[int, float] = Field(default_factory=dict)

    @field_validator("crossover_hz_by_channel", mode="before")
    @classmethod
    def _lower_channel_keys(cls, value: Any) -> Any:
        if isinstance(value, dict):
            return {str(key).strip().lower(): float(v) for key, v in value.items()}
        return value


class HeadroomBudget(_Model):
    """The margin a plan has to leave to 0 dBFS, and what happens when it does not.

    This section is read by :mod:`minirew.minidsp.headroom` (``mini-lu3.10``) through
    :meth:`~minirew.minidsp.headroom.HeadroomPolicy.from_config`, and it is what makes
    ``minirew xml write`` say something about levels instead of writing a preset in silence:
    every output of the written file is predicted - bass management, the sub merges, the PEQ
    cascade, the output trim - and an output under ``margin_db`` of margin is a warning, or in
    ``refuse`` mode a refusal that names the adjustment that would fix it.

    Five keys, deliberately (ADR 0003's settings budget). The two other numbers this budget
    needs - what the bass-management stage costs and what the LFE is owed - are already keys
    of ``[bass_management]``, so they are read from there rather than given a second home
    where they could disagree with the crossover plan that spends them. And the clip point
    (0 dBFS), the level a seat is calibrated to (-20 dBFS, digital cinema's reference) and the
    device's 0.1 dB gain step are facts about the box and the convention rather than opinions,
    so they are constants in :mod:`minirew.minidsp.headroom`, not knobs.
    """

    #: ``off`` publishes the budget, ``warn`` warns below ``margin_db``, ``refuse`` refuses.
    mode: Literal["off", "warn", "refuse"] = "warn"
    #: How much margin a plan is asked to leave, dB: the configured margin of the ticket.
    margin_db: float = Field(default=6.0, ge=0.0, le=40.0)
    #: In ``refuse`` mode, the margin below which a plan is refused rather than written.
    #: 0 dB means "refuse what would actually clip, warn about what is merely tight".
    refuse_margin_db: float = Field(default=0.0, le=40.0)
    #: How the feeds reaching a sub output are summed: ``uncorrelated`` (a real multichannel
    #: mix, the default) or ``in_phase`` (the bound: five bass feeds in phase is +4 dB).
    correlation: Literal["uncorrelated", "in_phase"] = "uncorrelated"
    #: Worst-case level one source channel is assumed to present, dBFS. 0 = flat out.
    reference_dbfs: float = Field(default=0.0, ge=-60.0, le=0.0)

    @model_validator(mode="after")
    def _ordered(self) -> HeadroomBudget:
        if self.refuse_margin_db > self.margin_db:
            raise ValueError(
                "headroom.refuse_margin_db must not be above headroom.margin_db (that"
                " would turn every warning into a refusal)"
            )
        return self


class DelayAlignment(_Model):
    """What a plan's delays are measured against, and the reserve that makes them writable.

    This is the section that makes ``minirew optimize`` agree with ``minirew delays``. Both
    end up in :func:`minirew.delay.extract_delays`, but only ``delays`` used to expose its
    reference speaker and its reserve, so a run of ``minirew delays --reference L`` and a plan
    of ``minirew optimize`` on the same session lined up on only one condition - that ``L``
    happened to be the first output to arrive. The reference rig's notes name ``L``; a plan
    that silently timed to the earliest arrival instead was a different convention, one no
    operator had chosen, and the difference is a constant on every output (``mini-lu3.2``,
    ``mini-lu3.6``). Anything a plan does not know how to be told about is not policy.

    Two keys, and only two. The arrival picker (``mode``, ``threshold_db``,
    ``energy_window_ms``) and the ``tight``/``headroom`` switch are left as ``minirew delays``
    flags and :func:`plan_from_session` arguments rather than config, because they are
    diagnostics an operator tunes while looking at one run's impulse responses, not a house
    convention to commit; and the device's own delay range stays a constant in
    :mod:`minirew.delay`, because it is a fact about the box.
    """

    #: The output every other delay is measured against.  ``None`` (the default) means "the
    #: first one to arrive", which the plan records as ``reference_source: earliest_arrival``
    #: in its ``timing`` block so the fallback is visible instead of silent.
    reference: str | None = None
    #: What the reference speaker is given, ms, so that every delay stays non-negative: a Flex
    #: HT delay word is unsigned.  The reference rig's notes use 12 ms, which is also
    #: :data:`~minirew.delay.DEFAULT_HEADROOM_MS`.
    headroom_ms: float = Field(default=DEFAULT_HEADROOM_MS, ge=0.0, le=1000.0)

    @field_validator("reference", mode="before")
    @classmethod
    def _blank_is_unset(cls, value: Any) -> Any:
        """``reference = ""`` in a TOML file means the same as leaving it out."""
        if isinstance(value, str) and not value.strip():
            return None
        return value


class LoggingConfig(_Model):
    """Log level/format, read by :func:`minirew.logging.setup_logging`.

    The default is quiet on purpose: a measurement run that says nothing is a run that
    went well.  ``-v``/``--log-level`` on the command line always beats this section.
    """

    level: str = "WARNING"
    format: Literal["text", "json"] = "text"
    #: ``None``/``""`` logs to stderr; a path is appended to instead.
    file: str | None = None
    #: Per-module overrides, e.g. ``{minirew.audio_io = "DEBUG"}``.
    module_levels: dict[str, str] = Field(default_factory=dict)

    @field_validator("level")
    @classmethod
    def _upper_level(cls, value: str) -> str:
        return str(value).upper()

    @field_validator("format", mode="before")
    @classmethod
    def _lower_format(cls, value: str) -> str:
        return str(value).lower()

    @field_validator("file", mode="after")
    @classmethod
    def _empty_file_is_none(cls, value: str | None) -> str | None:
        return value or None


# ---------------------------------------------------------------------------------
# Root config
# ---------------------------------------------------------------------------------


class ApiConfig(_Model):
    """``minirew serve``: the HTTP control API (``mini-pep.1``).

    The token is a secret, so the file is only one way to supply it: ``--token`` and
    ``$MINIREW_API_TOKEN`` both win over it, and the shipped example leaves it commented.
    A server bound anywhere but loopback has to have one - see
    :meth:`minirew.server.ServerSettings.validate`.
    """

    #: Loopback by default: the API is a LAN control surface, not a public endpoint.
    bind: str = "127.0.0.1"
    port: int = Field(default=8080, ge=1, le=65535)
    #: Bearer token every request must carry (``None`` means auth is off).
    token: str | None = None
    #: Progress events kept per session for the SSE stream (and for a late subscriber).
    max_events: int = Field(default=512, ge=16, le=100_000)
    #: One structured log line per request (method, path, status, duration).
    log_requests: bool = True
    #: Serve the single-page web console at ``/ui`` (``minirew serve --no-ui`` turns it off).
    ui: bool = True
    #: History store root (the SQLite index, mic calibrations, target curves, preset
    #: versions).  Unset means ``$MINIREW_DATA_DIR`` else ``~/.local/share/minirew``;
    #: setting it *without* ``runs_root`` also moves the run store under it.
    data_dir: str | None = None

    @field_validator("bind")
    @classmethod
    def _strip_bind(cls, value: str) -> str:
        return str(value).strip() or "127.0.0.1"

    @field_validator("token", mode="before")
    @classmethod
    def _empty_token_is_none(cls, value: Any) -> Any:
        return None if value == "" else value


class AppConfig(_Model):
    """Everything ``minirew`` reads from a config file."""

    #: Config schema version, so a later ticket can migrate old files.
    version: int = 1
    name: str = "minirew"
    #: Where run directories go (``minirew measure --root`` still wins).
    runs_root: str = "runs"
    audio: AudioConfig = Field(default_factory=AudioConfig)
    mic: MicConfig = Field(default_factory=MicConfig)
    layout: Layout = Field(default_factory=Layout)
    target: TargetCurve = Field(default_factory=TargetCurve)
    optimizer: OptimizerLimits = Field(default_factory=OptimizerLimits)
    bass_management: BassManagement = Field(default_factory=BassManagement)
    headroom: HeadroomBudget = Field(default_factory=HeadroomBudget)
    delays: DelayAlignment = Field(default_factory=DelayAlignment)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    api: ApiConfig = Field(default_factory=ApiConfig)
    #: Set by the loader, never part of the file itself.
    source_path: Path | None = Field(default=None, exclude=True, repr=False)

    # -- construction -------------------------------------------------------

    @classmethod
    def default(cls) -> AppConfig:
        """The built-in configuration (5.2 rig, fake backend, house target curve)."""
        return cls()

    @classmethod
    def from_toml(cls, text: str, *, source: str = "<toml>") -> AppConfig:
        try:
            data = tomllib.loads(text)
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"{source}: invalid TOML: {exc}") from exc
        return cls.from_mapping(data)

    @classmethod
    def from_yaml(cls, text: str, *, source: str = "<yaml>") -> AppConfig:
        data = _load_yaml(text, source=source)
        return cls.from_mapping(data)

    @classmethod
    def from_json(cls, text: str, *, source: str = "<json>") -> AppConfig:
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ConfigError(f"{source}: invalid JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise ConfigError(f"{source}: expected an object at the top level")
        return cls.from_mapping(data)

    @classmethod
    def loads(cls, text: str, *, fmt: str = "toml", source: str = "<text>") -> AppConfig:
        """Parse config text of a known format (``toml``, ``yaml``/``yml``, ``json``)."""
        fmt = fmt.lower().lstrip(".")
        if fmt in ("toml", "tml"):
            return cls.from_toml(text, source=source)
        if fmt in ("yaml", "yml"):
            return cls.from_yaml(text, source=source)
        if fmt in ("json",):
            return cls.from_json(text, source=source)
        raise ConfigError(f"unknown config format {fmt!r} (expected toml, yaml or json)")

    @classmethod
    def load(cls, path: str | Path) -> AppConfig:
        """Read a config file; the suffix picks the parser (TOML, YAML or JSON)."""
        path = Path(path)
        if not path.is_file():
            raise ConfigError(f"config file not found: {path}")
        text = path.read_text(encoding="utf-8")
        suffix = path.suffix.lower()
        try:
            if suffix in (".toml", ".tml", ""):
                config = cls.from_toml(text, source=str(path))
            elif suffix in (".yaml", ".yml"):
                config = cls.from_yaml(text, source=str(path))
            elif suffix == ".json":
                config = cls.from_json(text, source=str(path))
            else:
                raise ConfigError(
                    f"{path}: unsupported config format {suffix!r} "
                    f"(expected one of {', '.join(CONFIG_SUFFIXES)})"
                )
        except UnicodeDecodeError as exc:
            raise ConfigError(f"{path}: not a text file: {exc}") from exc
        return config.model_copy(update={"source_path": path})

    # -- output --------------------------------------------------------------

    def to_mapping(self) -> dict[str, Any]:
        sections = super().to_mapping()
        return {key: value for key, value in sections.items() if value != {}}

    def dump_toml(self) -> str:
        """TOML text for this config (round-trips through :meth:`load`)."""
        return dump_toml(
            self.to_mapping(),
            header="# minirew configuration - see src/minirew/config.py for the schema.",
        )

    def dump_yaml(self) -> str:
        """YAML text for this config."""
        try:
            import yaml
        except ImportError as exc:  # pragma: no cover - pyyaml is a dependency
            raise ConfigError("YAML support needs the pyyaml package") from exc
        return yaml.safe_dump(self.to_mapping(), sort_keys=False)

    def dumps(self, fmt: str = "toml") -> str:
        fmt = fmt.lower().lstrip(".")
        if fmt in ("toml", "tml"):
            return self.dump_toml()
        if fmt in ("yaml", "yml"):
            return self.dump_yaml()
        if fmt == "json":
            return dumps(self.to_mapping(), indent=2) + "\n"
        raise ConfigError(f"unknown config format {fmt!r} (expected toml, yaml or json)")

    def save(self, path: str | Path, *, fmt: str | None = None) -> Path:
        """Write the config out; ``fmt`` defaults to the one the suffix implies."""
        path = Path(path)
        fmt = (fmt or path.suffix.lstrip(".") or "toml").lower()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(self.dumps(fmt), encoding="utf-8")
        return path

    # -- bridges -------------------------------------------------------------

    def to_rig(self, **overrides: Any) -> Any:
        """The :class:`~minirew.rig.Rig` this config describes.

        The bridge lets every measurement module keep reading a ``Rig`` while the
        operator-facing file grows sections a ``Rig`` has no business knowing
        (target curve, optimiser limits, logging).
        """
        from .rig import Rig

        def sweep_for(speaker: Speaker) -> dict[str, float]:
            """The kind's reference sweep, retuned to the band the config declares."""
            from .rig import DEFAULT_SWEEPS

            spec = DEFAULT_SWEEPS["sub" if speaker.is_sub else "satellite"]
            low, high = speaker.band_hz
            return {
                "fstart": float(low),
                "fend": float(high),
                "duration_s": spec.duration_s,
                "level_dbfs": spec.level_dbfs,
                "leading_silence_s": spec.leading_silence_s,
                "trailing_silence_s": spec.trailing_silence_s,
            }

        data: dict[str, Any] = {
            "name": self.name,
            "samplerate": self.audio.samplerate,
            "blocksize": self.audio.blocksize,
            "output_device": self.audio.output_device,
            "input_device": self.audio.input_device,
            "input_channels": self.audio.input_channels,
            "mic_capsule": self.mic.capsule,
            "mic_model": self.mic.model,
            "calibration_file": self.mic.calibration_path or "",
            "spl_weighting": self.mic.weighting,
            "spl_time_weight": self.mic.time_weight,
            "smoothing": list(self.mic.smoothing),
            "reference_output": self.audio.reference_output,
            "reference_input_channel": self.audio.reference_input_channel,
            "input_latency_correction_s": self.audio.input_latency_correction_s,
            "positions": [
                {"name": "mlp", "xyz_m": [0.0, 0.0, 1.1], "note": "main listening position"}
            ],
            "channels": [
                {
                    "name": speaker.name,
                    "output": speaker.output,
                    "kind": "sub" if speaker.is_sub else "satellite",
                    "group": speaker.group,
                    "spl_target_db": speaker.spl_target_db,
                    "enabled": speaker.enabled,
                    "position_m": list(speaker.position_m),
                    "sweep": sweep_for(speaker),
                    "notes": speaker.notes,
                }
                for speaker in self.layout.speakers
            ],
        }
        data.update(overrides)
        return Rig.from_mapping(data)

    def apply_logging(self, *, force: bool = False) -> Any:
        """Install this section's level/format for the whole process."""
        from .logging import setup_logging

        return setup_logging(
            self.logging.level,
            fmt=self.logging.format,
            filename=self.logging.file,
            module_levels=self.logging.module_levels,
            force=force,
        )

    def with_louder_subs(self, spl_target_db: float = 80.0) -> AppConfig:
        """Copy with every sub moved to ``spl_target_db`` (subs run hotter in REW)."""
        speakers = [
            s.model_copy(update={"spl_target_db": spl_target_db}) if s.is_sub else s
            for s in self.layout.speakers
        ]
        return self.model_copy(
            update={"layout": self.layout.model_copy(update={"speakers": speakers})}
        )

    def subset(self, names: Iterable[str]) -> AppConfig:
        """Copy with only the named speakers enabled (``minirew measure --channels``)."""
        wanted = {str(name) for name in names}
        unknown = wanted - set(self.layout.names)
        if unknown:
            raise ConfigError(
                f"unknown speaker(s): {', '.join(sorted(unknown))} "
                f"(layout {self.layout.name} has {', '.join(self.layout.names)})"
            )
        speakers = [
            s.model_copy(update={"enabled": s.name in wanted}) for s in self.layout.speakers
        ]
        return self.model_copy(
            update={"layout": self.layout.model_copy(update={"speakers": speakers})}
        )


def _format_validation_error(exc: ValidationError) -> str:
    """One readable line per pydantic error, keyed by the config path that broke."""
    lines = []
    for error in exc.errors():
        where = ".".join(str(part) for part in error["loc"]) or "<root>"
        message = str(error["msg"])
        # pydantic prefixes our own ValueError text with "Value error, ".
        if message.startswith("Value error, "):
            message = message[len("Value error, ") :]
        lines.append(f"{where}: {message}")
    return "; ".join(lines) or str(exc)


def _load_yaml(text: str, *, source: str) -> dict[str, Any]:
    try:
        import yaml
    except ImportError as exc:  # pragma: no cover - pyyaml is a dependency
        raise ConfigError(f"{source}: YAML support needs the pyyaml package") from exc
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"{source}: invalid YAML: {exc}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(f"{source}: expected a mapping at the top level")
    return cast(dict[str, Any], data)


# ---------------------------------------------------------------------------------
# Minimal TOML writer
# ---------------------------------------------------------------------------------


def _toml_scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(float(value))
    if isinstance(value, str):
        return json.dumps(value)
    raise ConfigError(f"cannot write a TOML value for {type(value).__name__}")


def _toml_inline(value: Any) -> str:
    if isinstance(value, bool | int | float | str):
        return _toml_scalar(value)
    if isinstance(value, Mapping):
        inner = ", ".join(f"{key} = {_toml_inline(v)}" for key, v in value.items())
        return "{" + inner + "}"
    if isinstance(value, list | tuple):
        return "[" + ", ".join(_toml_inline(item) for item in value) + "]"
    if value is None:
        return '""'
    raise ConfigError(f"cannot write a TOML value for {type(value).__name__}")


def dump_toml(data: Mapping[str, Any], *, header: str | None = None) -> str:
    """Write a nested mapping as TOML: scalars, ``[sections]``, ``[[arrays]]``.

    ``None`` values are skipped (TOML has no null) so a round trip through
    :meth:`AppConfig.load` keeps the meaning the model gave them.
    """
    lines: list[str] = []
    _dump_toml_body(data, prefix=(), lines=lines, header=header)
    return "\n".join(lines).strip() + "\n"


def _dump_toml_body(
    table: Mapping[str, Any],
    *,
    prefix: tuple[str, ...],
    lines: list[str],
    header: str | None = None,
) -> None:
    """Emit one table: its header, its scalars, then its sub-tables and arrays."""
    if header is not None:
        lines.append("")
        lines.append(header)
    scalars: list[tuple[str, Any]] = []
    tables: list[tuple[str, Mapping[str, Any]]] = []
    arrays: list[tuple[str, list[Mapping[str, Any]]]] = []
    for key, value in table.items():
        if isinstance(value, Mapping):
            tables.append((str(key), value))
        elif isinstance(value, list) and value and all(isinstance(item, Mapping) for item in value):
            arrays.append((str(key), list(value)))
        else:
            scalars.append((str(key), value))
    for key, value in scalars:
        lines.append(f"{key} = {_toml_inline(value)}")
    for key, sub in tables:
        _dump_toml_body(
            sub, prefix=prefix + (key,), lines=lines, header=f"[{'.'.join(prefix + (key,))}]"
        )
    for key, items in arrays:
        for item in items:
            _dump_toml_body(
                item,
                prefix=prefix + (key,),
                lines=lines,
                header=f"[[{'.'.join(prefix + (key,))}]]",
            )


# ---------------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------------


def load_config(
    path: str | Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
    search_paths: Sequence[str | Path] | None = None,
) -> AppConfig:
    """Load a config file, or fall back to the built-in defaults.

    Resolution order: the explicit ``path``, then ``$MINIREW_CONFIG``, then the
    :data:`DEFAULT_CONFIG_NAMES` files in the working directory.  Nothing found is not
    an error - the defaults describe the reference 5.2 rig.
    """
    environ = os.environ if env is None else env
    candidate = Path(path) if path else None
    if candidate is None and environ.get(ENV_CONFIG_PATH):
        candidate = Path(str(environ[ENV_CONFIG_PATH]))
        if not candidate.is_file():
            raise ConfigError(f"{ENV_CONFIG_PATH} points at a missing file: {candidate}")
    if candidate is None:
        roots = [Path.cwd()] if search_paths is None else [Path(p) for p in search_paths]
        for root in roots:
            for name in DEFAULT_CONFIG_NAMES:
                probe = root / name
                if probe.is_file():
                    candidate = probe
                    break
            if candidate is not None:
                break
    if candidate is None:
        return AppConfig.default()
    return AppConfig.load(candidate)


# ``source_path`` is set with ``model_copy`` after loading, so make sure the model is
# fully built before anything can construct it from a forward reference.
AppConfig.model_rebuild()
