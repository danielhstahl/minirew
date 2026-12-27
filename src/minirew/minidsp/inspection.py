"""Eyeballing a Flex HT settings file: inspect one, diff two, validate one (``mini-yyl.5``).

Everything here is a thin, tested wrapper over the codec: :mod:`minirew.minidsp.config_io`
decodes the words, :mod:`minirew.minidsp.biquads` turns them back into ``freq``/``Q``/``gain``,
and this module decides what a human (or a script) should see.  ``§N`` is a section of
``docs/minidsp-xml.md``, whose §9 contract these three commands are the day-to-day face of.

The three entry points mirror the three CLI subcommands:

``minirew xml inspect FILE``
    :func:`inspect_file` - per-output gains, delays, the PEQ slots that are really in the
    signal path (with ``freq``/``Q``/``gain``/``type``, read from the coefficients when the
    slot is an imported ``adv`` one) and the crossover settings.
``minirew xml diff A B``
    :func:`diff_files` - a per-output delta table that compares *values*, not bytes, and so
    ignores the sign-of-zero padding the desktop app sprinkles through unused coefficient
    words (§3) instead of reporting it as a change.  The two prologue counters and the meter
    words are ignored by default; ``--ignore`` re-states the list.
``minirew xml validate FILE``
    :func:`validate_file` - the schema and the limits a preset has to live inside, with the
    ``name``/``addr``/``line`` of every offender and a non-zero exit when anything failed.

    from minirew.minidsp.inspection import diff_files

    report = diff_files("before.xml", "after.xml")
    report.rows[0].name, report.rows[0].old, report.rows[0].new   # ('DGain_2_0', '1.2', '2.2')
    report.exit_code                                              # 1 - the configs differ
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any, Final

from ..config import AppConfig
from ..errors import (
    AddressMapError,
    BiquadDesignError,
    HexWordError,
    MalformedSettingsError,
    SettingsXmlError,
    UnknownFilterTypeError,
)
from ..util import format_table
from .biquads import decode_crossover, decode_peaking
from .config_io import (
    DEFAULT_SAMPLE_RATE_HZ,
    ELEMENT_COUNT,
    KNOWN_FILTER_TYPES,
    PEQ_SLOTS_PER_OUTPUT,
    PORT_COUNT,
    WORD_COUNT,
    ChannelConfig,
    DeviceConfig,
    FilterSlot,
    RawEntry,
    f32hex,
    find_family,
    hexf32,
    hexu32,
    loads,
    ms_to_samples,
    parse,
    samples_to_ms,
)
from .config_write import DEFAULT_MAX_DELAY_MS, WriteLimits

__all__ = [
    "DEFAULT_IGNORE",
    "IGNORE_CLASSES",
    "ChannelInspection",
    "CrossoverRow",
    "DiffReport",
    "DiffRow",
    "Finding",
    "Ignore",
    "InspectionReport",
    "PeqRow",
    "Tally",
    "ValidationLimits",
    "ValidationReport",
    "diff_configs",
    "diff_files",
    "element_kind",
    "inspect_config",
    "inspect_file",
    "load_settings",
    "output_of",
    "validate_config",
    "validate_file",
]

#: What ``xml diff`` suppresses unless told otherwise.  ``timestamp`` is the prologue's
#: ``<timestamp>``/``<lastsaved>``, which move every time the desktop app saves a file that
#: nothing else changed (doc §1); ``meters`` is every meter word, which are live telemetry and
#: 0 in a saved preset (§4, §8 "preserve").
DEFAULT_IGNORE: Final[tuple[str, ...]] = ("timestamp", "meters")

#: The named ``--ignore`` classes: class name -> the element kinds it covers.  Anything else
#: an operator passes is a name glob (``BM_BPF_*``) or a word-address range (``784-823``).
IGNORE_CLASSES: Final[dict[str, tuple[str, ...]]] = {
    "timestamp": ("timestamp",),
    "meters": ("meter",),
    "status": ("status",),
    "polarity": ("polarity",),
    "mixer": ("bm_mixer", "out_mixer"),
    "labels": ("label",),
    "crossover": ("crossover", "bm_crossover", "template_crossover"),
    "peq": ("peq",),
    "gain": ("gain", "bm_gain"),
    "delay": ("delay",),
    "compressor": ("compressor",),
}

#: ``encoding`` is not a kind: it is the class of rows whose decoded values are identical and
#: only the text moved (sign-of-zero padding, decimal rendering), which §3 says a codec must
#: not report as a change.  It is still shown by default, because seeing that two files differ
#: in bytes is exactly what "diff" is for; pass ``--ignore encoding`` to hide it.
ENCODING_CLASS: Final = "encoding"

#: Element-name prefixes turned into a kind, longest-first so ``BM_DGain_1`` is a bass-management
#: gain and not a plain ``DGain`` (§2, §4).
_KIND_BY_PREFIX: Final[tuple[tuple[str, str], ...]] = (
    ("BM_DGain", "bm_gain"),
    ("BM_Mixer", "bm_mixer"),
    ("BM_BPF_ALL", "template_crossover"),
    ("BM_BPF", "bm_crossover"),
    ("Out_Mixer", "out_mixer"),
    ("DGain", "gain"),
    ("Delay", "delay"),
    ("COMP", "compressor"),
    ("Meter", "meter"),
    ("PEQ", "peq"),
    ("BPF", "crossover"),
)

#: The prologue scalars, and the kind each one reports as (§1).
_PROLOGUE_KINDS: Final[dict[str, str]] = {
    "timestamp": "timestamp",
    "lastsaved": "timestamp",
    "dspversion": "firmware",
}

_RE_OUTPUT_NAME: Final = re.compile(
    r"\A(?:BM_)?(?:DGain|Delay|COMP|Meter|PEQ|BPF|polarity_out)_(\d+)(?:_\d+(?:_\w+)?)?\Z"
)
_RE_RANGE: Final = re.compile(r"\A(?:addr:)?(\d+)-(?:addr:)?(\d+)\Z")
_RE_LINE_IN_ERROR: Final = re.compile(r"line (\d+)")
_RE_LEADING_NAME: Final = re.compile(r"\A([A-Za-z_][A-Za-z0-9_]*)(?::| \(line \d+\))")


def element_kind(name: str, *, tag: str = "item") -> str:
    """What sort of thing an element is, in the vocabulary ``--ignore`` and the tables use.

    Driven by the name, because that is what the format itself keys on (§2): the word map is
    a set of name patterns, so ``BM_BPF_3_1`` says "bass-management crossover for output 3"
    without looking anything up.
    """
    if tag == "label":
        return "label"
    if name in _PROLOGUE_KINDS:
        return _PROLOGUE_KINDS[name]
    if name.endswith("_status"):
        return "status"
    if name.endswith("_pol") or name.startswith("polarity_"):
        return "polarity"
    for prefix, kind in _KIND_BY_PREFIX:
        if name.startswith(prefix):
            return kind
    return "other"


def output_of(name: str) -> int | None:
    """Which output an element belongs to, or ``None`` when it is not output-scoped.

    ``COMP_7_0_knee`` and ``BM_BPF_7_5`` are output 7's; ``Meter_In_1`` (an input meter) and
    the mixer cells are not, and the tables leave their ``out`` column blank.
    """
    match = _RE_OUTPUT_NAME.match(name)
    return int(match.group(1)) if match else None


def _g(value: float, digits: int = 6) -> str:
    """A number the way the format prints it: shortest plain form, no exponent."""
    return format(float(value), f".{digits}g")


def _plural(count: int, word: str, *, plural: str | None = None) -> str:
    """``1 change`` / ``2 changes`` - the verdict lines are read by humans."""
    return f"{count} {word if count == 1 else (plural or word + 's')}"


# =================================================================================
# --ignore
# =================================================================================


@dataclass(frozen=True)
class Ignore:
    """A parsed ``--ignore`` list: a predicate over the rows a diff produced.

    Three flavours of token, all case-insensitive:

    * a class name from :data:`IGNORE_CLASSES` (``timestamp``, ``meters``, ``peq``, ...) or
      ``encoding`` for the text-only rows;
    * a word-address range (``784-823``), which is how §8's regions are addressed;
    * a name glob (``BM_BPF_3_1``, ``Meter_*``), matched against the element name.

    A list given by the user is *added to* :data:`DEFAULT_IGNORE` - asking to hide the mixer
    cells too should not bring the timestamps back - and ``none`` empties the whole thing,
    so ``--ignore none`` sees everything.
    """

    tokens: tuple[str, ...] = DEFAULT_IGNORE

    @classmethod
    def parse(
        cls, spec: Iterable[str] | str | None, *, default: tuple[str, ...] = DEFAULT_IGNORE
    ) -> Ignore:
        """Accept a list of tokens or a comma-separated string; ``None`` means the default."""
        if spec is None:
            return cls(default)
        items = [spec] if isinstance(spec, str) else list(spec)
        tokens: list[str] = []
        for item in items:
            tokens.extend(part.strip().lower() for part in str(item).split(",") if part.strip())
        if "none" in tokens:
            return cls(())
        return cls(tuple(dict.fromkeys((*default, *tokens))))

    def test(self, *, name: str, kind: str, addr: int | None, real: bool = True) -> str:
        """The token that suppresses this row, or ``""`` to keep it."""
        for token in self.tokens:
            if token == ENCODING_CLASS and not real:
                return token
            if token in IGNORE_CLASSES and kind in IGNORE_CLASSES[token]:
                return token
            match = _RE_RANGE.match(token)
            if match and addr is not None:
                low, high = int(match.group(1)), int(match.group(2))
                if low <= addr <= high:
                    return token
            elif fnmatchcase(name.lower(), token):
                return token
        return ""

    @property
    def text(self) -> str:
        return ", ".join(self.tokens) if self.tokens else "nothing"


def load_settings(path: str | Path) -> DeviceConfig:
    """Parse a settings file, with a missing file as :class:`FileNotFoundError`.

    ``minirew`` turns that into exit 2 with one line on stderr, which is the right answer for
    "you pointed me at something that is not a file" and a different answer from "this file is
    not a Flex HT preset" (exit 1, with a pointer into it).
    """
    where = Path(path)
    if not where.is_file():
        raise FileNotFoundError(f"no settings file: {where}")
    return parse(where)


# =================================================================================
# inspect
# =================================================================================


@dataclass(frozen=True, slots=True)
class PeqRow:
    """One ``PEQ_<n>_<slot>`` slot, as a line of the inspector's table.

    ``freq_hz``/``q``/``gain_db`` are the *authoritative* triple for the slot, which for a
    designed ``PK`` slot is its metadata and for an imported ``adv`` slot is what the
    coefficients say (§6.3) - the metadata of an ``adv`` slot is the factory ladder left
    behind by whatever imported the coefficients, so printing it would be printing a lie.
    """

    name: str
    slot: int
    applied: bool
    filter_type: str
    freq_hz: float
    q: float
    gain_db: float
    sections: int
    authority: str
    pass_through: bool

    @property
    def live(self) -> bool:
        """In the signal path and audible: an empty slot is applied and does nothing (§7)."""
        return self.applied and not self.pass_through

    def to_mapping(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "slot": self.slot,
            "applied": self.applied,
            "type": self.filter_type,
            "freq_hz": self.freq_hz,
            "q": self.q,
            "gain_db": self.gain_db,
            "sections": self.sections,
            "authority": self.authority,
            "pass_through": self.pass_through,
            "live": self.live,
        }


@dataclass(frozen=True, slots=True)
class CrossoverRow:
    """One crossover slot (``BPF_<n>_<m>`` or ``BM_BPF_<n>_<m>``) as the inspector sees it.

    ``section_qs`` and ``topology`` come out of the coefficients rather than out of ``<q>``,
    which is ``0`` on every LR4/BW4 slot in the corpus: an LR4 is one biquad twice (0.7071),
    a BW4 two different sections (0.5412, 1.3066), and that is how a reader tells the two
    families apart without the ``type`` field (§6.3).
    """

    name: str
    slot: int
    applied: bool
    filter_type: str
    freq_hz: float
    q: float
    sections: int
    pass_through: bool
    topology: str = ""
    section_qs: tuple[float, ...] = ()

    @property
    def q_text(self) -> str:
        r"""The section ``Q``\ s as one cell: ``0.7071`` for an LR4, ``0.541/1.307`` for a BW4."""
        if self.section_qs:
            return "/".join(_g(value, 4) for value in dict.fromkeys(self.section_qs))
        return "-" if self.pass_through else _g(self.q, 4)

    @property
    def live(self) -> bool:
        return self.applied and not self.pass_through

    def to_mapping(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "slot": self.slot,
            "applied": self.applied,
            "type": self.filter_type,
            "freq_hz": self.freq_hz,
            "q": self.q,
            "section_qs": list(self.section_qs),
            "topology": self.topology,
            "sections": self.sections,
            "pass_through": self.pass_through,
            "live": self.live,
        }


@dataclass(frozen=True, slots=True)
class ChannelInspection:
    """One output block: trims, delay, the PEQ slots and the crossover pair (§5)."""

    number: int
    label: str
    gain_db: float
    delay_samples: int
    delay_ms: float
    bm_gain_db: float
    polarity: float
    compressor: dict[str, float]
    compressor_status: int
    peq: tuple[PeqRow, ...]
    crossovers: tuple[CrossoverRow, ...]

    @property
    def live_peq(self) -> tuple[PeqRow, ...]:
        return tuple(row for row in self.peq if row.live)

    @property
    def live_crossovers(self) -> tuple[CrossoverRow, ...]:
        return tuple(row for row in self.crossovers if row.live)

    @property
    def crossover_text(self) -> str:
        """The pair in the path, in one cell: ``LRLPF_4@100 / LRHPF_4@100``."""
        live = self.live_crossovers
        if not live:
            return "bypassed"
        return " / ".join(f"{row.filter_type}@{_g(row.freq_hz)}" for row in live)

    def to_mapping(self) -> dict[str, Any]:
        return {
            "output": self.number,
            "label": self.label,
            "gain_db": self.gain_db,
            "delay_samples": self.delay_samples,
            "delay_ms": self.delay_ms,
            "bm_gain_db": self.bm_gain_db,
            "polarity": self.polarity,
            "compressor": dict(self.compressor),
            "compressor_status": self.compressor_status,
            "peq_total": len(self.peq),
            "peq_live": len(self.live_peq),
            "peq": [row.to_mapping() for row in self.peq],
            "crossover_live": len(self.live_crossovers),
            "crossovers": [row.to_mapping() for row in self.crossovers],
        }


@dataclass(frozen=True)
class InspectionReport:
    """Everything ``minirew xml inspect`` prints, as data."""

    source: str
    settings_version: str
    settings_defn: str
    dspversion: str
    sample_rate_hz: int
    timestamp: int
    lastsaved_ms: int
    element_count: int
    word_count: int
    channels: tuple[ChannelInspection, ...]

    @property
    def lastsaved(self) -> str:
        from datetime import UTC, datetime

        return datetime.fromtimestamp(self.lastsaved_ms / 1000.0, UTC).isoformat()

    @property
    def live_peq_rows(self) -> list[tuple[ChannelInspection, PeqRow]]:
        """Every applied, non-pass-through PEQ slot, with the output it belongs to."""
        return [(channel, row) for channel in self.channels for row in channel.live_peq]

    def header(self) -> list[str]:
        return [
            f"miniDSP Flex HT settings {self.settings_version}"
            f" defn {self.settings_defn} dspversion {self.dspversion}",
            f"source    {self.source}",
            f"saved     {self.lastsaved} (epoch ms {self.lastsaved_ms}),"
            f" device timestamp {self.timestamp}",
            f"geometry  {self.element_count} elements / {self.word_count} words,"
            f" {self.sample_rate_hz} Hz implied by Delay_*",
        ]

    def channel_table(self) -> str:
        rows = [
            [
                channel.number,
                channel.label,
                f"{channel.gain_db:.1f}",
                f"{channel.delay_ms:.2f}",
                f"{channel.bm_gain_db:.1f}",
                f"{len(channel.live_peq)}/{len(channel.peq)}",
                channel.crossover_text,
            ]
            for channel in self.channels
        ]
        return format_table(
            ["out", "label", "gain/dB", "delay/ms", "BM/dB", "PEQ", "crossover (applied)"],
            rows,
            align="><>>>><",
        )

    def peq_table(self) -> str:
        rows = [
            [
                channel.number,
                row.slot,
                row.filter_type,
                _g(row.freq_hz, 5),
                _g(row.q, 4),
                f"{row.gain_db:+.2f}",
                row.sections,
                "imported (coefficients authoritative)" if row.authority == "coefficients" else "",
            ]
            for channel, row in self.live_peq_rows
        ]
        if not rows:
            return "no PEQ slot is applied and audible: every slot is bypassed or a pass-through"
        return format_table(
            ["out", "slot", "type", "freq/Hz", "Q", "gain/dB", "sect", "note"],
            rows,
            align=">><>>>><",
        )

    def crossover_table(self) -> str:
        rows = [
            [
                channel.number,
                row.name,
                row.filter_type,
                _g(row.freq_hz, 5),
                row.q_text,
                row.topology or "biquad",
                "yes" if row.applied else "bypassed",
            ]
            for channel in self.channels
            for row in channel.live_crossovers
        ]
        if not rows:
            return "no crossover slot is applied"
        return format_table(
            ["out", "slot", "type", "freq/Hz", "Q", "topology", "applied"],
            rows,
            align="><<>>>^",
        )

    def text(self) -> str:
        lines = self.header()
        lines += ["", self.channel_table()]
        lines += [
            "",
            "PEQ slots in the signal path (applied and not a pass-through)",
            self.peq_table(),
        ]
        lines += ["", "crossover slots in the signal path", self.crossover_table()]
        return "\n".join(lines)

    def to_mapping(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "device": {
                "model": "miniDSP 2x4x9 Flex HTx",
                "settings_version": self.settings_version,
                "settings_defn": self.settings_defn,
                "dspversion": self.dspversion,
                "sample_rate_hz": self.sample_rate_hz,
            },
            "prologue": {
                "timestamp": self.timestamp,
                "lastsaved_ms": self.lastsaved_ms,
                "lastsaved": self.lastsaved,
                "element_count": self.element_count,
                "word_count": self.word_count,
            },
            "channels": [channel.to_mapping() for channel in self.channels],
        }


def _peq_row(channel: ChannelConfig, slot: FilterSlot, sample_rate_hz: int) -> PeqRow:
    """One PEQ slot, with ``freq``/``Q``/``gain`` taken from wherever they are authoritative."""
    if slot.metadata_is_authoritative:
        return PeqRow(
            name=slot.name,
            slot=slot.slot,
            applied=slot.applied,
            filter_type=slot.filter_type,
            freq_hz=slot.freq_hz,
            q=slot.q,
            gain_db=slot.boost_db,
            sections=len(slot.active_sections),
            authority="metadata",
            pass_through=slot.is_pass_through,
        )
    # ``adv``: the coefficients are the filter (§6.3).  A pass-through imported slot has
    # nothing to invert, and a non-peaking one is not ours to rename - both report metadata
    # with the authority that says so rather than inventing numbers.
    sections = slot.active_sections
    if sections:
        try:
            params = decode_peaking(sections[0], sample_rate_hz=sample_rate_hz)
        except BiquadDesignError:
            params = None
        if params is not None:
            return PeqRow(
                name=slot.name,
                slot=slot.slot,
                applied=slot.applied,
                filter_type=slot.filter_type,
                freq_hz=params.freq_hz,
                q=params.q,
                gain_db=params.boost_db,
                sections=len(sections),
                authority="coefficients",
                pass_through=False,
            )
    return PeqRow(
        name=slot.name,
        slot=slot.slot,
        applied=slot.applied,
        filter_type=slot.filter_type,
        freq_hz=slot.freq_hz,
        q=slot.q,
        gain_db=slot.boost_db,
        sections=len(sections),
        authority="metadata (decoration: type=adv)" if not slot.is_pass_through else "metadata",
        pass_through=slot.is_pass_through,
    )


def _crossover_rows(channel: ChannelConfig, sample_rate_hz: int) -> tuple[CrossoverRow, ...]:
    """The bass-management pair, then the output pair - the two a preset can carry (§2.2)."""
    rows: list[CrossoverRow] = []
    for pair in (channel.bm_crossovers, channel.crossovers):
        for slot in pair.ordered:
            topology = ""
            section_qs: tuple[float, ...] = ()
            if slot.applied and not slot.is_pass_through:
                try:
                    params = decode_crossover(slot.sections, sample_rate_hz=sample_rate_hz)
                except BiquadDesignError:  # pragma: no cover - §6.1's geometry is checked upstream
                    pass
                else:
                    topology = "LR4" if params.family == "linkwitz_riley" else "BW4"
                    section_qs = params.section_qs
            rows.append(
                CrossoverRow(
                    name=slot.name,
                    slot=slot.slot,
                    applied=slot.applied,
                    filter_type=slot.filter_type,
                    freq_hz=slot.freq_hz,
                    q=slot.q,
                    sections=len(slot.active_sections),
                    pass_through=slot.is_pass_through,
                    topology=topology or ("biquad" if len(slot.active_sections) < 2 else ""),
                    section_qs=section_qs,
                )
            )
    return tuple(rows)


def inspect_config(config: DeviceConfig, *, source: str | None = None) -> InspectionReport:
    """Turn a parsed :class:`~minirew.minidsp.config_io.DeviceConfig` into an inspection."""
    channels = []
    for channel in config.channels:
        channels.append(
            ChannelInspection(
                number=channel.number,
                label=channel.output_label,
                gain_db=channel.gain_db,
                delay_samples=channel.delay_samples,
                delay_ms=channel.delay_ms,
                bm_gain_db=channel.bm_gain_db,
                polarity=channel.polarity,
                compressor={
                    "threshold_dbfs": channel.compressor.threshold_dbfs,
                    "makeup_gain_db": channel.compressor.makeup_gain_db,
                    "ratio": channel.compressor.ratio,
                    "knee_db": channel.compressor.knee_db,
                    "attack_ms": channel.compressor.attack_ms,
                    "release_ms": channel.compressor.release_ms,
                },
                compressor_status=channel.compressor.status,
                peq=tuple(_peq_row(channel, slot, config.sample_rate_hz) for slot in channel.peq),
                crossovers=_crossover_rows(channel, config.sample_rate_hz),
            )
        )
    return InspectionReport(
        source=source or config.document.source,
        settings_version=config.settings_version,
        settings_defn=config.settings_defn,
        dspversion=config.dspversion,
        sample_rate_hz=config.sample_rate_hz,
        timestamp=config.timestamp,
        lastsaved_ms=config.lastsaved_ms,
        element_count=config.element_count,
        word_count=config.word_count,
        channels=tuple(channels),
    )


def inspect_file(path: str | Path) -> InspectionReport:
    """Read one settings XML and inspect it (``minirew xml inspect``)."""
    config = load_settings(path)
    return inspect_config(config, source=str(path))


# =================================================================================
# diff
# =================================================================================


@dataclass(frozen=True, slots=True)
class DiffRow:
    """One changed thing: an element (or one field of a filter slot) and its two values.

    ``real`` separates the two kinds of difference the format forces on any reader (§3):
    a *value* moved (``real=True``), or only the text moved while the decoded value is the
    same number (``real=False``) - the sign-of-zero padding in unused coefficient words and
    the ``dec`` renderings of it.  A diff that called the second kind a change would report
    three changes every time the desktop app saved a preset nobody edited.
    """

    name: str
    kind: str
    field: str
    old: str
    new: str
    addr: int | None = None
    line: int | None = None
    output: int | None = None
    real: bool = True
    note: str = ""
    words: tuple[int, ...] = ()
    ignored: str = ""

    def to_mapping(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "field": self.field,
            "old": self.old,
            "new": self.new,
            "addr": self.addr,
            "line": self.line,
            "output": self.output,
            "real": self.real,
            "note": self.note,
            "words": list(self.words),
            "ignored": self.ignored or None,
        }


@dataclass(frozen=True)
class DiffReport:
    """Everything ``minirew xml diff`` prints, as data."""

    before: str
    after: str
    ignore: tuple[str, ...] = ()
    rows: tuple[DiffRow, ...] = ()
    #: Rows the ignore list suppressed; kept so ``--show-ignored`` and ``--json`` can show them.
    suppressed: tuple[DiffRow, ...] = ()
    #: Element names one file has and the other does not (a different device or firmware).
    only_before: tuple[str, ...] = ()
    only_after: tuple[str, ...] = ()

    @property
    def real_rows(self) -> tuple[DiffRow, ...]:
        return tuple(row for row in self.rows if row.real)

    @property
    def encoding_rows(self) -> tuple[DiffRow, ...]:
        return tuple(row for row in self.rows if not row.real)

    @property
    def changed(self) -> bool:
        """True when a *value* differs; text-only differences are not changes (§3)."""
        return bool(self.real_rows or self.only_before or self.only_after)

    def exit_code(self, *, strict: bool = False) -> int:
        """``diff(1)``'s convention: 0 identical, 1 different (``--strict`` counts text too)."""
        if self.changed or (strict and self.encoding_rows):
            return 1
        return 0

    def verdict(self) -> str:
        parts: list[str] = []
        parts.append(_plural(len(self.real_rows), "value change"))
        encoding = self.encoding_rows
        if encoding:
            moved = [row.name for row in encoding]
            listed = ", ".join(dict.fromkeys(moved)) if len(set(moved)) <= 5 else "see the table"
            parts.append(
                f"{_plural(len(encoding), 'text-only difference')} - same values, different"
                f" bytes ({listed})"
            )
        if self.suppressed:
            parts.append(
                f"{_plural(len(self.suppressed), 'difference')} ignored"
                f" ({', '.join(sorted({r.ignored for r in self.suppressed}))})"
            )
        for side, extra in (
            ("only in before", self.only_before),
            ("only in after", self.only_after),
        ):
            if extra:
                parts.append(f"{_plural(len(extra), 'element')} {side}")
        return "verdict:  " + "; ".join(parts) + "."

    def table(self, *, show_ignored: bool = False) -> str:
        rows = list(self.rows)
        if show_ignored:
            rows = sorted([*rows, *self.suppressed], key=_diff_sort_key)
        return format_table(
            ["out", "element", "addr", "field", "old", "new", "note"],
            [
                [
                    "" if row.output is None else row.output,
                    row.name,
                    "" if row.addr is None else row.addr,
                    row.field,
                    row.old,
                    row.new,
                    row.note if not row.ignored else f"ignored: {row.ignored}",
                ]
                for row in rows
            ],
            align="^<<<^^^<",
        )

    def text(self, *, show_ignored: bool = False) -> str:
        lines = [
            f"before  {self.before}",
            f"after   {self.after}",
            f"ignoring  {', '.join(self.ignore) or 'nothing'}",
        ]
        lines.append("")
        if not self.rows and not self.suppressed:
            lines.append("the two presets carry the same values")
        elif not self.rows:
            lines.append(
                f"no differences left after the ignore list "
                f"({len(self.suppressed)} suppressed; --show-ignored to see them)"
            )
        else:
            lines.append(self.table(show_ignored=show_ignored))
        lines.append("")
        lines.append(self.verdict())
        return "\n".join(lines)

    def to_mapping(self) -> dict[str, Any]:
        return {
            "before": self.before,
            "after": self.after,
            "ignore": list(self.ignore),
            "changed": self.changed,
            "real_changes": len(self.real_rows),
            "text_only": len(self.encoding_rows),
            "ignored": len(self.suppressed),
            "only_before": list(self.only_before),
            "only_after": list(self.only_after),
            "rows": [row.to_mapping() for row in self.rows],
            "suppressed": [row.to_mapping() for row in self.suppressed],
        }


def _diff_sort_key(row: DiffRow) -> tuple[int, int, str, str]:
    """Prologue first, then labels, then elements in address order (§2)."""
    if row.kind in ("timestamp", "version", "firmware"):
        return (-3, 0, row.name, row.field)
    if row.kind == "label":
        return (-2, 0, row.name, row.field)
    return (-1, row.addr if row.addr is not None else 0, row.name, row.field)


def _item_values(entry: RawEntry) -> tuple[float, ...]:
    """An ``<item>``'s word values, decoded the way its family says (floats or ints)."""
    family = find_family(entry.name)
    encoding = family[0].encoding if family else "float32_be"
    if encoding == "uint32_be":
        return tuple(float(hexu32(word, where=entry.name)) for word in entry.hex_words)
    return tuple(hexf32(word, where=entry.name) for word in entry.hex_words)


def _render_item(kind: str, entry: RawEntry) -> str:
    """One element's value, in the unit a reader thinks in (dB, samples+ms, flag)."""
    values = _item_values(entry)
    if not values:
        return ""
    if kind in ("gain", "bm_gain"):
        return _g(values[0])
    if kind == "delay":
        samples = int(values[0])
        return f"{samples} samples ({samples_to_ms(samples):.2f} ms)"
    if kind == "status":
        return str(int(values[0]))
    if len(values) == 1:
        return _g(values[0])
    return ", ".join(_g(value) for value in values)


def _item_rows(before: RawEntry, after: RawEntry, kind: str) -> list[DiffRow]:
    """Value rows (or text-only rows) for one ``<item>`` the two files disagree about."""
    base: dict[str, Any] = {
        "name": before.name,
        "kind": kind,
        "addr": before.addr,
        "line": before.line,
        "output": output_of(before.name),
    }
    if before.tag != after.tag:
        return [
            DiffRow(
                field="element",
                old=f"<{before.tag}>",
                new=f"<{after.tag}>",
                note="an element changed element type",
                **base,
            )
        ]
    old_values, new_values = _item_values(before), _item_values(after)
    if old_values != new_values:
        field_name = {
            "gain": "gain_db",
            "bm_gain": "bm_gain_db",
            "delay": "delay_samples",
            "status": "status",
        }.get(kind, "value")
        return [
            DiffRow(
                field=field_name,
                old=_render_item(kind, before),
                new=_render_item(kind, after),
                **base,
            )
        ]
    rows: list[DiffRow] = []
    if before.hex_text != after.hex_text:
        words = tuple(
            i
            for i, (a, b) in enumerate(zip(before.hex_words, after.hex_words, strict=False))
            if a != b
        )
        rows.append(
            DiffRow(
                field="hex",
                old=_word_summary(_item_values(before), _item_values(after), words, old=True),
                new=_word_summary(_item_values(before), _item_values(after), words, old=False),
                real=False,
                words=words,
                note="same value, different bytes: the sign of zero is decoration (§3)",
                **base,
            )
        )
    if before.dec_text != after.dec_text:
        rows.append(
            DiffRow(
                field="dec",
                old=before.dec_text,
                new=after.dec_text,
                real=False,
                note="same value, different rendering of it (§3, §4)",
                **base,
            )
        )
    return rows


def _word_summary(
    old_values: tuple[float, ...],
    new_values: tuple[float, ...],
    words: tuple[int, ...],
    *,
    old: bool,
) -> str:
    """The changed words of one element, as ``-0,-0 @w13,14``."""
    values = old_values if old else new_values
    picked = ", ".join(_g(values[i]) for i in words) if words else "-"
    where = ",".join(str(i) for i in words) if words else "-"
    return f"{picked} @w{where}"


def _filter_rows(
    before: FilterSlot, after: FilterSlot, before_entry: RawEntry, after_entry: RawEntry
) -> list[DiffRow]:
    """The fields of one ``<filter>`` slot that moved: metadata, bypass and the words."""
    kind = element_kind(before.name)
    base: dict[str, Any] = {
        "name": before.name,
        "kind": kind,
        "addr": before.addr,
        "line": before_entry.line,
        "output": before.output,
    }
    rows: list[DiffRow] = []
    if before.filter_type != after.filter_type:
        rows.append(DiffRow(field="type", old=before.filter_type, new=after.filter_type, **base))
    if before.bypass != after.bypass:
        rows.append(
            DiffRow(
                field="bypass",
                old=_bypass_text(before.bypass),
                new=_bypass_text(after.bypass),
                note="bypass=0 means the slot is applied (§7)",
                **base,
            )
        )
    for name, old, new in (
        ("freq_hz", before.freq_hz, after.freq_hz),
        ("q", before.q, after.q),
        ("boost_db", before.boost_db, after.boost_db),
    ):
        if old != new:
            rows.append(DiffRow(field=name, old=_g(old), new=_g(new), **base))
    old_words, new_words = before.coefficients, after.coefficients
    if old_words != new_words:
        changed = tuple(
            i for i, (a, b) in enumerate(zip(old_words, new_words, strict=True)) if a != b
        )
        rows.append(
            DiffRow(
                field="coefficients",
                old=_word_summary(old_words, new_words, changed, old=True),
                new=_word_summary(old_words, new_words, changed, old=False),
                words=changed,
                note=f"{len(changed)} of {len(old_words)} coefficient words moved",
                **base,
            )
        )
    elif before_entry.hex_text != after_entry.hex_text:
        changed = tuple(
            i
            for i, (a, b) in enumerate(
                zip(before_entry.hex_words, after_entry.hex_words, strict=False)
            )
            if a != b
        )
        unused = all(
            before.sections[i // 5].is_identity and after.sections[i // 5].is_identity
            for i in changed
            if i // 5 < len(before.sections) and i // 5 < len(after.sections)
        )
        rows.append(
            DiffRow(
                field="padding" if unused else "hex",
                old=_word_summary(old_words, new_words, changed, old=True),
                new=_word_summary(old_words, new_words, changed, old=False),
                real=False,
                words=changed,
                note=(
                    "same values: the sign of zero in the unused (bypassed) sections of a"
                    " fourth-order slot (§3, §6.1)"
                    if unused
                    else "same values, different bytes: the sign of zero is decoration (§3)"
                ),
                **base,
            )
        )
    if before_entry.dec_text != after_entry.dec_text and all(
        row.field != "coefficients" for row in rows
    ):
        rows.append(
            DiffRow(
                field="dec",
                old=before_entry.dec_text,
                new=after_entry.dec_text,
                real=False,
                note="same values, different rendering of them (§6)",
                **base,
            )
        )
    return rows


def _bypass_text(bypass: int) -> str:
    return f"{bypass} ({'applied' if bypass == 0 else 'bypassed'})"


def _prologue_rows(before: DeviceConfig, after: DeviceConfig) -> list[DiffRow]:
    """The prologue scalars: versions, the device counter and ``<lastsaved>`` (§1)."""
    rows: list[DiffRow] = []
    for name, kind, old, new in (
        ("settings version", "version", before.settings_version, after.settings_version),
        ("settings defn", "version", before.settings_defn, after.settings_defn),
        ("dspversion", "firmware", before.dspversion, after.dspversion),
        ("timestamp", "timestamp", str(before.timestamp), str(after.timestamp)),
        (
            "lastsaved",
            "timestamp",
            f"{before.lastsaved_ms}",
            f"{after.lastsaved_ms}",
        ),
    ):
        if old != new:
            rows.append(DiffRow(name=name, kind=kind, field="text", old=old, new=new))
    return rows


def _label_rows(before: DeviceConfig, after: DeviceConfig) -> list[DiffRow]:
    """The sixteen ``<label>`` texts - the names the desktop app shows for the inputs/outputs."""
    rows: list[DiffRow] = []
    for number in range(1, len(before.input_labels) + 1):
        old, new = before.input_labels[number - 1], after.input_labels[number - 1]
        if old != new:
            rows.append(
                DiffRow(name=f"Input{number}", kind="label", field="text", old=old, new=new)
            )
    for number in range(1, len(before.output_labels) + 1):
        old, new = before.output_labels[number - 1], after.output_labels[number - 1]
        if old != new:
            rows.append(
                DiffRow(
                    name=f"Output{number}",
                    kind="label",
                    field="text",
                    old=old,
                    new=new,
                    output=number,
                )
            )
    return rows


def diff_configs(
    before: DeviceConfig,
    after: DeviceConfig,
    *,
    ignore: Iterable[str] | str | None = None,
) -> DiffReport:
    """Per-output delta table between two parsed presets (``minirew xml diff``).

    Compared by *value*: two files whose coefficient words differ only by the sign of zero
    did not change (§3), and neither did one that only re-stamped ``<lastsaved>``.
    """
    spec = Ignore.parse(ignore)
    rows: list[DiffRow] = list(_prologue_rows(before, after))
    rows += _label_rows(before, after)

    slots_a = {slot.name: slot for slot in before.filter_slots()}
    slots_b = {slot.name: slot for slot in after.filter_slots()}
    names = sorted(
        set(before.raw) | set(after.raw),
        key=lambda name: (before.raw[name] if name in before.raw else after.raw[name]).addr,
    )
    only_before: list[str] = []
    only_after: list[str] = []
    for name in names:
        entry_a, entry_b = before.raw.get(name), after.raw.get(name)
        if entry_a is None or entry_b is None:
            entry = entry_a or entry_b
            if entry is None:  # pragma: no cover - the name came from one of the two dicts
                continue
            (only_after if entry_a is None else only_before).append(name)
            rows.append(
                DiffRow(
                    name=name,
                    kind=element_kind(name, tag=entry.tag),
                    field="element",
                    old="present" if entry_a is not None else "absent",
                    new="absent" if entry_b is None else "present",
                    addr=entry.addr,
                    line=entry.line,
                    output=output_of(name),
                    note=(
                        "one preset has an element the other does not:"
                        " not the same device or format"
                    ),
                )
            )
            continue
        if entry_a.tag == "filter" and entry_b.tag == "filter":
            slot_a, slot_b = slots_a.get(name), slots_b.get(name)
            if slot_a is not None and slot_b is not None:
                rows += _filter_rows(slot_a, slot_b, entry_a, entry_b)
                continue
        rows += _item_rows(entry_a, entry_b, element_kind(name, tag=entry_a.tag))

    shown: list[DiffRow] = []
    suppressed: list[DiffRow] = []
    for row in rows:
        token = spec.test(name=row.name, kind=row.kind, addr=row.addr, real=row.real)
        if token:
            suppressed.append(replace(row, ignored=token))
        else:
            shown.append(row)
    shown.sort(key=_diff_sort_key)
    suppressed.sort(key=_diff_sort_key)
    return DiffReport(
        before=before.document.source,
        after=after.document.source,
        ignore=spec.tokens,
        rows=tuple(shown),
        suppressed=tuple(suppressed),
        only_before=tuple(only_before),
        only_after=tuple(only_after),
    )


def diff_files(
    before: str | Path,
    after: str | Path,
    *,
    ignore: Iterable[str] | str | None = None,
) -> DiffReport:
    """Read two settings XMLs and diff them (``minirew xml diff``)."""
    return diff_configs(load_settings(before), load_settings(after), ignore=ignore)


# =================================================================================
# validate
# =================================================================================


@dataclass(frozen=True)
class CompressorLimits:
    """Ranges the six ``COMP_<n>_0_*`` words have to live inside (§4.1).

    Every reference preset carries the factory defaults untouched, so these are sanity
    bounds around the observed values rather than numbers the format states; a preset that
    moves outside them is a preset somebody configured deliberately, and it deserves a look.
    """

    threshold_dbfs: tuple[float, float] = (-120.0, 0.0)
    makeup_gain_db: tuple[float, float] = (-24.0, 24.0)
    ratio: tuple[float, float] = (1.0, 32.0)
    knee_db: tuple[float, float] = (0.0, 24.0)
    attack_ms: tuple[float, float] = (0.0, 2000.0)
    release_ms: tuple[float, float] = (0.0, 2000.0)


@dataclass(frozen=True)
class ValidationLimits:
    """What a preset has to live inside.

    Two sources, and the names keep them apart.  The frequency, gain and Q ranges are the
    device's when left at their defaults (one biquad at up to Nyquist, a trim that cannot
    mute or blow a driver) and the operator's when built from a config with
    :meth:`from_config`, which is what ``minirew xml validate -c cfg.toml`` does: the same
    :class:`~minirew.minidsp.config_write.WriteLimits` the writer refuses a plan with.
    """

    trim_db: tuple[float, float] = (-40.0, 15.0)
    delay_ms: tuple[float, float] = (0.0, DEFAULT_MAX_DELAY_MS)
    peq_freq_hz: tuple[float, float] = (1.0, DEFAULT_SAMPLE_RATE_HZ / 2)
    peq_gain_db: tuple[float, float] = (-40.0, 40.0)
    peq_q: tuple[float, float] = (0.05, 64.0)
    crossover_freq_hz: tuple[float, float] = (1.0, DEFAULT_SAMPLE_RATE_HZ / 2)
    peq_slots_per_output: int = PEQ_SLOTS_PER_OUTPUT
    headroom_db: float = 18.0
    compressor: CompressorLimits = field(default_factory=CompressorLimits)
    #: Values the reference presets carry (§10: nothing else is on disk to compare against).
    known_settings_versions: tuple[str, ...] = ("1.1.17",)
    known_settings_defns: tuple[str, ...] = ("2.0",)
    known_dspversions: tuple[str, ...] = ("113",)
    observed_statuses: tuple[int, ...] = (0, 1, 2, 3)
    sample_rate_hz: int = DEFAULT_SAMPLE_RATE_HZ

    @classmethod
    def from_write_limits(cls, limits: WriteLimits, **kw: Any) -> ValidationLimits:
        """Reuse the ranges :class:`~minirew.minidsp.config_write.WriteLimits` states."""
        return cls(
            trim_db=limits.trim_db,
            delay_ms=limits.delay_ms,
            peq_freq_hz=limits.peq_freq_hz,
            peq_gain_db=limits.peq_gain_db,
            peq_q=limits.peq_q,
            peq_slots_per_output=limits.peq_slots_per_output,
            headroom_db=limits.headroom_db,
            **kw,
        )

    @classmethod
    def from_config(cls, config: AppConfig | Any, **kw: Any) -> ValidationLimits:
        """The limits a resolved :class:`~minirew.config.AppConfig` sets, via ``WriteLimits``."""
        return cls.from_write_limits(WriteLimits.from_config(config), **kw)


@dataclass(frozen=True, slots=True)
class Finding:
    """One problem with a preset, and the pointer into the file that shows it.

    ``name``/``addr``/``line`` are the three coordinates the format makes available (§2):
    the element, its word address and the line its element starts on, which is what makes
    ``minirew xml validate`` usable on a 3 400-line file you did not write.
    """

    severity: str
    check: str
    message: str
    name: str | None = None
    addr: int | None = None
    line: int | None = None
    output: int | None = None

    @property
    def where(self) -> str:
        """The pointer part: ``DGain_2_0 (addr 930, line 1942)``, or just ``line 1``."""
        extras = [
            part
            for part in (
                f"addr {self.addr}" if self.addr is not None else "",
                f"line {self.line}" if self.line is not None else "",
            )
            if part
        ]
        if self.name and extras:
            return f"{self.name} ({', '.join(extras)})"
        if self.name:
            return self.name
        return ", ".join(extras)

    def render(self) -> str:
        """One line for the terminal: ``error [dec/hex] DGain_2_0 (addr 930): ...``."""
        parts = [self.severity]
        if self.check:
            parts.append(f"[{self.check}]")
        where = self.where
        if where:
            parts.append(f"{where}:")
        parts.append(self.message)
        return " ".join(parts)

    def to_mapping(self) -> dict[str, Any]:
        return {
            "severity": self.severity,
            "check": self.check,
            "message": self.message,
            "name": self.name,
            "addr": self.addr,
            "line": self.line,
            "output": self.output,
        }


@dataclass(slots=True)
class Tally:
    """One row of the validator's check table: how much was looked at, how much of it moved."""

    name: str
    items: int = 0
    flagged: int = 0


@dataclass
class ValidationReport:
    """Everything ``minirew xml validate`` prints, as data."""

    source: str
    findings: list[Finding] = field(default_factory=list)
    tallies: list[Tally] = field(default_factory=list)
    config: DeviceConfig | None = None
    #: False when the file could not be parsed at all: then the one finding is the parse error.
    readable: bool = True

    # ---------------------------------------------------------------- record
    def record(self, check: str, items: int = 1) -> Tally:
        """Say that ``items`` things were checked under ``check`` and return its tally."""
        for tally in self.tallies:
            if tally.name == check:
                tally.items += items
                return tally
        tally = Tally(name=check, items=items)
        self.tallies.append(tally)
        return tally

    def _flag(self, severity: str, check: str, message: str, **kw: Any) -> Finding:
        finding = Finding(severity=severity, check=check, message=message, **kw)
        self.findings.append(finding)
        self.record(check, 0).flagged += 1
        return finding

    def error(self, check: str, message: str, **kw: Any) -> Finding:
        return self._flag("error", check, message, **kw)

    def warning(self, check: str, message: str, **kw: Any) -> Finding:
        return self._flag("warning", check, message, **kw)

    # ---------------------------------------------------------------- verdict
    @property
    def errors(self) -> tuple[Finding, ...]:
        return tuple(f for f in self.findings if f.severity == "error")

    @property
    def warnings(self) -> tuple[Finding, ...]:
        return tuple(f for f in self.findings if f.severity == "warning")

    @property
    def ok(self) -> bool:
        return not self.errors

    def exit_code(self, *, strict: bool = False) -> int:
        """0 valid (warnings allowed), 1 not - the ticket's non-zero exit for failures."""
        if self.errors or (strict and self.warnings):
            return 1
        return 0

    def header(self) -> list[str]:
        counts = (
            f" - {_plural(len(self.errors), 'error', plural='errors')}"
            f", {_plural(len(self.warnings), 'warning')}"
            if self.findings
            else f" - clean ({len(self.tallies)} checks)"
        )
        lines = [f"{self.source}: {'PASS' if self.ok else 'FAIL'}{counts}"]
        if self.config is not None:
            lines.append(
                f"miniDSP Flex HT settings {self.config.settings_version}"
                f" defn {self.config.settings_defn} dspversion {self.config.dspversion} -"
                f" {self.config.element_count} elements / {self.config.word_count} words"
            )
        return lines

    def tally_table(self) -> str:
        return format_table(
            ["check", "items", "flagged"],
            [[t.name, t.items, t.flagged] for t in self.tallies],
            align="<<>",
        )

    def text(self, *, strict: bool = False) -> str:
        lines = self.header()
        if self.findings:
            lines.append("")
            lines.extend(f"  {finding.render()}" for finding in self.findings)
        lines += ["", self.tally_table()]
        if strict and self.warnings:
            lines.append("")
            lines.append("--strict: the warning(s) above are failures too")
        return "\n".join(lines)

    def to_mapping(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "readable": self.readable,
            "valid": self.ok,
            "errors": len(self.errors),
            "warnings": len(self.warnings),
            "findings": [finding.to_mapping() for finding in self.findings],
            "checks": [
                {"name": t.name, "items": t.items, "flagged": t.flagged} for t in self.tallies
            ],
            "device": None
            if self.config is None
            else {
                "settings_version": self.config.settings_version,
                "settings_defn": self.config.settings_defn,
                "dspversion": self.config.dspversion,
                "element_count": self.config.element_count,
                "word_count": self.config.word_count,
                "sample_rate_hz": self.config.sample_rate_hz,
            },
        }


def _entry_kwargs(entry: RawEntry) -> dict[str, Any]:
    """The three pointers a finding about one element carries."""
    return {
        "name": entry.name,
        "addr": entry.addr,
        "line": entry.line,
        "output": output_of(entry.name),
    }


def _dec_hex_problems(entry: RawEntry, *, sample_rate_hz: int) -> list[str]:
    """Why an element's ``dec`` text is not a rendering of its ``hex`` words (if it is not).

    The relation the format keeps (§3, §6) is ``f32hex(float(dec)) == hex`` for the float
    families and ``int(dec) == int(hex, 16)`` for the integer ones - except ``Delay_*``,
    whose ``dec`` is milliseconds and whose ``hex`` is whole samples (§3).  Signed zeros are
    let through: ``dec`` prints ``0`` where ``hex`` prints ``80000000``, in all three
    reference presets, and that is the file being itself rather than being wrong.
    """
    family = find_family(entry.name)
    encoding = family[0].encoding if family else "float32_be"
    dec_words, hex_words = entry.dec_words, entry.hex_words
    if len(dec_words) != len(hex_words):  # pragma: no cover - the reader refuses a ragged one
        return [f"<dec> carries {len(dec_words)} values but <hex> carries {len(hex_words)}"]
    problems: list[str] = []
    for dec, word in zip(dec_words, hex_words, strict=True):
        try:
            number = float(dec)
        except ValueError:  # pragma: no cover - the reader refuses these first
            problems.append(f"<dec> {dec!r} is not a number")
            continue
        if encoding == "uint32_be":
            stored = hexu32(word, where=entry.name)
            if entry.name.startswith("Delay"):
                want = ms_to_samples(number, sample_rate_hz)
                if want != stored:
                    problems.append(
                        f"<dec>{dec} ms is {want} samples at {sample_rate_hz} Hz,"
                        f" <hex> says {stored}"
                    )
            elif int(number) != stored:
                problems.append(f"<dec>{dec} does not match <hex>{word} ({stored})")
        elif f32hex(number) != word and number != hexf32(word, where=entry.name):
            problems.append(
                f"<dec>{dec} quantises to <hex>{f32hex(number)}, the file says <hex>{word}"
            )
    return problems


def _check_structure(
    report: ValidationReport, config: DeviceConfig, limits: ValidationLimits
) -> None:
    """The document-level rules of §9's reader: the count, the tiling, the versions, the labels."""
    report.record("structure")
    if config.element_count != ELEMENT_COUNT:
        report.error(
            "structure",
            f"{config.element_count} elements, not the {ELEMENT_COUNT} a Flex HT preset has",
        )
    report.record("structure")
    if config.word_count != WORD_COUNT:
        report.error(
            "structure",
            f"the elements tile {config.word_count} words, not the {WORD_COUNT} of §2",
        )

    for value, known, what in (
        (config.settings_version, limits.known_settings_versions, "<setting version>"),
        (config.settings_defn, limits.known_settings_defns, "<setting defn>"),
        (config.dspversion, limits.known_dspversions, "<dspversion>"),
    ):
        report.record("versions")
        if value not in known:
            report.warning(
                "versions",
                f"{what} is {value!r}, which none of the reference presets carry (§10):"
                " a newer format is possible and this reader may be reading it wrong",
            )

    for kind, count in (("input", len(config.input_labels)), ("output", len(config.output_labels))):
        report.record("labels", count)
        if count != PORT_COUNT:
            report.error(
                "labels",
                f"{count} {kind} labels, not {PORT_COUNT}",
            )
            continue
        for number in range(1, count + 1):
            text = config.input_label(number) if kind == "input" else config.output_label(number)
            if not text.strip():
                report.warning(
                    "labels",
                    f"{kind} {number} has an empty label",
                    output=number if kind == "output" else None,
                )


def _pointers(config: DeviceConfig, name: str, output: int) -> dict[str, Any]:
    """Where a scalar lives, for a finding: name, addr, line and the output it belongs to."""
    entry = config.raw.get(name)
    if entry is None:  # pragma: no cover - the reader refuses a preset without these
        return {"name": name, "output": output}
    return _entry_kwargs(entry)


#: ``CompressorParams`` field -> the ``COMP_<n>_0_*`` element that carries it (§5).
_COMPRESSOR_ELEMENTS: Final[dict[str, str]] = {
    "threshold_dbfs": "COMP_{n}_0_threshold",
    "makeup_gain_db": "COMP_{n}_0_gain",
    "ratio": "COMP_{n}_0_ratio",
    "knee_db": "COMP_{n}_0_knee",
    "attack_ms": "COMP_{n}_0_atime",
    "release_ms": "COMP_{n}_0_rtime",
}


def _check_scalars(
    report: ValidationReport, config: DeviceConfig, limits: ValidationLimits
) -> None:
    """Gains, delays, the compressor, the status flags and every word's finiteness."""
    for channel in config.channels:
        report.record("gain", 2)
        for value, name, bounds in (
            (channel.gain_db, f"DGain_{channel.number}_0", limits.trim_db),
            (channel.bm_gain_db, f"BM_DGain_{channel.number}", limits.trim_db),
        ):
            if not bounds[0] <= value <= bounds[1]:
                report.error(
                    "gain",
                    f"trims to {value:g} dB, outside {bounds[0]:g}..{bounds[1]:g} dB",
                    **_pointers(config, name, channel.number),
                )
        report.record("delay")
        low, high = limits.delay_ms
        if not low <= channel.delay_ms <= high:
            report.error(
                "delay",
                f"delays {channel.delay_ms:.2f} ms ({channel.delay_samples} samples),"
                f" outside {low:g}..{high:g} ms",
                **_pointers(config, f"Delay_{channel.number}_0", channel.number),
            )
        report.record("compressor", 6)
        values = {
            "threshold_dbfs": channel.compressor.threshold_dbfs,
            "makeup_gain_db": channel.compressor.makeup_gain_db,
            "ratio": channel.compressor.ratio,
            "knee_db": channel.compressor.knee_db,
            "attack_ms": channel.compressor.attack_ms,
            "release_ms": channel.compressor.release_ms,
        }
        for field_name, value, bounds in (
            ("threshold_dbfs", values["threshold_dbfs"], limits.compressor.threshold_dbfs),
            ("makeup_gain_db", values["makeup_gain_db"], limits.compressor.makeup_gain_db),
            ("ratio", values["ratio"], limits.compressor.ratio),
            ("knee_db", values["knee_db"], limits.compressor.knee_db),
            ("attack_ms", values["attack_ms"], limits.compressor.attack_ms),
            ("release_ms", values["release_ms"], limits.compressor.release_ms),
        ):
            if not bounds[0] <= value <= bounds[1]:
                report.error(
                    "compressor",
                    f"is {value:g}, outside {bounds[0]:g}..{bounds[1]:g}",
                    **_pointers(
                        config,
                        _COMPRESSOR_ELEMENTS[field_name].format(n=channel.number),
                        channel.number,
                    ),
                )
        report.record("polarity")
        if channel.polarity != 0.0:
            report.warning(
                "polarity",
                f"is {channel.polarity:g}; every reference preset carries 0, so the active"
                " level is undetermined (§10)",
                **_pointers(config, f"polarity_out_{channel.number}_0", channel.number),
            )

    for entry in config.raw.values():
        if element_kind(entry.name) != "status":
            continue
        report.record("status")
        value = hexu32(entry.hex_words[0], where=entry.name)
        if value not in limits.observed_statuses:
            report.warning(
                "status",
                f"status word is {value}, outside the observed vocabulary {limits.observed_statuses}"
                " (§4, §10)",
                **_entry_kwargs(entry),
            )
    report.record("finite", len(config.raw))
    for entry in config.raw.values():
        for word in entry.hex_words:
            value = hexf32(word, where=entry.name)
            if not math.isfinite(value):
                report.error(
                    "finite",
                    f"<hex>{word} decodes to {value}, which is not a number the device can load",
                    **_entry_kwargs(entry),
                )
                break


def _check_dec_hex(report: ValidationReport, config: DeviceConfig) -> None:
    """Every element's ``dec`` must be a rendering of its own ``hex`` (§3, §6)."""
    report.record("dec/hex", len(config.raw))
    for entry in config.raw.values():
        for problem in _dec_hex_problems(entry, sample_rate_hz=config.sample_rate_hz):
            report.error("dec/hex", problem, **_entry_kwargs(entry))


def _check_filters(
    report: ValidationReport, config: DeviceConfig, limits: ValidationLimits
) -> None:
    """Slot geometry, the metadata ranges that still mean something, and the imported slots."""
    for slot in config.filter_slots():
        entry = config.raw[slot.name]
        kwargs = _entry_kwargs(entry)
        report.record("geometry")
        want_sections = 1 if slot.family.startswith("PEQ") else 4
        if len(slot.sections) != want_sections:
            report.error(
                "geometry",
                f"a {slot.family} slot carries {len(slot.sections)} biquad section(s),"
                f" §6.1 says {want_sections}",
                **kwargs,
            )
        report.record("filter-type")
        if slot.filter_type not in KNOWN_FILTER_TYPES:
            report.error(
                "filter-type",
                f"type {slot.filter_type!r} is outside the observed vocabulary",
                **kwargs,
            )
        report.record("bypass")
        if slot.bypass not in (0, 1):
            report.error(
                "bypass",
                f"<bypass>{slot.bypass}</bypass> is neither 0 (applied) nor 1 (bypassed)",
                **kwargs,
            )
        if want_sections > 1 and len(slot.active_sections) > 2:
            report.warning(
                "geometry",
                "sections 3-4 of a fourth-order slot carry a filter: §9 tells a writer to"
                " leave them the identity, and the device may ignore what is there",
                **kwargs,
            )
        if not slot.applied or slot.is_pass_through:
            # Nothing in the path, so its metadata is decoration: an empty slot sits on the
            # factory frequency ladder at 0 dB (§6.1) and is nobody's out-of-range filter.
            continue
        if not slot.metadata_is_authoritative:
            report.record("imported")
            try:
                decode_peaking(slot.active_sections[0], sample_rate_hz=config.sample_rate_hz)
            except BiquadDesignError as exc:
                report.warning(
                    "imported",
                    f"type=adv slot whose coefficients are not an invertible peaking section"
                    f" ({exc}); only the words can be published (§6.3)",
                    **kwargs,
                )
            continue
        if slot.family.startswith("PEQ"):
            report.record("peq-range", 3)
            for value, bounds, what in (
                (slot.freq_hz, limits.peq_freq_hz, "freq"),
                (slot.q, limits.peq_q, "q"),
                (slot.boost_db, limits.peq_gain_db, "boost"),
            ):
                if not bounds[0] <= value <= bounds[1]:
                    report.error(
                        "peq-range",
                        f"applied PEQ has {what} {value:g}, outside {bounds[0]:g}..{bounds[1]:g}",
                        **kwargs,
                    )
        else:
            report.record("crossover-range")
            if not limits.crossover_freq_hz[0] <= slot.freq_hz <= limits.crossover_freq_hz[1]:
                report.error(
                    "crossover-range",
                    f"applied crossover is at {slot.freq_hz:g} Hz, outside"
                    f" {limits.crossover_freq_hz[0]:g}..{limits.crossover_freq_hz[1]:g} Hz",
                    **kwargs,
                )

    for channel in config.channels:
        live = channel.active_peq
        report.record("peq-count")
        if len(live) > limits.peq_slots_per_output:
            report.error(
                "peq-count",
                f"{len(live)} applied PEQ filters, and the limit is"
                f" {limits.peq_slots_per_output} slots per output",
                output=channel.number,
            )
        boost = sum(max(slot.boost_db, 0.0) for slot in live)
        report.record("headroom")
        if boost > limits.headroom_db:
            report.warning(
                "headroom",
                f"applied PEQ adds {boost:.1f} dB of boost, above the {limits.headroom_db:g} dB"
                " headroom budget: the signal will clip before it reaches the amp",
                output=channel.number,
            )


def _check_telemetry(report: ValidationReport, config: DeviceConfig) -> None:
    """Meters, mixer cells and polarity cells: all zero in every saved preset (§8, §10)."""
    groups = (
        (
            "meters",
            "meter",
            "meter word is not 0 - a saved preset carries telemetry the device"
            " overwrites while running, so this file looks like a live read (§4, §8)",
        ),
        (
            "mixer",
            "bm_mixer",
            "bass-management mixer cell is not 0: its encoding is"
            " undetermined, so minirew cannot promise to write this file back faithfully (§10)",
        ),
        (
            "mixer",
            "out_mixer",
            "output mixer cell is not 0: its encoding is undetermined,"
            " so minirew cannot promise to write this file back faithfully (§10)",
        ),
    )
    for check, kind, message in groups:
        offenders = [
            entry
            for entry in config.raw.values()
            if element_kind(entry.name) == kind
            and any(word not in ("00000000", "80000000") for word in entry.hex_words)
        ]
        report.record(check, sum(1 for e in config.raw.values() if element_kind(e.name) == kind))
        if offenders:
            first = offenders[0]
            report.warning(
                check,
                f"{_plural(len(offenders), 'element')} with a non-zero cell, e.g."
                f" {first.hex_text} - {message}",
                **_entry_kwargs(first),
            )


def validate_config(
    config: DeviceConfig, *, limits: ValidationLimits | None = None
) -> ValidationReport:
    """Run every schema and limit check over a parsed preset (``minirew xml validate``)."""
    limits = limits or ValidationLimits()
    report = ValidationReport(source=config.document.source, config=config)
    _check_structure(report, config, limits)
    _check_dec_hex(report, config)
    _check_scalars(report, config, limits)
    _check_filters(report, config, limits)
    _check_telemetry(report, config)
    return report


#: Which check name each parse error belongs to, so the finding says what kind of broke it is.
_PARSE_CHECK: Final[dict[type[SettingsXmlError], str]] = {
    MalformedSettingsError: "parse",
    HexWordError: "hex-word",
    AddressMapError: "address-map",
    UnknownFilterTypeError: "filter-type",
}


def _parse_pointers(message: str) -> dict[str, Any]:
    """Pull whatever a reader's error message says about where the problem is.

    The reader names the element it choked on and, for the well-formedness errors, the line
    expat stopped at - both are in the message, and both are what a person at a terminal
    needs in order to find the thing in a 3 400-line file.
    """
    kw: dict[str, Any] = {}
    line = _RE_LINE_IN_ERROR.search(message)
    if line:
        kw["line"] = int(line.group(1))
    named = _RE_LEADING_NAME.match(message)
    if named:
        kw["name"] = named.group(1)
        kw["output"] = output_of(kw["name"])
    return kw


def validate_file(path: str | Path, *, limits: ValidationLimits | None = None) -> ValidationReport:
    """Read one settings XML and validate it (``minirew xml validate``).

    A file the reader refuses is a finding with a pointer, not a traceback: the point of the
    command is to be run over a directory of somebody's old presets and say which ones - and
    which lines of them - are not Flex HT settings files.
    """
    where = Path(path)
    if not where.is_file():
        raise FileNotFoundError(f"no settings file: {where}")
    data = where.read_bytes()
    try:
        config = loads(data, source=str(where))
    except SettingsXmlError as exc:
        report = ValidationReport(source=str(where), readable=False)
        check = _PARSE_CHECK.get(type(exc), "parse")
        message = str(exc)
        if message.startswith(f"{where}:"):
            message = message[len(str(where)) :].lstrip(": ")
        pointers = _parse_pointers(message)
        named = pointers.get("name")
        if isinstance(named, str):
            if message.startswith(f"{named}:"):
                message = message[len(named) + 1 :].lstrip()
            else:
                message = re.sub(rf"\A{re.escape(named)} \(line \d+\)\s*", "", message)
        report.record(check)
        report.error(check, message, **pointers)
        return report
    return validate_config(config, limits=limits)
