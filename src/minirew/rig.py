"""The rig model: which output drives which speaker, at what level, measured where.

Everything hardware-specific that a measurement needs lives in one validated object
so the session, the trim solver and the identifier can be driven from a single file
(``minirew measure --rig rigs/ht52.toml``).  TOML is used because Python ships a
parser; JSON works too.

Layout of the reference rig (5 satellites + 2 subs on a miniDSP Flex HT, mic on an
UMIK-2 at the main listening position)::

    outputs 1-5 : L R C SL SR      (satellites, 100 Hz - 20 kHz sweeps, 75 dB SPL)
    outputs 6-7 : SubFront SubBack (subwoofers, 10 - 150 Hz sweeps, 75 dB SPL)
"""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .calibration import WEIGHTINGS, normalise_mic_model
from .errors import ConfigError, PlanningError
from .signals import DEFAULT_SWEEPS, SweepSpec
from .spl import ChannelTarget
from .transfer import normalize_smoothing
from .util import delay_ms_for_distance, unique

#: Channel kinds and their reference sweeps (REW workflow of record).
CHANNEL_KINDS = ("satellite", "sub", "full")


@dataclass
class MicPosition:
    """Where the microphone sat for one set of measurements."""

    name: str
    xyz_m: tuple[float, float, float] = (0.0, 0.0, 1.1)
    note: str = ""

    #: Coordinates are metres, x to the right, y towards the front wall, z up, all
    #: relative to the main listening position (the origin).

    def __post_init__(self) -> None:
        if not self.name:
            raise ConfigError("mic position needs a name")
        self.xyz_m = tuple(float(v) for v in self.xyz_m)  # type: ignore[assignment]
        if len(self.xyz_m) != 3:
            raise ConfigError(f"mic position {self.name}: xyz_m needs 3 values, got {self.xyz_m}")
        # A rig file may leave the note out; keep it a plain string either way so
        # round-tripping through JSON/TOML cannot change the value.
        self.note = "" if self.note is None else str(self.note)

    @property
    def height_m(self) -> float:
        return float(self.xyz_m[2])

    def distance_to(self, other: Sequence[float]) -> float:
        a = np_l2(self.xyz_m)
        b = np_l2(tuple(float(v) for v in other))
        return float(math.dist(a, b))

    @classmethod
    def from_mapping(cls, data: dict[str, Any]) -> MicPosition:
        name = str(data.get("name") or "pos")
        xyz = data.get("xyz_m") or data.get("xyz") or (0.0, 0.0, 1.1)
        xyz = tuple(float(v) for v in xyz)
        if len(xyz) == 2:
            xyz = (xyz[0], xyz[1], 1.1)
        if len(xyz) != 3:
            raise ConfigError(f"mic position {name!r} needs 2 or 3 coordinates")
        return cls(name=name, xyz_m=xyz, note=str(data.get("note", "")))

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "xyz_m": [float(v) for v in self.xyz_m],
            "note": self.note or None,
        }


_TOML_HEADER = """\
# minirew rig file.
# Distances are metres with the origin at the main listening position:
# +x right, +y towards the front wall, +z up.
# Levels follow the workflow of record: -20 dBFS sweeps at 75 dB SPL, satellites
# 100 Hz - 20 kHz, subwoofers 10 - 150 Hz.
"""


def _toml_value(value: Any) -> str:
    """A TOML literal for a scalar, a string or a list of scalars."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml_value(item) for item in value) + "]"
    if isinstance(value, float):
        return f"{value:g}"
    return str(value)


@dataclass
class ChannelSpec:
    """One Flex HT output and the speaker it drives."""

    name: str
    output: int
    kind: str = "satellite"
    group: str = "mains"
    spl_target_db: float = 75.0
    enabled: bool = True
    sweep: SweepSpec | None = None
    position_m: tuple[float, float, float] | None = None
    notes: str = ""

    def __post_init__(self) -> None:
        if not self.name:
            raise ConfigError("channel needs a name")
        if int(self.output) < 1:
            raise ConfigError(
                f"channel {self.name}: output must be >= 1 (physical output numbers are 1-based)"
            )
        self.output = int(self.output)
        if self.kind not in CHANNEL_KINDS:
            raise ConfigError(f"channel {self.name}: kind must be one of {CHANNEL_KINDS}")

    @property
    def output_index(self) -> int:
        """Zero-based index into a playback buffer."""
        return self.output - 1

    def default_sweep(self) -> SweepSpec:
        return self.sweep or DEFAULT_SWEEPS[self.kind]

    @property
    def band_hz(self) -> tuple[float, float]:
        spec = self.default_sweep()
        return spec.low_hz, spec.high_hz

    @property
    def is_sub(self) -> bool:
        return self.kind == "sub"

    def to_target(self) -> ChannelTarget:
        return ChannelTarget(channel=self.name, target_spl_db=self.spl_target_db, group=self.group)

    @classmethod
    def from_mapping(cls, data: dict[str, Any]) -> ChannelSpec:
        sweep = data.get("sweep")
        kind = str(data.get("kind", "satellite"))
        return cls(
            name=str(data["name"]),
            output=int(data["output"]),
            kind=kind,
            group=str(data.get("group", "mains" if kind != "sub" else "subs")),
            spl_target_db=float(data.get("spl_target_db", 75.0)),
            enabled=bool(data.get("enabled", True)),
            # A partial ``sweep`` table edits the kind's reference sweep, it does not replace
            # it: writing ``sweep = { level_dbfs = -30 }`` on a sub to measure it quieter must
            # keep 10-150 Hz rather than inherit ``SweepSpec()``'s satellite band.
            sweep=None
            if sweep is None
            else SweepSpec.from_mapping(dict(sweep), base=DEFAULT_SWEEPS.get(kind)),
            position_m=None
            if data.get("position_m") is None
            else tuple(float(v) for v in data["position_m"]),  # type: ignore[arg-type]
            notes=str(data.get("notes", "")),
        )

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "output": self.output,
            "kind": self.kind,
            "group": self.group,
            "spl_target_db": self.spl_target_db,
            "enabled": self.enabled,
            "sweep": None if self.sweep is None else self.sweep.to_json_dict(),
            "position_m": None if self.position_m is None else list(self.position_m),
            "notes": self.notes or "",
        }


@dataclass
class Rig:
    """A validated measurement rig."""

    name: str = "ht52"
    samplerate: int = 48_000
    blocksize: int = 256
    output_device: str | None = "Flex HT"
    input_device: str | None = "UMIK-2"
    input_channels: int = 1
    mic_capsule: str = "left"
    mic_model: str = "umik2"
    calibration_file: str | None = None
    spl_weighting: str = "c"
    spl_time_weight: str = "slow"
    smoothing: tuple[str, ...] = ("1/12", "1/6", "1/3")
    alignment: str = "self"
    #: Playback output (1-based, like ``channels[].output``) that also feeds the
    #: capture's timing reference, e.g. the Flex HT's analogue loopback.
    reference_output: int | None = None
    #: Capture channel (1-based: 2 = the UMIK-2's second input) carrying that reference.
    reference_input_channel: int | None = None
    input_latency_correction_s: float = 0.0
    ir_length_s: float = 0.4
    ir_pre_roll_s: float = 0.002
    arrival_threshold_db: float = 20.0
    window_flat_s: float | None = None
    window_taper_s: float = 0.05
    min_snr_db: float = 20.0
    clip_retry_step_db: float = 6.0
    max_clip_retries: int = 2
    noise_floor_s: float = 0.5
    positions: list[MicPosition] = field(default_factory=lambda: reference_positions())
    channels: list[ChannelSpec] = field(default_factory=lambda: list(default_channels()))
    notes: str = ""
    #: Where this rig was loaded from, if anywhere.  Bookkeeping, not measurement:
    #: excluded from equality and from the serialised form on purpose.
    meta_path: Path | None = field(default=None, compare=False, repr=False)

    # -- loading ------------------------------------------------------------

    @classmethod
    def from_mapping(cls, data: dict[str, Any]) -> Rig:
        data = dict(data)
        raw_channels = data.pop("channels", None)
        if raw_channels is None:
            channels = default_channels()
        else:
            channels = [
                c if isinstance(c, ChannelSpec) else ChannelSpec.from_mapping(dict(c))
                for c in raw_channels
            ]
        raw_positions = data.pop("positions", None)
        if raw_positions is None:
            positions = reference_positions()
        else:
            positions = [
                p if isinstance(p, MicPosition) else MicPosition.from_mapping(dict(p))
                for p in raw_positions
            ]
        smoothing = data.pop("smoothing", ["1/12", "1/6", "1/3"])
        if isinstance(smoothing, str):
            smoothing = [smoothing]
        known = set(cls.__dataclass_fields__)
        unknown = set(data) - known
        if unknown:
            raise ConfigError(f"unknown rig option(s): {sorted(unknown)}")
        rig = cls(
            channels=channels,
            positions=positions,
            smoothing=tuple(str(s) for s in smoothing),
            **data,
        )
        rig.validate()
        return rig

    @classmethod
    def load(cls, path: str | Path) -> Rig:
        path = Path(path)
        text = path.read_text(encoding="utf-8")
        if path.suffix.lower() in (".toml", ""):
            import tomllib

            data = tomllib.loads(text)
        elif path.suffix.lower() == ".json":
            data = json.loads(text)
        else:
            try:
                import tomllib

                data = tomllib.loads(text)
            except Exception:  # noqa: BLE001 - fall back to JSON
                data = json.loads(text)
        rig = cls.from_mapping(data)
        rig.meta_path = path
        return rig

    def save(self, path: str | Path) -> Path:
        """Write the rig as TOML (``.toml``) or JSON (anything else).

        TOML is the format the shipped ``rigs/*.toml`` files use, so an operator can
        round-trip the file they actually edit:
        ``Rig.load('mine.toml').with_more_bass().save('mine.toml')``.
        """
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        text = (
            self.to_toml()
            if path.suffix.lower() in (".toml", ".tml")
            else json.dumps(self.to_json_dict(), indent=2) + "\n"
        )
        path.write_text(text, encoding="utf-8")
        return path

    def to_toml(self) -> str:
        """TOML text for this rig, grouped and commented for a human editor."""
        scalars = {
            "name": self.name,
            "samplerate": int(self.samplerate),
            "blocksize": int(self.blocksize),
            "output_device": self.output_device,
            "input_device": self.input_device,
            "input_channels": int(self.input_channels),
            "mic_capsule": self.mic_capsule,
            "mic_model": self.mic_model,
            "calibration_file": self.calibration_file or "",
            "spl_weighting": self.spl_weighting,
            "spl_time_weight": self.spl_time_weight,
            "smoothing": list(self.smoothing),
            "alignment": self.alignment,
            "input_latency_correction_s": float(self.input_latency_correction_s),
            "ir_length_s": float(self.ir_length_s),
            "ir_pre_roll_s": float(self.ir_pre_roll_s),
            "arrival_threshold_db": float(self.arrival_threshold_db),
            "min_snr_db": float(self.min_snr_db),
            "noise_floor_s": float(self.noise_floor_s),
            "clip_retry_step_db": float(self.clip_retry_step_db),
            "max_clip_retries": int(self.max_clip_retries),
        }
        if self.reference_output is not None:
            scalars["reference_output"] = int(self.reference_output)
        if self.reference_input_channel is not None:
            scalars["reference_input_channel"] = int(self.reference_input_channel)
        if self.notes:
            scalars["notes"] = self.notes
        lines = [_TOML_HEADER]
        for key, value in scalars.items():
            lines.append(f"{key} = {_toml_value(value)}")
        for position in self.positions:
            lines.append("\n[[positions]]")
            lines.append(f'name = "{position.name}"')
            lines.append(f"xyz_m = {_toml_value(list(position.xyz_m))}")
            if position.note:
                lines.append(f'note = "{position.note}"')
        for channel in self.channels:
            lines.append("\n[[channels]]")
            lines.append(f'name = "{channel.name}"')
            lines.append(f"output = {int(channel.output)}")
            lines.append(f'kind = "{channel.kind}"')
            if channel.group:
                lines.append(f'group = "{channel.group}"')
            lines.append(f"spl_target_db = {float(channel.spl_target_db):g}")
            if not channel.enabled:
                lines.append("enabled = false")
            if channel.position_m is not None:
                lines.append(f"position_m = {_toml_value(list(channel.position_m))}")
            if channel.sweep is not None:
                spec = channel.sweep
                inline = ", ".join(
                    f"{key} = {value:g}"
                    for key, value in (
                        ("fstart", spec.fstart),
                        ("fend", spec.fend),
                        ("duration_s", spec.duration_s),
                        ("level_dbfs", spec.level_dbfs),
                    )
                )
                lines.append(f"sweep = {{ {inline} }}")
            if channel.notes:
                lines.append(f'notes = "{channel.notes}"')
        return "\n".join(lines) + "\n"

    # -- queries ------------------------------------------------------------

    def validate(self) -> None:
        if self.samplerate < 8_000:
            raise ConfigError("samplerate must be >= 8000")
        if self.samplerate > 192_000:
            raise ConfigError("samplerate above 192000 is not supported")
        names = [c.name for c in self.channels]
        if len(names) != len(set(names)):
            raise ConfigError(f"duplicate channel names: {names}")
        outputs = [c.output for c in self.channels if c.enabled]
        if len(outputs) != len(set(outputs)):
            raise ConfigError(f"two enabled channels share a Flex HT output: {outputs}")
        if not self.enabled_channels:
            raise ConfigError("no enabled channels")
        pos_names = [p.name for p in self.positions]
        if len(pos_names) != len(set(pos_names)):
            raise ConfigError(f"duplicate mic position names: {pos_names}")
        # The mic model is not cosmetic: it is what turns dBFS into pascals (see
        # `calibration.MIC_MODELS`), so an unrecognised value would otherwise surface as a
        # ValueError from deep inside a measurement instead of a config error naming the key.
        try:
            self.mic_model = normalise_mic_model(self.mic_model)
        except ValueError as exc:
            raise ConfigError(str(exc)) from exc
        if self.mic_capsule not in ("left", "right", "first", "mean"):
            raise ConfigError(
                f"mic_capsule must be left/right/first/mean, got {self.mic_capsule!r}"
            )
        if self.spl_weighting not in WEIGHTINGS:
            raise ConfigError(
                f"spl_weighting must be one of {WEIGHTINGS}, got {self.spl_weighting!r}"
            )
        if self.spl_time_weight not in ("fast", "slow"):
            raise ConfigError(f"spl_time_weight must be fast or slow, got {self.spl_time_weight!r}")
        for label in self.smoothing:
            if normalize_smoothing(label) is None and str(label).lower() not in (
                "none",
                "off",
                "raw",
            ):
                raise ConfigError(
                    f"bad smoothing label {label!r}; expected e.g. '1/6', 6 or 'none'"
                )
        if not str(self.output_device or "").strip() or not str(self.input_device or "").strip():
            raise ConfigError(
                "output_device and input_device must be named (see `minirew devices`)"
            )
        if not (0.0 <= self.input_latency_correction_s < 1.0):
            raise ConfigError("input_latency_correction_s must be a latency in seconds, 0 <= x < 1")
        if self.input_channels < 1:
            raise ConfigError("input_channels must be >= 1")
        if (
            self.mic_capsule in ("left", "right", "first")
            and self.reference_input_channel is not None
            and not 1 <= int(self.reference_input_channel) <= int(self.input_channels)
        ):
            raise ConfigError("reference_input_channel is outside the capture channel count")
        for channel in self.channels:
            low, high = channel.band_hz
            if high >= self.samplerate / 2.0:
                raise ConfigError(f"channel {channel.name}: sweep top {high} Hz is above Nyquist")
            if low <= 0:
                raise ConfigError(f"channel {channel.name}: sweep bottom must be > 0 Hz")

    @property
    def enabled_channels(self) -> list[ChannelSpec]:
        return [c for c in self.channels if c.enabled]

    @property
    def channel_names(self) -> list[str]:
        return [c.name for c in self.enabled_channels]

    @property
    def position_names(self) -> list[str]:
        return [p.name for p in self.positions]

    def channel(self, name: str) -> ChannelSpec:
        for channel in self.channels:
            if channel.name == name:
                return channel
        raise PlanningError(
            f"unknown channel {name!r}; known: {', '.join(c.name for c in self.channels)}"
        )

    def position(self, name: str) -> MicPosition:
        for position in self.positions:
            if position.name == name:
                return position
        raise PlanningError(
            f"unknown mic position {name!r}; known: {', '.join(p.name for p in self.positions)}"
        )

    def select_channels(self, names: Sequence[str] | None) -> list[ChannelSpec]:
        """``None``/``['all']`` means every enabled channel; commas are split."""
        if names is None:
            return self.enabled_channels
        flat: list[str] = []
        for name in names:
            flat.extend(part.strip() for part in str(name).split(",") if part.strip())
        if not flat or any(n.lower() == "all" for n in flat):
            return self.enabled_channels
        out = [self.channel(n) for n in flat]
        disabled = [c.name for c in out if not c.enabled]
        if disabled:
            raise PlanningError(f"channel(s) disabled in the rig file: {', '.join(disabled)}")
        return out

    def select_positions(self, names: Sequence[str] | None) -> list[MicPosition]:
        if names is None:
            return self.positions
        flat: list[str] = []
        for name in names:
            flat.extend(part.strip() for part in str(name).split(",") if part.strip())
        if not flat or any(n.lower() == "all" for n in flat):
            return self.positions
        return [self.position(n) for n in unique(flat)]

    def targets(self, channels: Sequence[ChannelSpec] | None = None) -> list[ChannelTarget]:
        return [c.to_target() for c in (channels or self.enabled_channels)]

    def output_channel_count(self) -> int:
        """How many playback channels the backend must open."""
        used = [c.output for c in self.channels]
        if self.reference_output is not None:
            used.append(self.reference_output)
        return max(used, default=2)

    def sweep_for(self, channel: ChannelSpec) -> SweepSpec:
        return channel.default_sweep()

    def predicted_delays_ms(
        self, position: MicPosition, channels: Sequence[ChannelSpec] | None = None
    ):
        """Direct-sound delay per channel from the rig geometry (identification prior)."""
        out: dict[str, float] = {}
        for channel in channels or self.enabled_channels:
            if channel.position_m is None:
                continue
            out[channel.name] = delay_ms_for_distance(position.distance_to(channel.position_m))
        return out

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "samplerate": self.samplerate,
            "blocksize": self.blocksize,
            "output_device": self.output_device,
            "input_device": self.input_device,
            "input_channels": self.input_channels,
            "mic_capsule": self.mic_capsule,
            "mic_model": self.mic_model,
            "calibration_file": self.calibration_file or "",
            "spl_weighting": self.spl_weighting,
            "spl_time_weight": self.spl_time_weight,
            "smoothing": list(self.smoothing),
            "alignment": self.alignment,
            "reference_output": self.reference_output,
            "reference_input_channel": self.reference_input_channel,
            "input_latency_correction_s": self.input_latency_correction_s,
            "ir_length_s": self.ir_length_s,
            "ir_pre_roll_s": self.ir_pre_roll_s,
            "arrival_threshold_db": self.arrival_threshold_db,
            "window_flat_s": self.window_flat_s,
            "window_taper_s": self.window_taper_s,
            "min_snr_db": self.min_snr_db,
            "clip_retry_step_db": self.clip_retry_step_db,
            "max_clip_retries": self.max_clip_retries,
            "noise_floor_s": self.noise_floor_s,
            "positions": [p.to_json_dict() for p in self.positions],
            "channels": [c.to_json_dict() for c in self.channels],
            "notes": self.notes or "",
        }

    def summary(self) -> str:
        subs = sum(1 for c in self.enabled_channels if c.is_sub)
        mains = len(self.enabled_channels) - subs
        return (
            f"rig {self.name}: {mains} satellite(s) + {subs} sub(s) @ {self.samplerate} Hz, "
            f"{len(self.positions)} mic position(s), mic {self.input_device} "
            f"({self.input_channels} ch, {self.mic_capsule} capsule)"
        )


def np_l2(values: Sequence[float]) -> tuple[float, ...]:
    """Tiny helper so :meth:`MicPosition.distance_to` stays readable."""
    return tuple(float(v) for v in values)


def default_channels() -> list[ChannelSpec]:
    """The reference 5.2 rig: 5 satellites + SubFront/SubBack on a Flex HT.

    Speaker coordinates follow the convention documented on :class:`MicPosition`
    (origin at the main listening position, +x right, +y towards the front wall).
    """
    return [
        ChannelSpec("L", 1, "satellite", "mains", 75.0, position_m=(-1.5, 2.6, 0.9)),
        ChannelSpec("R", 2, "satellite", "mains", 75.0, position_m=(1.5, 2.6, 0.9)),
        ChannelSpec("C", 3, "satellite", "center", 75.0, position_m=(0.0, 2.7, 0.9)),
        ChannelSpec("SL", 4, "satellite", "surround", 75.0, position_m=(-2.9, -1.2, 0.9)),
        ChannelSpec("SR", 5, "satellite", "surround", 75.0, position_m=(2.9, -1.2, 0.9)),
        ChannelSpec("SubFront", 6, "sub", "subs", 75.0, position_m=(-2.2, 3.0, 0.0)),
        ChannelSpec("SubBack", 7, "sub", "subs", 75.0, position_m=(2.7, -2.4, 0.0)),
    ]


def reference_positions() -> list[MicPosition]:
    """Multi-position set used by the multi-position measurements."""
    return [
        MicPosition("mlp", (0.0, 0.0, 1.1), "main listening position"),
        MicPosition("left", (-0.6, 0.0, 1.1), "0.6 m left of MLP"),
        MicPosition("right", (0.6, 0.0, 1.1), "0.6 m right of MLP"),
    ]


def reference_rig(**overrides: Any) -> Rig:
    """The default rig, optionally with fields overridden (used by tests and demos)."""
    data: dict[str, Any] = {"name": "ht52"}
    data.update(overrides)
    return Rig.from_mapping(data)


__all__ = [
    "CHANNEL_KINDS",
    "ChannelSpec",
    "MicPosition",
    "Rig",
    "default_channels",
    "reference_positions",
    "reference_rig",
]
