"""Write a Flex HT settings XML out of an optimiser plan (``mini-yyl.4``).

``config_io`` reads a preset and writes back what it read; ``biquads`` designs the words
that go inside a ``<filter>`` slot.  This module is the half that decides **what to
write**: it takes a :class:`WritePlan` - the optimiser's per-output PEQ list (freq/Q/gain),
delays in ms, output trims in dB and a bass-management plan (LR4 cutoffs per output plus
which outputs are the subs) - applies it to a template
:class:`~minirew.minidsp.config_io.DeviceConfig`, and hands back the bytes of a complete
file that the desktop app will load.

    from minirew.minidsp.config_write import write_plan

    report = write_plan("template.xml", "plan.toml", "out.xml")
    print(report.summary())

The rules it keeps, all of them ``docs/minidsp-xml.md``:

* **only the rewritable half of the word map is touched** (doc §8).  Gains, delays, the
  compressor scalars, the ten PEQ slots and the two crossover slots per output are
  written; status words, meters, mixer cells, polarity cells, the ``BM_BPF_ALL_*``
  template pair, the labels and every other address are copied through byte for byte.
* **both children come from one computation** (doc §9 rule 2):
  :func:`minirew.minidsp.biquads.coeffs_to_hex_and_dec` for a filter, and a value rounded
  to the family's print resolution for a scalar, so ``dec`` and ``hex`` cannot disagree and
  ``f32hex(float(dec)) == hex`` holds (doc §6).
* **``<bypass>0</bypass>`` means applied** (doc §7).  A filter the plan asks for is written
  ``bypass=0``; a slot the plan does not fill is switched to ``bypass=1`` *without touching
  its coefficients*, which is how the fixtures park a filter (``PEQ_1_4`` has carried its
  -8.5 dB cut through three presets).
* **status words are never re-derived** (doc §8, ADR 8): the writer flips ``<bypass>`` on a
  filter and leaves every ``*_status`` item exactly as the template had it.
* **the mixers stay empty** (doc §10): every ``BM_Mixer_*``/``Out_Mixer_*`` cell is
  ``00000000`` in every reference preset, so a plan expresses sub routing as *which
  outputs carry an LR4 pair, what their bass-management gain is, and which slot of the
  pair is parked* - not as matrix cells nobody has seen filled.
* **``lastsaved`` is restamped when anything changed and ``timestamp`` is left alone**
  unless the plan explicitly restamps it (doc §9 rule 6, doc §1).

Refusal, not truncation
-----------------------
A plan that cannot be honoured is refused with every problem listed and what to do about
it, because a silently-truncated preset is a room that sounds wrong for a week:

===========================  ==================================  =========================
quantity                     range                               outside it
===========================  ==================================  =========================
PEQ slots per output         ``limits.peq_slots_per_output``     refuse (or keep the
                                (the device's ten)               strongest, if asked)
PEQ boost summed per output  ``<= limits.headroom_db``           refuse (HeadroomExceeded)
PEQ frequency                ``limits.peq_freq_hz``              refuse (a clamped corner
                                                                  is a different filter)
PEQ Q                        ``limits.peq_q``                    refuse (same reason)
PEQ gain                     ``limits.peq_gain_db``              clamp + warn
output trim                  ``limits.trim_db``                  clamp + warn
delay                        ``0 .. limits.max_delay_ms``        refuse if negative (the
                                                                  word is unsigned), clamp
                                                                  + warn if over the top
crossover corner             above 0 and below Nyquist           refuse (biquads refuses)
crossover slot               ``1`` or ``5`` only (doc §2.2)      refuse
crossover passband vs slot   ``_1`` low-pass, ``_5`` high-pass   warn (doc §10 is a habit,
                                                                 not a rule)
===========================  ==================================  =========================

A warning is written for everything the writer changed on its own way past a limit, and the
:class:`WriteReport` carries the list so a CLI or an HTTP layer can print it.
"""

from __future__ import annotations

import json
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from ..errors import (
    BiquadDesignError,
    HeadroomExceededError,
    SettingsPlanError,
    SettingsXmlError,
)
from . import biquads as bq
from .config_io import (
    CROSSOVER_SLOT_INDICES,
    GAIN_DECIMALS,
    PEQ_SLOTS_PER_OUTPUT,
    Biquad,
    DeviceConfig,
    f32hex,
    hexf32,
    loads,
    ms_to_samples,
    parse,
    samples_to_ms,
)
from .headroom import (
    HeadroomPolicy,
    HeadroomReport,
    budget_from_plan_on_template,
)

if TYPE_CHECKING:  # pragma: no cover - typing only, keeps pydantic out of this package
    from ..config import AppConfig, OptimizerLimits

__all__ = [
    "BASS_MANAGEMENT_GAIN_DB",
    "CROSSOVER_FAMILIES",
    "DEFAULT_CROSSOVER_HZ",
    "DEFAULT_MAX_DELAY_MS",
    "PLAN_SCHEMA_VERSION",
    "PEQ_ELEMENT",
    "Change",
    "ChannelPlan",
    "CrossoverPlan",
    "HeadroomPolicy",
    "HeadroomReport",
    "PeqPlan",
    "Resolution",
    "WriteLimits",
    "WritePlan",
    "WriteReport",
    "apply_plan",
    "headroom_problems",
    "load_plan",
    "load_plan_text",
    "resolve_plan",
    "validate_plan",
    "write_plan",
]

#: Plans carry a schema number so a later format change can say which one it reads.
PLAN_SCHEMA_VERSION: Final = 1
#: What :class:`~minirew.minidsp.config_io.DeviceConfig.set_gain_db` prints, rounded to.
DEFAULT_CROSSOVER_HZ: Final = 100.0
#: Every reference preset carries -10 dB on each bass-managed output (doc §4.1).
BASS_MANAGEMENT_GAIN_DB: Final = -10.0
#: A sanity bound, not a hardware one: ``Delay_*`` is an unsigned sample count (doc §3),
#: so the word itself allows hours.  A delay past a second is a plan that lost its
#: alignment reference, which is worth a warning rather than a preset nobody understands.
DEFAULT_MAX_DELAY_MS: Final = 1000.0
#: The two slot families a crossover can be written into, and the element name each builds.
CROSSOVER_FAMILIES: Final[dict[str, str]] = {"BM_BPF": "BM_BPF", "BPF": "BPF"}
#: ``family -> name prefix`` for the PEQ slots of one output.
PEQ_ELEMENT: Final = "PEQ"
#: Passbands, keyed the way a plan spells them and the way ``biquads`` does.
_SLOT_PASSBAND: Final[dict[int, str]] = {1: "lowpass", 5: "highpass"}
#: ``[[channel]]`` is the TOML spelling, ``channels`` the JSON one; both are accepted.
_CHANNEL_KEYS: Final[tuple[str, ...]] = ("channel", "channels")
_TRUE: Final[frozenset[str]] = frozenset({"1", "true", "yes", "on"})
_FALSE: Final[frozenset[str]] = frozenset({"0", "false", "no", "off"})


# =================================================================================
# the plan
# =================================================================================


def _number(value: Any, *, where: str, integer: bool = False) -> float:
    """A plan number, with the key that produced it in the message."""
    if isinstance(value, bool) or value is None:
        raise SettingsPlanError(f"{where}: expected a number, found {value!r}")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise SettingsPlanError(f"{where}: expected a number, found {value!r}") from None
    if not number == number or number in (float("inf"), float("-inf")):
        raise SettingsPlanError(f"{where}: expected a finite number, found {value!r}")
    if integer and number != int(number):
        raise SettingsPlanError(f"{where}: expected a whole number, found {value!r}")
    return int(number) if integer else number


def _flag(value: Any, *, where: str) -> bool:
    """A plan boolean, spelled however the operator likes."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str) and value.strip().lower() in _TRUE | _FALSE:
        return value.strip().lower() in _TRUE
    raise SettingsPlanError(f"{where}: expected a yes/no value, found {value!r}")


def _outputs(value: Any, *, where: str) -> tuple[int, ...]:
    """A list of output numbers (TOML arrays and YAML sequences both arrive as lists)."""
    if isinstance(value, int | str):
        value = [value]
    if not isinstance(value, Iterable):
        raise SettingsPlanError(f"{where}: expected a list of output numbers, found {value!r}")
    return tuple(
        int(_number(item, where=f"{where}[{index}]", integer=True))
        for index, item in enumerate(value)
    )


def _mapping(value: Any, *, where: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise SettingsPlanError(f"{where}: expected a table, found {type(value).__name__}")
    return value


@dataclass(frozen=True, slots=True)
class PeqPlan:
    """One peaking filter for one output: the optimiser's ``(freq, Q, gain)`` triple."""

    freq_hz: float
    q: float
    gain_db: float
    #: ``True`` parks the slot (``bypass=1``) instead of putting it in the path (doc §7).
    bypass: bool = False
    #: The ``<type>`` to write; ``PK`` is the only rebuildable one a PEQ slot knows (doc §6.3).
    filter_type: str = "PK"

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any], *, where: str) -> PeqPlan:
        gain_keys = ("gain_db", "gain", "boost_db", "boost")
        freq_keys = ("freq_hz", "freq", "frequency_hz")
        try:
            gain = next(data[key] for key in gain_keys if key in data)
            freq = next(data[key] for key in freq_keys if key in data)
        except StopIteration:
            raise SettingsPlanError(
                f"{where}: a PEQ filter needs a frequency and a gain, e.g. "
                f"freq_hz = 158.0, q = 0.7, gain_db = -8.5 (found {sorted(data)!r})"
            ) from None
        plan = cls(
            freq_hz=_number(freq, where=f"{where}.{freq_keys[0]}"),
            q=_number(data.get("q", 0.7), where=f"{where}.q"),
            gain_db=_number(gain, where=f"{where}.{gain_keys[0]}"),
            bypass=_flag(data.get("bypass", False), where=f"{where}.bypass"),
            filter_type=str(data.get("type", data.get("filter_type", "PK"))),
        )
        problems = plan.problems(where)
        if problems:
            raise SettingsPlanError(
                f"{where}: refused, {len(problems)} problem(s)", problems=list(problems)
            )
        return plan

    def problems(self, where: str = "peq") -> tuple[str, ...]:
        """Why this filter cannot be designed at all (the range checks are elsewhere)."""
        problems: list[str] = []
        if self.freq_hz <= 0.0:
            problems.append(f"{where}: frequency must be above 0 Hz, found {self.freq_hz:g}")
        if self.q <= 0.0:
            problems.append(f"{where}: Q must be above 0, found {self.q:g}")
        if self.filter_type not in bq.FILTER_TYPES or bq.spec_of(self.filter_type).family != (
            "peaking"
        ):
            problems.append(
                f"{where}: filter type {self.filter_type!r} cannot go in a PEQ slot;"
                " 'PK' is the one the device derives from freq/Q/gain (doc §6.3)"
            )
        return tuple(problems)

    @property
    def boost_db(self) -> float:
        """The RBJ ``boost`` name, for callers that think in it."""
        return self.gain_db

    def to_mapping(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "freq_hz": self.freq_hz,
            "q": self.q,
            "gain_db": self.gain_db,
            "type": self.filter_type,
        }
        if self.bypass:
            out["bypass"] = True
        return out


@dataclass(frozen=True, slots=True)
class CrossoverPlan:
    """One 20-word crossover slot: a 4th-order LR/BW corner, or just a flag change.

    ``slot`` is the sparse index the format has (1 or 5, doc §2.2) and ``family`` says
    which family to write it into - ``BM_BPF`` (the bass-management pair, the default) or
    ``BPF`` (the output's own parametric pair).  Leaving ``filter_type`` empty writes the
    ``<bypass>`` flag only and keeps the slot's coefficients, which is how a plan parks a
    crossover the template already holds (doc §7).
    """

    slot: int = CROSSOVER_SLOT_INDICES[0]
    filter_type: str | None = "LRLPF_4"
    freq_hz: float | None = None
    bypass: bool = False
    family: str = "BM_BPF"

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any], *, where: str) -> CrossoverPlan:
        plan = cls(
            slot=int(_number(data.get("slot", 1), where=f"{where}.slot", integer=True)),
            filter_type=(
                None
                if data.get("type") is None and data.get("filter_type") is None
                else str(data.get("type", data.get("filter_type")))
            ),
            freq_hz=(
                None
                if data.get("freq_hz") is None and data.get("freq") is None
                else _number(data.get("freq_hz", data.get("freq")), where=f"{where}.freq_hz")
            ),
            bypass=_flag(data.get("bypass", False), where=f"{where}.bypass"),
            family=str(data.get("family", "BM_BPF")).upper(),
        )
        problems = plan.problems(where)
        if problems:
            raise SettingsPlanError(
                f"{where}: refused, {len(problems)} problem(s)", problems=list(problems)
            )
        return plan

    def problems(self, where: str = "crossover") -> tuple[str, ...]:
        problems: list[str] = []
        if self.slot not in CROSSOVER_SLOT_INDICES:
            problems.append(
                f"{where}: crossover slot {self.slot} does not exist; only"
                f" {' and '.join(str(index) for index in CROSSOVER_SLOT_INDICES)} are"
                " allocated (doc §2.2)"
            )
        if self.family not in CROSSOVER_FAMILIES:
            problems.append(
                f"{where}: family {self.family!r} is not one of"
                f" {', '.join(sorted(CROSSOVER_FAMILIES))}"
            )
        if self.filter_type is not None:
            try:
                spec = bq.spec_of(self.filter_type, slot=where)
            except SettingsXmlError as exc:
                problems.append(f"{where}: {exc}")
            else:
                if spec.slot_words != bq.CROSSOVER_SLOT_WORDS:
                    problems.append(
                        f"{where}: {self.filter_type!r} is not a crossover type"
                        " (it does not fill a 20-word slot)"
                    )
            if self.freq_hz is None:
                problems.append(f"{where}: a crossover needs a freq_hz to design from")
        return tuple(problems)

    def element(self, output: int) -> str:
        """The ``<filter>`` name this plan writes on an output."""
        prefix = CROSSOVER_FAMILIES.get(self.family, "BM_BPF")
        return f"{prefix}_{output}_{self.slot}"

    @property
    def passband(self) -> str:
        """``lowpass``/``highpass`` of the type, or ``""`` for a flag-only change."""
        if self.filter_type is None:
            return ""
        return bq.spec_of(self.filter_type).passband

    def to_mapping(self) -> dict[str, Any]:
        out: dict[str, Any] = {"slot": self.slot, "family": self.family}
        if self.filter_type is not None:
            out["type"] = self.filter_type
        if self.freq_hz is not None:
            out["freq_hz"] = self.freq_hz
        if self.bypass:
            out["bypass"] = True
        return out


@dataclass(frozen=True, slots=True)
class ChannelPlan:
    """What a plan asks for on one output.

    ``None`` means "the plan says nothing about this", i.e. leave the template's PEQ block
    / crossover pair / gain / delay exactly as it is.  An empty ``peq`` tuple is the
    opposite: it owns the block and empties it, which is what a plan that decided a
    satellite needs no correction has to be able to say.
    """

    output: int
    gain_db: float | None = None
    delay_ms: float | None = None
    peq: tuple[PeqPlan, ...] | None = None
    crossovers: tuple[CrossoverPlan, ...] | None = None
    bm_gain_db: float | None = None

    @property
    def boost_db(self) -> float:
        """Summed *positive* PEQ gain - the number the headroom budget is about.

        A cut adds nothing, and a slot the plan parks adds nothing either: its coefficients
        are in the file but not in the signal path (doc §7).
        """
        if self.peq is None:
            return 0.0
        return sum(0.0 if filt.bypass else max(0.0, filt.gain_db) for filt in self.peq)

    def problems(self) -> tuple[str, ...]:
        where = f"channel {self.output}"
        problems: list[str] = []
        if not 1 <= self.output <= 8:
            problems.append(f"{where}: a Flex HT drives outputs 1..8")
        for entry in self.peq or ():
            problems.extend(entry.problems(f"{where} peq {entry.freq_hz:g} Hz"))
        for cross in self.crossovers or ():
            problems.extend(cross.problems(f"{where} crossover slot {cross.slot}"))
        return tuple(problems)

    def to_mapping(self) -> dict[str, Any]:
        out: dict[str, Any] = {"output": self.output}
        for key, value in (
            ("gain_db", self.gain_db),
            ("delay_ms", self.delay_ms),
            ("bm_gain_db", self.bm_gain_db),
        ):
            if value is not None:
                out[key] = value
        if self.peq is not None:
            out["peq"] = [entry.to_mapping() for entry in self.peq]
        if self.crossovers is not None:
            out["crossover"] = [entry.to_mapping() for entry in self.crossovers]
        return out


@dataclass(frozen=True, slots=True)
class WritePlan:
    """A whole file's worth of instructions: per-output plans and the stamp policy."""

    channels: tuple[ChannelPlan, ...] = ()
    #: Restamp ``<lastsaved>`` (epoch ms, UTC) when the plan changed anything (doc §9.6).
    refresh_lastsaved: bool = True
    #: Bump the device's ``<timestamp>`` too.  Off by default: doc §9 rule 6 says the
    #: counter is the device's own, and doc §1 shows no epoch that fits it.
    refresh_timestamp: bool = False
    #: Where the plan came from, so every message can name it.
    source: str = "<plan>"

    # ---------------------------------------------------------------- construction
    @classmethod
    def from_mapping(cls, data: Mapping[str, Any], *, source: str = "<plan>") -> WritePlan:
        data = _mapping(data, where=source)
        unknown = sorted(
            set(data)
            - {
                "schema",
                "channel",
                "channels",
                "bass_management",
                "refresh_lastsaved",
                "refresh_timestamp",
            }
        )
        if unknown:
            raise SettingsPlanError(f"{source}: unknown key(s) {', '.join(unknown)}")
        schema = data.get("schema", PLAN_SCHEMA_VERSION)
        if int(_number(schema, where=f"{source}.schema", integer=True)) != PLAN_SCHEMA_VERSION:
            raise SettingsPlanError(
                f"{source}: schema {schema} is not the {PLAN_SCHEMA_VERSION} this build reads"
            )
        raw_channels: list[dict[str, Any]] = []
        for key in _CHANNEL_KEYS:
            if key in data:
                value = data[key]
                if not isinstance(value, list):
                    raise SettingsPlanError(f"{source}.{key}: expected a list of tables")
                raw_channels.extend(dict(_mapping(item, where=f"{source}.{key}")) for item in value)
        specs = _channel_specs(raw_channels, source=source)
        bass = data.get("bass_management")
        if bass is not None:
            _apply_bass_management(specs, _mapping(bass, where=f"{source}.bass_management"))
        plan = cls(
            channels=tuple(
                _channel_plan(spec) for _, spec in sorted(specs.items(), key=lambda item: item[0])
            ),
            refresh_lastsaved=_flag(
                data.get("refresh_lastsaved", True), where=f"{source}.refresh_lastsaved"
            ),
            refresh_timestamp=_flag(
                data.get("refresh_timestamp", False), where=f"{source}.refresh_timestamp"
            ),
            source=source,
        )
        problems = plan.problems()
        if problems:
            raise SettingsPlanError(f"{source}: the plan does not add up", problems=list(problems))
        return plan

    # ---------------------------------------------------------------- reporting
    @property
    def outputs(self) -> tuple[int, ...]:
        return tuple(channel.output for channel in self.channels)

    def problems(self) -> tuple[str, ...]:
        problems: list[str] = [
            problem for channel in self.channels for problem in channel.problems()
        ]
        duplicates = sorted({c.output for c in self.channels if self.outputs.count(c.output) > 1})
        if duplicates:
            problems.append(
                "output(s) "
                + ", ".join(str(number) for number in duplicates)
                + " appear in more than one [[channel]] table"
            )
        return tuple(problems)

    def boost_db_by_output(self) -> dict[int, float]:
        """``output -> summed positive PEQ gain``, for the headroom check."""
        return {channel.output: channel.boost_db for channel in self.channels}

    def to_mapping(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "schema": PLAN_SCHEMA_VERSION,
            "refresh_lastsaved": self.refresh_lastsaved,
            "refresh_timestamp": self.refresh_timestamp,
            "channel": [channel.to_mapping() for channel in self.channels],
        }
        return out


def _channel_specs(raw: list[dict[str, Any]], *, source: str) -> dict[int, dict[str, Any]]:
    """``[[channel]]`` tables keyed by output number, with the raw values still raw."""
    specs: dict[int, dict[str, Any]] = {}
    for index, table in enumerate(raw):
        where = f"{source}.{_CHANNEL_KEYS[0]}[{index}]"
        unknown = sorted(
            set(table)
            - {
                "output",
                "gain_db",
                "delay_ms",
                "bm_gain_db",
                "peq",
                "crossover",
                "crossover_hz",
                "crossover_family",
                "crossover_order",
                "bypass_crossover",
            }
        )
        if unknown:
            raise SettingsPlanError(f"{where}: unknown key(s) {', '.join(unknown)}")
        if "output" not in table:
            raise SettingsPlanError(f"{where}: every channel needs an output number")
        output = int(_number(table["output"], where=f"{where}.output", integer=True))
        if output in specs:
            raise SettingsPlanError(f"{where}: output {output} already has a channel table")
        specs[output] = {"output": output, **table, "_where": where}
    return specs


def _apply_bass_management(specs: dict[int, dict[str, Any]], block: Mapping[str, Any]) -> None:
    """Expand a ``[bass_management]`` block into per-output crossover requests.

    The block is the short way to say "LR4 at 100 Hz on these satellites, these outputs are
    the subs, -10 dB bass-management gain on everything managed".  A channel that already
    names its own ``crossover_hz`` or lists its own ``[[channel.crossover]]`` keeps its
    answer: the block is a default, never an override.
    """
    where = "bass_management"
    unknown = sorted(
        set(block)
        - {
            "crossover_hz",
            "gain_db",
            "order",
            "family",
            "satellite_outputs",
            "sub_outputs",
            "managed_outputs",
        }
    )
    if unknown:
        raise SettingsPlanError(f"{where}: unknown key(s) {', '.join(unknown)}")
    corner = _number(block.get("crossover_hz", DEFAULT_CROSSOVER_HZ), where=f"{where}.crossover_hz")
    order = int(_number(block.get("order", 4), where=f"{where}.order", integer=True))
    if order not in bq.ORDERS:
        raise SettingsPlanError(f"{where}.order: {order} is not one of {bq.ORDERS}")
    family = str(block.get("family", "LR")).upper()
    if family not in ("LR", "BW"):
        raise SettingsPlanError(f"{where}.family: {family!r} is not 'LR' or 'BW'")
    gain_db = _number(block.get("gain_db", BASS_MANAGEMENT_GAIN_DB), where=f"{where}.gain_db")
    managed = list(
        dict.fromkeys(
            _outputs(block.get("satellite_outputs", []), where=f"{where}.satellite_outputs")
            + _outputs(block.get("sub_outputs", []), where=f"{where}.sub_outputs")
        )
    )
    explicit = _outputs(block.get("managed_outputs", []), where=f"{where}.managed_outputs")
    if explicit:
        managed = list(dict.fromkeys(explicit))
    if not managed:
        managed = sorted(specs)
    for output in managed:
        spec = specs.setdefault(output, {"output": output, "_where": f"{where} output {output}"})
        if spec.get("bm_gain_db") is None:
            spec["bm_gain_db"] = gain_db
        if spec.get("crossover") is None and "crossover_hz" not in spec:
            spec["crossover_hz"] = corner
            spec.setdefault("crossover_family", family)
            spec.setdefault("crossover_order", order)


def _lr_pair(freq_hz: float, *, family: str, order: int, bypass: bool) -> tuple[CrossoverPlan, ...]:
    """The ``_1``/``_5`` low-pass + high-pass pair, as the reference presets hold it."""
    return (
        CrossoverPlan(
            slot=CROSSOVER_SLOT_INDICES[0],
            filter_type=f"{family}LPF_{order}",
            freq_hz=freq_hz,
            bypass=bypass,
        ),
        CrossoverPlan(
            slot=CROSSOVER_SLOT_INDICES[1],
            filter_type=f"{family}HPF_{order}",
            freq_hz=freq_hz,
            bypass=bypass,
        ),
    )


def _channel_plan(spec: Mapping[str, Any]) -> ChannelPlan:
    """One ``[[channel]]`` table (after bass-management expansion) as a ChannelPlan."""
    where = str(spec.get("_where", f"channel {spec.get('output')}"))
    peq: tuple[PeqPlan, ...] | None = None
    if "peq" in spec:
        raw_peq = spec["peq"]
        if not isinstance(raw_peq, list):
            raise SettingsPlanError(f"{where}.peq: expected a list of tables")
        peq = tuple(
            PeqPlan.from_mapping(
                _mapping(item, where=f"{where}.peq[{index}]"), where=f"{where}.peq[{index}]"
            )
            for index, item in enumerate(raw_peq)
        )
    crossovers: tuple[CrossoverPlan, ...] | None = None
    if spec.get("crossover") is not None:
        explicit_keys = sorted(
            key
            for key in ("crossover_hz", "crossover_family", "crossover_order", "bypass_crossover")
            if key in spec
        )
        if explicit_keys:
            raise SettingsPlanError(
                f"{where}.{explicit_keys[0]}: ignored because this channel already lists"
                " its own [[channel.crossover]]"
            )
        raw_cross = spec["crossover"]
        if not isinstance(raw_cross, list):
            raise SettingsPlanError(f"{where}.crossover: expected a list of tables")
        crossovers = tuple(
            CrossoverPlan.from_mapping(
                _mapping(item, where=f"{where}.crossover[{index}]"),
                where=f"{where}.crossover[{index}]",
            )
            for index, item in enumerate(raw_cross)
        )
    elif spec.get("crossover_hz") is not None:
        crossovers = _lr_pair(
            _number(spec["crossover_hz"], where=f"{where}.crossover_hz"),
            family=str(spec.get("crossover_family", "LR")).upper(),
            order=int(spec.get("crossover_order", 4)),
            bypass=_flag(spec.get("bypass_crossover", False), where=f"{where}.bypass_crossover"),
        )
    elif "bypass_crossover" in spec:
        # No corner named: the flag applies to the pair the template already holds, which
        # is how a plan decommissions an output without deciding what it should have had.
        applied = not _flag(spec["bypass_crossover"], where=f"{where}.bypass_crossover")
        crossovers = tuple(
            CrossoverPlan(slot=index, filter_type=None, bypass=not applied)
            for index in CROSSOVER_SLOT_INDICES
        )
    return ChannelPlan(
        output=int(spec["output"]),
        gain_db=(
            None
            if spec.get("gain_db") is None
            else _number(spec["gain_db"], where=f"{where}.gain_db")
        ),
        delay_ms=(
            None
            if spec.get("delay_ms") is None
            else _number(spec["delay_ms"], where=f"{where}.delay_ms")
        ),
        bm_gain_db=(
            None
            if spec.get("bm_gain_db") is None
            else _number(spec["bm_gain_db"], where=f"{where}.bm_gain_db")
        ),
        peq=peq,
        crossovers=crossovers,
    )


def load_plan(source: str | Path | Mapping[str, Any], *, fmt: str | None = None) -> WritePlan:
    """Read a plan from a path (``.toml``/``.yaml``/``.json``) or straight from a mapping.

    A ``str`` is a path, exactly as it is for
    :func:`~minirew.minidsp.config_io.parse`; plan *text* goes to
    :func:`load_plan_text`.

    TOML is the format the rest of minirew is configured in, so a plan is a TOML file:

    .. code-block:: toml

        schema = 1

        [bass_management]
        crossover_hz = 100.0
        satellite_outputs = [1, 2, 4, 5, 6]
        sub_outputs = [7, 8]
        gain_db = -10.0

        [[channel]]
        output = 1
        gain_db = 0.4
        delay_ms = 12.0
        [[channel.peq]]
        freq_hz = 158.0
        q = 0.7
        gain_db = -8.5
    """
    if isinstance(source, Mapping):
        return WritePlan.from_mapping(source)
    path = Path(source)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise SettingsPlanError(f"cannot read the plan {path}: {exc}") from exc
    kind = (fmt or path.suffix.lstrip(".") or "toml").lower()
    return load_plan_text(text, fmt=kind, source=str(path))


def load_plan_text(text: str, *, fmt: str = "toml", source: str = "<plan>") -> WritePlan:
    """Parse plan *text* of a known format (``toml``, ``yaml``/``yml``, ``json``)."""
    kind = fmt.lower()
    if kind in ("toml", "tml"):
        try:
            data: Any = tomllib.loads(text)
        except tomllib.TOMLDecodeError as exc:
            raise SettingsPlanError(f"{source}: invalid TOML: {exc}") from exc
    elif kind in ("yaml", "yml"):
        from ..config import _load_yaml  # local import: a TOML-only plan needs no pyyaml

        data = _load_yaml(text, source=source)
    elif kind == "json":
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise SettingsPlanError(f"{source}: invalid JSON: {exc}") from exc
    else:
        raise SettingsPlanError(f"{source}: unknown plan format {fmt!r}; use toml, yaml or json")
    return WritePlan.from_mapping(_mapping(data, where=source), source=source)


# =================================================================================
# the limits a plan has to live inside
# =================================================================================


@dataclass(frozen=True, slots=True)
class WriteLimits:
    """The ranges :func:`apply_plan` will write, and what it does outside them.

    Two different things are in here and the names say which is which.  ``peq_slots_per_output``
    and the two delay bounds are the *device's*: ten slots per output (doc §5) and an
    unsigned sample count (doc §3).  The frequency, gain and Q ranges are the *operator's* -
    :class:`~minirew.config.OptimizerLimits` in the config, which is also where the headroom
    budget comes from - because a writer that quietly wrote a filter the optimiser was told
    to refuse would be hiding the reason it refused.
    """

    peq_slots_per_output: int = PEQ_SLOTS_PER_OUTPUT
    peq_freq_hz: tuple[float, float] = (20.0, 8_000.0)
    peq_gain_db: tuple[float, float] = (-12.0, 12.0)
    peq_q: tuple[float, float] = (0.1, 20.0)
    #: Output trim range, the same bounds ``minirew trims`` solves inside.
    trim_db: tuple[float, float] = (-40.0, 15.0)
    #: ``Delay_*`` is unsigned (doc §3); the top is the sanity bound of doc §3's note.
    delay_ms: tuple[float, float] = (0.0, DEFAULT_MAX_DELAY_MS)
    #: Summed positive PEQ gain one output may ask for (``optimizer.max_total_gain_db``).
    headroom_db: float = 18.0
    #: What to do with an 11th filter: refuse (default), or keep the strongest and warn.
    keep_strongest_on_overflow: bool = False
    #: The signal-path budget (``mini-lu3.10``): the margin to 0 dBFS a plan has to leave,
    #: and what happens when it does not.  ``headroom_db`` above is a *sum-of-boosts* budget
    #: - a proxy; this one is the whole gain structure, bass management, sub merges and trim
    #: included (``minidsp/headroom.py``).
    headroom: HeadroomPolicy = field(default_factory=HeadroomPolicy)

    @classmethod
    def from_config(cls, config: AppConfig | OptimizerLimits) -> WriteLimits:
        """The limits an :class:`~minirew.config.AppConfig` (or its ``[optimizer]``) sets."""
        optimizer: Any = getattr(config, "optimizer", config)
        return cls(
            peq_slots_per_output=min(int(optimizer.max_filters_per_output), PEQ_SLOTS_PER_OUTPUT),
            peq_freq_hz=(
                float(optimizer.min_frequency_hz),
                float(optimizer.max_frequency_hz),
            ),
            peq_gain_db=(float(optimizer.min_gain_db), float(optimizer.max_gain_db)),
            peq_q=(float(optimizer.min_q), float(optimizer.max_q)),
            headroom_db=float(optimizer.max_total_gain_db),
            headroom=HeadroomPolicy.from_config(config),
        )


# =================================================================================
# resolving a plan against the device: clamp, warn, refuse
# =================================================================================


def _clamped(value: float, bounds: tuple[float, float], *, what: str, warnings: list[str]) -> float:
    """Clamp into ``bounds`` and say so out loud when the plan asked for more."""
    low, high = bounds
    if low <= value <= high:
        return value
    clamped = min(max(value, low), high)
    warnings.append(f"{what} is {value:g}, outside {low:g}..{high:g}; wrote {clamped:g} instead")
    return clamped


def _resolve_peq(
    channel: ChannelPlan, limits: WriteLimits, warnings: list[str], problems: list[str]
) -> tuple[PeqPlan, ...] | None:
    """One output's PEQ list after the limits: clamped gains, parked overflow, problems."""
    if channel.peq is None:
        return None
    where = f"output {channel.output}"
    wanted = channel.peq
    if len(wanted) > limits.peq_slots_per_output:
        if not limits.keep_strongest_on_overflow:
            problems.append(
                f"{where}: {len(wanted)} PEQ filters do not fit - a Flex HT output has"
                f" {limits.peq_slots_per_output} slots. Drop"
                f" {len(wanted) - limits.peq_slots_per_output} of them, raise"
                " optimizer.max_filters_per_output in the config, or re-run with"
                " --truncate-peq to keep the strongest."
            )
            return wanted
        order = sorted(
            range(len(wanted)), key=lambda i: (-abs(wanted[i].gain_db), wanted[i].freq_hz)
        )
        keep = sorted(order[: limits.peq_slots_per_output])
        dropped = [wanted[i] for i in order[limits.peq_slots_per_output :]]
        warnings.append(
            f"{where}: {len(wanted)} PEQ filters asked for, {limits.peq_slots_per_output}"
            " slots exist; kept the strongest and dropped "
            + ", ".join(f"{f.freq_hz:g} Hz {f.gain_db:+g} dB" for f in dropped)
        )
        wanted = tuple(wanted[i] for i in keep)
    resolved: list[PeqPlan] = []
    for filt in wanted:
        if not limits.peq_freq_hz[0] <= filt.freq_hz <= limits.peq_freq_hz[1]:
            problems.append(
                f"{where}: {filt.freq_hz:g} Hz is outside the configured filter band"
                f" {limits.peq_freq_hz[0]:g}..{limits.peq_freq_hz[1]:g} Hz"
                " (config: optimizer.min_frequency_hz / max_frequency_hz)"
            )
        if not limits.peq_q[0] <= filt.q <= limits.peq_q[1]:
            problems.append(
                f"{where}: Q {filt.q:g} at {filt.freq_hz:g} Hz is outside the configured"
                f" Q range {limits.peq_q[0]:g}..{limits.peq_q[1]:g}"
                " (config: optimizer.min_q / max_q)"
            )
        gain = _clamped(
            filt.gain_db,
            limits.peq_gain_db,
            what=f"{where} PEQ at {filt.freq_hz:g} Hz gain (dB)",
            warnings=warnings,
        )
        resolved.append(
            PeqPlan(
                freq_hz=filt.freq_hz,
                q=filt.q,
                gain_db=round(gain, GAIN_DECIMALS),
                bypass=filt.bypass,
                filter_type=filt.filter_type,
            )
        )
    return tuple(resolved)


def _resolve(
    config: DeviceConfig, plan: WritePlan, limits: WriteLimits
) -> tuple[list[ChannelPlan], list[str], list[str]]:
    """Clamp what can be clamped, warn about it, and collect what must be refused."""
    warnings: list[str] = []
    problems: list[str] = []
    resolved: list[ChannelPlan] = []
    for channel in plan.channels:
        where = f"output {channel.output}"
        try:
            config.channel(channel.output)  # names the output the way the error message does
        except SettingsXmlError as exc:
            problems.append(f"{plan.source}: {exc}")
            continue
        gain = channel.gain_db
        if gain is not None:
            gain = round(
                _clamped(gain, limits.trim_db, what=f"{where} output trim (dB)", warnings=warnings),
                GAIN_DECIMALS,
            )
        delay = channel.delay_ms
        if delay is not None:
            if delay < limits.delay_ms[0]:
                problems.append(
                    f"{where}: delay {delay:g} ms is negative and a Flex HT delay is"
                    " unsigned (doc §3); subtract the shortest delay in the plan and align"
                    " every output to the longest path instead"
                )
            else:
                delay = _clamped(
                    delay,
                    (limits.delay_ms[0], limits.delay_ms[1]),
                    what=f"{where} delay (ms)",
                    warnings=warnings,
                )
                # Delays travel as whole samples (doc §9 reader rule 5), so the number the
                # file can actually hold is the sample count rounded back to milliseconds.
                delay = samples_to_ms(
                    ms_to_samples(delay, config.sample_rate_hz), config.sample_rate_hz
                )
        bm_gain = channel.bm_gain_db
        if bm_gain is not None:
            bm_gain = round(
                _clamped(
                    bm_gain,
                    limits.trim_db,
                    what=f"{where} bass-management gain (dB)",
                    warnings=warnings,
                ),
                GAIN_DECIMALS,
            )
        resolved.append(
            ChannelPlan(
                output=channel.output,
                gain_db=gain,
                delay_ms=delay,
                bm_gain_db=bm_gain,
                peq=_resolve_peq(channel, limits, warnings, problems),
                crossovers=channel.crossovers,
            )
        )
    return resolved, warnings, problems


def headroom_problems(channels: Iterable[ChannelPlan], limits: WriteLimits) -> tuple[str, ...]:
    """Per-output messages for every plan whose summed boost breaks the budget.

    Exported because the optimiser will want to ask before it ships a plan: the answer is
    the same one :func:`apply_plan` refuses with, and the fix - fewer or shallower boosts,
    or a bigger ``optimizer.max_total_gain_db`` - is in the text.
    """
    problems: list[str] = []
    for channel in channels:
        boost = channel.boost_db
        if boost > limits.headroom_db:
            problems.append(
                f"output {channel.output}: PEQ boosts sum to {boost:.1f} dB, over the"
                f" {limits.headroom_db:.1f} dB headroom budget (config:"
                f" optimizer.max_total_gain_db). Cut {boost - limits.headroom_db:.1f} dB"
                " of boost, or raise the budget if the amp really has the headroom."
            )
    return tuple(problems)


def signal_path_budget(
    config: DeviceConfig, plan: WritePlan, limits: WriteLimits | None = None
) -> HeadroomReport:
    """Predict what every output of the written file will see (``mini-lu3.10``).

    The plan's trims, PEQ, bass-management gains and crossover pair, on top of whatever the
    template already holds on the outputs the plan does not name - because a preset is a
    whole signal path, not just the half a plan touched.  ``HeadroomPolicy.mode`` decides
    what the answer costs: ``warn`` puts it in the report, ``refuse`` makes it a problem and
    :func:`apply_plan` raises :class:`~minirew.errors.HeadroomExceededError`.
    """
    limits = limits or WriteLimits()
    return budget_from_plan_on_template(plan, config, policy=limits.headroom)


@dataclass(frozen=True, slots=True)
class Resolution:
    """What :func:`resolve_plan` worked out about a plan before writing anything."""

    channels: tuple[ChannelPlan, ...] = ()
    #: Everything the writer adjusted on its own way past a limit.
    warnings: tuple[str, ...] = ()
    #: Everything that makes the plan unwritable - refuse, do not guess.
    problems: tuple[str, ...] = ()
    #: The predicted signal-path budget (``mini-lu3.10``), published whether or not it complains.
    headroom: HeadroomReport | None = None

    @property
    def ok(self) -> bool:
        return not self.problems


def resolve_plan(
    config: DeviceConfig, plan: WritePlan, limits: WriteLimits | None = None
) -> Resolution:
    """Clamp, warn and refuse: the plan as the writer would actually apply it."""
    limits = limits or WriteLimits()
    channels, warnings, problems = _resolve(config, plan, limits)
    budget = signal_path_budget(config, replace(plan, channels=tuple(channels)), limits)
    # The writer answers for the outputs the plan touched, not for every hot corner of the
    # preset it was handed - the whole budget is published in the report either way.
    touched = tuple(channel.output for channel in channels)
    return Resolution(
        channels=tuple(channels),
        warnings=tuple(warnings) + budget.warnings(only=touched),
        problems=tuple(problems)
        + headroom_problems(channels, limits)
        + budget.problems(only=touched),
        headroom=budget,
    )


def validate_plan(
    config: DeviceConfig, plan: WritePlan, *, limits: WriteLimits | None = None
) -> tuple[str, ...]:
    """Why a plan must not be written; empty means it would go through.

    The same checks :func:`apply_plan` runs, without writing anything: what ``minirew xml
    write --dry-run`` prints and what the optimiser can loop on.  A plan with no problems
    here can still be *adjusted* on the way in - a clamped gain or a parked slot is a
    warning, not a refusal - so read :func:`resolve_plan` when you want both halves.
    """
    return resolve_plan(config, plan, limits).problems


# =================================================================================
# writing
# =================================================================================


@dataclass(frozen=True, slots=True)
class Change:
    """One element the writer actually altered, and why."""

    element: str
    change: str

    def __str__(self) -> str:
        return f"{self.element}: {self.change}"

    def to_mapping(self) -> dict[str, str]:
        return {"element": self.element, "change": self.change}


@dataclass(frozen=True, slots=True, eq=False)
class WriteReport:
    """What a write did: the config, the elements it touched, what it warned about."""

    config: DeviceConfig
    template: str
    plan: str
    changes: tuple[Change, ...] = ()
    warnings: tuple[str, ...] = ()
    stamps: tuple[str, ...] = ()
    #: The rendered file, so a caller can write it somewhere else (or diff it) itself.
    data: bytes = b""
    #: Where it went, when :func:`write_plan` wrote it.
    path: Path | None = None
    #: The predicted signal-path budget (``mini-lu3.10``): what the file it just wrote does
    #: to the level on every output, and what would buy the margin back.
    headroom: HeadroomReport | None = None

    @property
    def bytes_written(self) -> int:
        return len(self.data)

    @property
    def dirty_elements(self) -> tuple[str, ...]:
        return self.config.dirty_elements

    def summary(self) -> str:
        """The human-readable version ``minirew xml write`` prints."""
        lines = [
            f"{self.config.element_count} elements, {len(self.changes)} written from"
            f" {self.plan} onto {self.template}"
        ]
        lines.extend(f"  {change}" for change in self.changes)
        lines.extend(f"  stamped {stamp}" for stamp in self.stamps)
        if self.warnings:
            lines.append(f"  {len(self.warnings)} warning(s):")
            lines.extend(f"  - {warning}" for warning in self.warnings)
        if self.headroom is not None and self.headroom.channels:
            lines.extend(f"  {line}" for line in self.headroom.summary().splitlines())
        lines.append(
            f"wrote {self.bytes_written} bytes to {self.path}"
            if self.path is not None
            else f"{self.bytes_written} bytes rendered, no file written"
        )
        return "\n".join(lines)

    def to_mapping(self) -> dict[str, Any]:
        return {
            "template": self.template,
            "plan": self.plan,
            "out": None if self.path is None else str(self.path),
            "bytes": self.bytes_written,
            "changed": [change.to_mapping() for change in self.changes],
            "stamps": list(self.stamps),
            "warnings": list(self.warnings),
            "headroom": None if self.headroom is None else self.headroom.to_mapping(),
        }


def _warn_overwriting(entry: Any, warnings: list[str]) -> None:
    """Say so when a plan replaces coefficients the template imported from elsewhere."""
    if entry.child_or("type", "") == "adv":
        warnings.append(
            f"{entry.name}: held imported coefficients (type=adv, doc §6.3); the plan"
            " replaces them with designed ones"
        )


def _write_filter(
    config: DeviceConfig,
    name: str,
    metadata: Mapping[str, str],
    dec_text: str,
    hex_text: str,
    warnings: list[str],
    *,
    what: str,
    design: bq.FilterDesign,
    bypass: bool,
) -> Change | None:
    """Write one ``<filter>`` slot: metadata children plus both value children, or nothing.

    Returns ``None`` - and dirties nothing - when the slot already holds exactly what was
    asked for, which is what makes a plan that restates the template a no-op instead of a
    rewritten file.  A slot that *is* written has its typed :class:`FilterSlot` updated too.
    """
    entry = config.entry(name)
    current = dict(entry.children)
    if (
        current.get("hex") == hex_text
        and current.get("dec") == dec_text
        and all(current.get(tag) == text for tag, text in metadata.items())
    ):
        return None
    _warn_overwriting(entry, warnings)
    for tag, text in metadata.items():
        entry.set_child(tag, text)
    entry.set_value(dec_text=dec_text, hex_text=hex_text)
    config.document.replace(entry)
    _sync_slot(config, name, design, bypass=bypass)
    return Change(name, what)


def _set_bypass(config: DeviceConfig, name: str, *, applied: bool) -> Change | None:
    """Switch a slot in or out of the path, leaving its coefficients alone (doc §7)."""
    entry = config.entry(name)
    text = "0" if applied else "1"
    if entry.child_or("bypass", "1") == text:
        return None
    entry.set_child("bypass", text)
    config.document.replace(entry)
    _sync_bypass(config, name, applied=applied)
    return Change(
        name,
        "applied (bypass=0), coefficients kept"
        if applied
        else "bypassed (bypass=1), coefficients kept",
    )


def _sync_slot(config: DeviceConfig, name: str, design: bq.FilterDesign, *, bypass: bool) -> None:
    """Bring the typed half of the model along with the bytes just written.

    ``config_io``'s contract is that a write keeps the raw text and the decoded fields in
    step (its own ``set_gain_db`` does), and a ``DeviceConfig`` whose ``channel(7).peq``
    still described the template would be a model that lies about the file it holds.  The
    sections are the *quantised* words, because that is what reading the file back gives
    (doc §3): the design lives in ``dec``, the device runs ``hex``.
    """
    slot = config.slot(name)
    slot.filter_type = design.filter_type
    slot.freq_hz = design.freq_hz
    slot.q = design.q
    slot.boost_db = design.boost_db
    slot.bypass = 1 if bypass else 0
    words = design.quantized_coefficients
    slot.sections = tuple(
        Biquad.from_words(words[offset : offset + 5], where=name)
        for offset in range(0, len(words), 5)
    )


def _sync_bypass(config: DeviceConfig, name: str, *, applied: bool) -> None:
    """The ``bypass`` half of :func:`_sync_slot`, for a slot whose words did not change."""
    config.slot(name).bypass = 0 if applied else 1


def _design_text(design: bq.FilterDesign, *, bypass: bool) -> dict[str, str]:
    """The metadata children a designed slot carries (``dec``/``hex`` come separately)."""
    return {
        "freq": bq.dec_value(design.freq_hz),
        "q": bq.dec_value(design.q),
        "boost": bq.dec_value(design.boost_db),
        "type": design.filter_type,
        "bypass": "1" if bypass else "0",
    }


def _design(
    name: str, filter_type: str, freq_hz: float, q: float = 0.0, boost_db: float = 0.0
) -> bq.FilterDesign:
    """``biquads.design`` with a plan's mistake turned into a plan error."""
    try:
        return bq.design(filter_type, freq_hz, q, boost_db, slot=name)
    except (BiquadDesignError, SettingsXmlError) as exc:
        raise SettingsPlanError(f"{name}: {exc}") from exc


def _apply_peq(config: DeviceConfig, channel: ChannelPlan, warnings: list[str]) -> list[Change]:
    """Fill the PEQ block: the plan's filters in slots 1..n, everything else parked."""
    changes: list[Change] = []
    wanted = channel.peq or ()
    for index, filt in enumerate(wanted, start=1):
        name = f"{PEQ_ELEMENT}_{channel.output}_{index}"
        design = _design(name, filt.filter_type, filt.freq_hz, filt.q, filt.gain_db)
        hex_text, dec_text = bq.coeffs_to_hex_and_dec(design.coefficients)
        change = _write_filter(
            config,
            name,
            _design_text(design, bypass=filt.bypass),
            dec_text,
            hex_text,
            warnings,
            what=(
                f"{design.filter_type} {bq.dec_value(design.freq_hz)} Hz Q"
                f" {bq.dec_value(design.q)} {design.boost_db:+g} dB"
                f"{' parked' if filt.bypass else ' applied'}"
            ),
            design=design,
            bypass=filt.bypass,
        )
        if change is not None:
            changes.append(change)
    for index in range(len(wanted) + 1, PEQ_SLOTS_PER_OUTPUT + 1):
        name = f"{PEQ_ELEMENT}_{channel.output}_{index}"
        slot = config.slot(name)
        if not slot.applied or slot.is_pass_through:
            # An empty slot is an applied pass-through already (doc §7); rewriting it would
            # be churn.  What must not survive is a stale filter somebody else fitted.
            continue
        change = _set_bypass(config, name, applied=False)
        if change is not None:
            changes.append(change)
    return changes


def _apply_crossover(
    config: DeviceConfig, channel: ChannelPlan, cross: CrossoverPlan, warnings: list[str]
) -> Change | None:
    """Write one crossover slot: a designed LR/BW corner, or just its ``<bypass>`` flag."""
    name = cross.element(channel.output)
    if cross.filter_type is None:
        return _set_bypass(config, name, applied=not cross.bypass)
    expected = _SLOT_PASSBAND.get(cross.slot, "")
    if expected and cross.passband and cross.passband != expected:
        warnings.append(
            f"{name}: slot {cross.slot} is the {expected} of the pair in every reference"
            f" preset and the plan puts {cross.filter_type} in it (doc §10)"
        )
    design = _design(name, cross.filter_type, float(cross.freq_hz or 0.0))
    hex_text, dec_text = bq.coeffs_to_hex_and_dec(design.coefficients)
    return _write_filter(
        config,
        name,
        _design_text(design, bypass=cross.bypass),
        dec_text,
        hex_text,
        warnings,
        what=(
            f"{design.filter_type} {bq.dec_value(design.freq_hz)} Hz crossover"
            f"{' parked' if cross.bypass else ' applied'}"
        ),
        design=design,
        bypass=cross.bypass,
    )


def _apply_channel(config: DeviceConfig, channel: ChannelPlan, warnings: list[str]) -> list[Change]:
    """One output's worth of writes: trim, delay, bass-management gain, PEQ, crossovers."""
    changes: list[Change] = []
    output = channel.output
    if channel.gain_db is not None:
        name = f"DGain_{output}_0"
        if config.entry(name).hex_text != f32hex(channel.gain_db):
            config.set_gain_db(output, channel.gain_db)
            changes.append(Change(name, f"output trim {bq.dec_value(channel.gain_db)} dB"))
    if channel.delay_ms is not None:
        name = f"Delay_{output}_0"
        samples = ms_to_samples(channel.delay_ms, config.sample_rate_hz)
        if config.channel(output).delay_samples != samples:
            config.set_delay_ms(output, channel.delay_ms)
            changes.append(
                Change(name, f"delay {bq.dec_value(channel.delay_ms)} ms = {samples} samples")
            )
    if channel.bm_gain_db is not None:
        name = f"BM_DGain_{output}"
        wanted_hex = f32hex(channel.bm_gain_db)
        if config.entry(name).hex_text != wanted_hex:
            config.set_element_value(
                name,
                dec_text=format(float(channel.bm_gain_db), f".{GAIN_DECIMALS}f"),
                hex_text=wanted_hex,
            )
            config.channel(output).bm_gain_db = hexf32(wanted_hex)
            changes.append(
                Change(name, f"bass-management gain {bq.dec_value(channel.bm_gain_db)} dB")
            )
    if channel.peq is not None:
        changes.extend(_apply_peq(config, channel, warnings))
    for cross in channel.crossovers or ():
        change = _apply_crossover(config, channel, cross, warnings)
        if change is not None:
            changes.append(change)
    return changes


def apply_plan(
    config: DeviceConfig,
    plan: WritePlan,
    *,
    limits: WriteLimits | None = None,
    when: datetime | None = None,
) -> WriteReport:
    """Apply *plan* to *config* in place and report it.

    *config* is a template read by :func:`~minirew.minidsp.config_io.parse`; everything the
    plan does not name keeps its bytes from that file.  Every problem is found before
    anything is written, so a refused plan leaves the config exactly as it was found.
    """
    limits = limits or WriteLimits()
    channels, warnings, problems = _resolve(config, plan, limits)
    if problems:
        raise SettingsPlanError(
            f"{plan.source}: refused, {len(problems)} problem(s)", problems=problems
        )
    boosts = [channel.boost_db for channel in channels if channel.boost_db > limits.headroom_db]
    if boosts:
        raise HeadroomExceededError(
            f"{plan.source}: refused, the summed PEQ boost breaks the headroom budget",
            summed_boost_db=max(boosts),
            budget_db=limits.headroom_db,
            problems=headroom_problems(channels, limits),
        )
    budget = signal_path_budget(config, replace(plan, channels=tuple(channels)), limits)
    touched = tuple(channel.output for channel in channels)
    warnings.extend(budget.warnings(only=touched))
    if budget.problems(only=touched):
        worst = budget.worst
        raise HeadroomExceededError(
            f"{plan.source}: refused, the plan leaves less than"
            f" {limits.headroom.refuse_margin_db:.1f} dB of margin to"
            f" {limits.headroom.clip_dbfs:+g} dBFS on at least one output"
            + (
                ""
                if worst is None
                else f" (tightest: output {worst.output} at {worst.worst_case_dbfs:+.2f} dBFS)"
            ),
            summed_boost_db=None if worst is None else worst.boost_db,
            budget_db=limits.headroom.margin_db,
            problems=budget.problems(only=touched),
        )
    changes: list[Change] = []
    for channel in channels:
        changes.extend(_apply_channel(config, channel, warnings))
    stamps: list[str] = []
    if changes:
        if plan.refresh_lastsaved:
            config.refresh_lastsaved(when)
            stamps.append(f"lastsaved {config.lastsaved_utc.isoformat()}")
        if plan.refresh_timestamp:
            config.refresh_timestamp()
            stamps.append(f"timestamp {config.timestamp}")
    return WriteReport(
        config=config,
        template=config.document.source,
        plan=plan.source,
        changes=tuple(changes),
        warnings=tuple(warnings),
        stamps=tuple(stamps),
        data=config.serialize(),
        headroom=budget,
    )


def _coerce_plan(plan: WritePlan | Mapping[str, Any] | str | Path) -> WritePlan:
    if isinstance(plan, WritePlan):
        return plan
    if isinstance(plan, Mapping):
        return WritePlan.from_mapping(plan)
    return load_plan(plan)


def _assert_loadable(data: bytes, *, source: str) -> None:
    """Read the rendered bytes back with the shipped reader before offering them to anyone.

    :func:`~minirew.minidsp.config_io.parse` is the strict one - the address map, the 690
    elements, the 1 656-word tiling, the ``<type>`` vocabulary, the prologue and the
    labels (doc §9) - so a successful read back is the whole "this is a loadable Flex HT
    preset" claim, checked before anything on disk is overwritten.
    """
    try:
        loads(data, source=source)
    except SettingsXmlError as exc:
        raise SettingsPlanError(
            f"refusing to write {source}: the rendered file does not read back: {exc}"
        ) from exc


def write_plan(
    template: str | Path | DeviceConfig,
    plan: WritePlan | Mapping[str, Any] | str | Path,
    out: str | Path | None = None,
    *,
    limits: WriteLimits | None = None,
    when: datetime | None = None,
) -> WriteReport:
    """Turn a template plus a plan into a settings file; return the :class:`WriteReport`.

    ``template`` is a path or an already-parsed config, ``plan`` a path (TOML/YAML/JSON), a
    mapping or a :class:`WritePlan`, and ``out`` the file to write - leave ``out`` empty
    for a dry run.  The bytes are read back before they are written, so a plan that would
    produce a preset the reader refuses raises here instead of landing on disk.
    """
    config = template if isinstance(template, DeviceConfig) else parse(template)
    report = apply_plan(config, _coerce_plan(plan), limits=limits, when=when)
    target = None if out is None else Path(out)
    _assert_loadable(report.data, source=str(target) if target else config.document.source)
    if target is None:
        return report
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(report.data)
    return replace(report, path=target)
