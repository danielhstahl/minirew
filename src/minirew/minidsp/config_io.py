"""Read a miniDSP Flex HT settings XML into a :class:`DeviceConfig`.

This format has no vendor schema.  The contract this module implements is
``docs/minidsp-xml.md`` (with the reasoning in
``docs/adr/0001-flex-ht-settings-xml-schema.md``) and the evidence is the three real
presets under ``tests/fixtures/minidsp/``.  ``§N`` below means a section of that
document.  The reader rules that come out of it, in one place:

* **``hex`` is the value, ``dec`` is a rendering** (doc §3, ADR decision 1).  Every
  decoded number here comes from ``hex``; the ``dec`` text is retained but never trusted,
  because gains print the operator's rounded entry, ``0`` is printed where the word is
  negative zero, and ``Delay_*`` prints milliseconds where the word prints samples.
* **one flat 32-bit word address space** shared by ``<item>`` and ``<filter>`` (doc §2);
  the 29 documented name families are compiled into :data:`FAMILIES`, mirrored from
  ``data/minidsp_addr_map.json`` (a test keeps the two equal, so the package needs no
  data file at run time).
* **a name that is not in the map, or whose ``addr`` disagrees with the address derived
  from its name, is a different device** (doc §9.3): :class:`~minirew.errors.AddressMapError`.
* **``<bypass>0</bypass>`` means the slot is applied** (doc §7), exposed as
  :attr:`FilterSlot.applied` - the word's English sense is the other way round.
* **coefficients are ``[b0, b1, b2, -a1, -a2]``** with ``a0 = 1`` (doc §6.2), and for
  ``type="adv"`` the metadata is display decoration (doc §6.3), which
  :attr:`FilterSlot.metadata_is_authoritative` records.
* **delays travel as whole samples at 48 kHz** (doc §3); :attr:`ChannelConfig.delay_ms`
  is derived from the sample count, never carried around in milliseconds.
* **everything undetermined is preserved, not synthesised** (ADR decision 8): status
  words, meters, mixer cells and the template crossover pair are kept verbatim in
  :attr:`DeviceConfig.raw`, which is what lets :meth:`DeviceConfig.serialize` write an
  unmodified file back **byte for byte** - signed zeros included.

    from pathlib import Path
    from minirew.minidsp.config_io import parse

    cfg = parse(Path("tests/fixtures/minidsp/Flex HTx-settings-2.xml"))
    cfg.channel(7).gain_db                      # 0.7 dB: the SubFront trim
    cfg.slot("PEQ_7_1").applied                 # True: MSO's correction is live
    cfg.serialize() == Path(...).read_bytes()   # True, byte for byte
"""

from __future__ import annotations

import math
import re
import struct
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final
from xml.parsers import expat
from xml.sax.saxutils import escape

from ..errors import (
    AddressMapError,
    HexWordError,
    MalformedSettingsError,
    SettingsXmlError,
    UnknownFilterTypeError,
)
from ..util import utc_now

__all__ = [
    "COMPRESSOR_FACTORY_DEFAULTS",
    "CROSSOVER_SLOT_INDICES",
    "DEFAULT_SAMPLE_RATE_HZ",
    "ELEMENT_COUNT",
    "FAMILIES",
    "FAMILY_BY_PATTERN",
    "IDENTITY_SECTION",
    "KNOWN_FILTER_TYPES",
    "LABEL_KINDS",
    "LABEL_MAX_CHARS",
    "PEQ_SLOTS_PER_OUTPUT",
    "WORD_COUNT",
    "BassManagement",
    "Biquad",
    "ChannelConfig",
    "CompressorParams",
    "DeviceConfig",
    "Family",
    "FilterPair",
    "FilterSlot",
    "MeterBank",
    "MixerMatrix",
    "MixerRow",
    "RawEntry",
    "SettingsDocument",
    "clean_label_text",
    "dumps",
    "escape_attribute",
    "f32hex",
    "find_family",
    "hexf32",
    "hexu32",
    "loads",
    "ms_to_samples",
    "parse",
    "samples_to_ms",
    "u32hex",
]

#: Sample rate the ``Delay_*`` words imply; the file never states it (doc §3, ADR 3).
DEFAULT_SAMPLE_RATE_HZ: Final = 48000
#: ``<bypass>``/``<type>`` vocabulary actually observed (doc §6.3).
KNOWN_FILTER_TYPES: Final[frozenset[str]] = frozenset(
    {"PK", "adv", "LRLPF_4", "LRHPF_4", "BWLPF_4", "BWHPF_4"}
)
#: One pass-through biquad: ``b0 = 1``, everything else zero (signed zero included).
IDENTITY_SECTION: Final[tuple[float, float, float, float, float]] = (1.0, 0.0, 0.0, 0.0, 0.0)
#: PEQ slots per output (doc §5).
PEQ_SLOTS_PER_OUTPUT: Final = 10
#: Crossover slot indices - sparse on purpose, only 1 and 5 exist (doc §2.2).
CROSSOVER_SLOT_INDICES: Final[tuple[int, ...]] = (1, 5)
#: Inputs and outputs on a Flex HT.
PORT_COUNT: Final = 8
#: Elements and words of a complete Flex HT preset (doc §2).
ELEMENT_COUNT: Final = 690
WORD_COUNT: Final = 1656
#: Words in one output block, and the block's first word (doc §5).
OUTPUT_BLOCK_WORDS: Final = 104
OUTPUT_BLOCK_BASE: Final = 824
#: Decimal places the file prints for gains (0.1 dB) and delays (2 dp ms) (doc §4.1).
GAIN_DECIMALS: Final = 1
DELAY_DECIMALS: Final = 2
#: Compressor values every reference preset carries untouched (doc §4.1).
COMPRESSOR_FACTORY_DEFAULTS: Final[dict[str, float]] = {
    "threshold_dbfs": -30.0,
    "makeup_gain_db": 0.0,
    "ratio": 4.0,
    "knee_db": 20.0,
    "attack_ms": 40.0,
    "release_ms": 100.0,
}
#: Value children, in the order the files write them (doc §1, §6).
ITEM_CHILDREN: Final[tuple[str, ...]] = ("dec", "hex")
FILTER_CHILDREN: Final[tuple[str, ...]] = ("freq", "q", "boost", "type", "bypass", "dec", "hex")
#: Prologue scalars, in order.
PROLOGUE_SCALARS: Final[tuple[str, ...]] = ("timestamp", "lastsaved", "dspversion")

_RE_HEX_WORD: Final = re.compile(r"\A[0-9a-fA-F]{8}\Z")
_RE_DIGITS: Final = re.compile(r"\A\d+\Z")


# =================================================================================
# word codecs
# =================================================================================


def hexf32(word: str, *, where: str = "") -> float:
    """Decode one ``hex`` word as big-endian IEEE-754 binary32 (exact: it fits a double).

    ``where`` names the element in the error message; a word that is not eight hex digits
    is a corrupt file, not a value, and raises :class:`~minirew.errors.HexWordError`.
    """
    if not _RE_HEX_WORD.match(word):
        raise HexWordError(f"{where or 'hex word'}: {word!r} is not 8 hex digits")
    return struct.unpack(">f", bytes.fromhex(word))[0]


def f32hex(value: float) -> str:
    """Encode a value the way the file does: binary32, big-endian, 8 lower-case digits."""
    return struct.pack(">f", float(value)).hex()


def hexu32(word: str, *, where: str = "") -> int:
    """Decode one integer word (``*_status``, ``Delay_*``): big-endian unsigned 32 bit."""
    if not _RE_HEX_WORD.match(word):
        raise HexWordError(f"{where or 'hex word'}: {word!r} is not 8 hex digits")
    return int(word, 16)


def u32hex(value: int) -> str:
    """Encode an integer word; negative and over-wide counts are refused."""
    if not 0 <= int(value) <= 0xFFFFFFFF:
        raise HexWordError(f"{value} does not fit one unsigned 32-bit word")
    return format(int(value), "08x")


def samples_to_ms(samples: int, sample_rate_hz: int = DEFAULT_SAMPLE_RATE_HZ) -> float:
    """Milliseconds a sample count is, to the 2 dp the file prints (doc §3)."""
    return round(int(samples) * 1000.0 / sample_rate_hz, DELAY_DECIMALS)


def ms_to_samples(delay_ms: float, sample_rate_hz: int = DEFAULT_SAMPLE_RATE_HZ) -> int:
    """Sample count a delay in milliseconds becomes; round-to-nearest (doc §3)."""
    return int(math.floor(float(delay_ms) * sample_rate_hz / 1000.0 + 0.5))


def _decode_hex_words(text: str, *, where: str) -> tuple[str, ...]:
    """Split a ``<hex>`` body into words and validate each one."""
    words = tuple(w.strip() for w in text.split(",")) if text.strip() else ()
    for word in words:
        if not _RE_HEX_WORD.match(word):
            raise HexWordError(f"{where}: {word!r} is not one 8-digit hex word")
    return words


def _decode_dec_values(text: str, *, where: str) -> tuple[str, ...]:
    """Split a ``<dec>`` body into entries; a bad one is a malformed file, not a value."""
    entries = tuple(w.strip() for w in text.split(",")) if text.strip() else ()
    for entry in entries:
        try:
            float(entry)
        except ValueError as exc:
            raise MalformedSettingsError(f"{where}: {entry!r} is not a number") from exc
    return entries


def escape_attribute(value: str) -> str:
    """Escape a value that goes inside a **quoted attribute** (doc §1's labels do).

    :func:`xml.sax.saxutils.escape` only covers element text; a double quote in an
    attribute would close it early, so ``"`` joins ``& < >`` here.  This is the one place
    the difference is handled, so a writer cannot forget it.
    """
    return escape(str(value), {'"': "&quot;", "'": "&apos;"})


#: How long a channel label may be.  The desktop app's own field is short and every label
#: in the three reference presets is 11 characters or fewer (``L-Surround``); a longer
#: string is a paste mistake, and a label that does not fit the column is a lie by
#: truncation.  Named here because the UI, the CLI and the API all refuse the same way.
LABEL_MAX_CHARS = 32

#: The two kinds of label a Flex HT preset holds (doc §1: sixteen ``<label>`` elements).
LABEL_KINDS = ("input", "output")


def _label_kind(kind: str) -> str:
    """``input``/``output``, accepting the shorthands a human types (``in``, ``out``, ``o``)."""
    text = str(kind).strip().lower().rstrip("s")
    if text in ("i", "in", "input"):
        return "input"
    if text in ("o", "out", "output"):
        return "output"
    raise MalformedSettingsError(
        f"a label is an input or an output, not {kind!r}; say `Input3` or `Output7`"
    )


def clean_label_text(text: str, *, where: str = "label") -> str:
    """Trim and check one label's text, refusing what the validator would only warn about.

    Doc §9's reader rule flags an *empty* label as a finding, so refusing one here is the
    stricter half of the same rule rather than a new rule: a rename that produced an empty
    label would leave a preset that ``xml validate`` complains about.
    """
    value = " ".join(str(text).split())
    if not value:
        raise MalformedSettingsError(f"{where}: a label needs some text to rename it to")
    if len(value) > LABEL_MAX_CHARS:
        raise MalformedSettingsError(
            f"{where}: {len(value)} characters is longer than a Flex HT label holds"
            f" ({LABEL_MAX_CHARS}); the desktop app's field is short, and a name that gets"
            " truncated on screen is a name nobody trusts"
        )
    if any(ord(char) < 32 for char in value):
        raise MalformedSettingsError(f"{where}: a label has no control characters in it")
    return value


def _replace_at(items: tuple[str, ...], index: int, value: str) -> tuple[str, ...]:
    """One immutable-tuple write, checked (a label that lands past the end is a bug)."""
    if not 0 <= index < len(items):
        raise MalformedSettingsError(f"no label {index + 1}: there are {len(items)}")
    return (*items[:index], value, *items[index + 1 :])


# =================================================================================
# the documented name families (mirror of data/minidsp_addr_map.json)
# =================================================================================


@dataclass(frozen=True)
class Family:
    """One documented ``<item>``/``<filter>`` name family and its address formula.

    Every family is affine in the index digits of its name:

        addr = base_addr + sum(stride_k * (index_k - base_index_k))

    ``index_values`` lists the index values that actually exist, which is how a sparse
    family (``BM_BPF_<n>_<m>`` only has ``m`` in {1, 5}) is kept sparse.  ``field`` says
    what the model wires the family to; ``write_policy`` is ``docs/minidsp-xml.md`` §8's
    verdict on whether a writer may touch it at all.
    """

    pattern: str
    regex: re.Pattern[str]
    element: str  # "item" or "filter"
    words: int
    base_addr: int
    base_indices: tuple[int, ...]
    strides: tuple[int, ...]
    index_values: tuple[tuple[int, ...], ...]
    encoding: str  # "float32_be" | "uint32_be"
    field: str
    write_policy: str  # "rewrite" | "preserve"

    def match(self, name: str) -> re.Match[str] | None:
        return self.regex.match(name)

    def address(self, indexes: Sequence[int]) -> int:
        """The word address the name claims, from the documented formula."""
        return self.base_addr + sum(
            stride * (index - base)
            for stride, index, base in zip(self.strides, indexes, self.base_indices, strict=True)
        )

    def allows(self, indexes: Sequence[int]) -> bool:
        return all(
            index in allowed for index, allowed in zip(indexes, self.index_values, strict=True)
        )

    @property
    def is_float(self) -> bool:
        return self.encoding == "float32_be"


def _family(
    pattern: str,
    element: str,
    words: int,
    base_addr: int,
    base_indices: tuple[int, ...],
    strides: tuple[int, ...],
    index_values: tuple[tuple[int, ...], ...],
    encoding: str,
    target: str,
    write_policy: str,
) -> Family:
    """One table row; the regex is the pattern with every ``N`` turned into a digit run."""
    return Family(
        pattern=pattern,
        regex=re.compile("^" + pattern.replace("N", r"(\d+)") + "$"),
        element=element,
        words=words,
        base_addr=base_addr,
        base_indices=base_indices,
        strides=strides,
        index_values=index_values,
        encoding=encoding,
        field=target,
        write_policy=write_policy,
    )


_EIGHT = (1, 2, 3, 4, 5, 6, 7, 8)
_ZERO_EIGHT = (0, 1, 2, 3, 4, 5, 6, 7)
_NINE = (1, 2, 3, 4, 5, 6, 7, 8, 9)
_TEN = (1, 2, 3, 4, 5, 6, 7, 8, 9, 10)
_SPARSE = CROSSOVER_SLOT_INDICES

#: The 29 families of a Flex HT preset, in document order.  Mirrored from
#: ``data/minidsp_addr_map.json``; ``tests/test_minidsp_config_io.py`` fails if the two
#: ever disagree, so the package carries no data file and cannot silently drift.
#:
#: Columns: the name pattern (every ``N`` stands for one index digit), the element, words
#: per entry, base word address, the index values that address sits at, the words per
#: index unit, the index values that exist, the word encoding, what the model wires the
#: family to (see :attr:`Family.field`) and the write policy of doc §8.
FAMILIES: Final[tuple[Family, ...]] = (  # fmt: off
    _family(
        "BM_BPF_ALL_N",
        "filter",
        20,
        0,
        (1,),
        (5,),
        (_SPARSE,),
        "float32_be",
        "bass_management.template_slot",
        "preserve",
    ),
    _family(
        "BM_DGain_N_status",
        "item",
        1,
        40,
        (1,),
        (1,),
        (_EIGHT,),
        "uint32_be",
        "bass_management.gain_status",
        "preserve",
    ),
    _family(
        "BM_DGain_N",
        "item",
        1,
        48,
        (1,),
        (1,),
        (_EIGHT,),
        "float32_be",
        "bass_management.gain",
        "rewrite",
    ),
    _family(
        "BM_Mixer_N_N_status",
        "item",
        1,
        56,
        (1, 1),
        (8, 1),
        (_NINE, _EIGHT),
        "uint32_be",
        "bass_management.mixer_status",
        "preserve",
    ),
    _family(
        "BM_Mixer_N_N",
        "item",
        1,
        128,
        (1, 1),
        (8, 1),
        (_NINE, _EIGHT),
        "float32_be",
        "bass_management.mixer_cell",
        "preserve",
    ),
    _family(
        "BM_Mixer_N_N_pol",
        "item",
        1,
        200,
        (1, 1),
        (8, 1),
        (_NINE, _EIGHT),
        "float32_be",
        "bass_management.mixer_pol",
        "preserve",
    ),
    _family(
        "BM_BPF_N_N",
        "filter",
        20,
        272,
        (1, 1),
        (40, 5),
        (_EIGHT, _SPARSE),
        "float32_be",
        "bass_management.crossover_slot",
        "rewrite",
    ),
    _family(
        "Out_Mixer_N_N_status",
        "item",
        1,
        592,
        (0, 0),
        (8, 1),
        (_ZERO_EIGHT, _ZERO_EIGHT),
        "uint32_be",
        "output_mixer.status",
        "preserve",
    ),
    _family(
        "Out_Mixer_N_N",
        "item",
        1,
        656,
        (0, 0),
        (8, 1),
        (_ZERO_EIGHT, _ZERO_EIGHT),
        "float32_be",
        "output_mixer.cell",
        "preserve",
    ),
    _family(
        "Out_Mixer_N_N_pol",
        "item",
        1,
        720,
        (0, 0),
        (8, 1),
        (_ZERO_EIGHT, _ZERO_EIGHT),
        "float32_be",
        "output_mixer.pol",
        "preserve",
    ),
    _family(
        "Meter_In_N", "item", 1, 784, (1,), (1,), (_EIGHT,), "float32_be", "meter.input", "preserve"
    ),
    _family(
        "Meter_D_In_N",
        "item",
        1,
        792,
        (1,),
        (1,),
        (_EIGHT,),
        "float32_be",
        "meter.d_input",
        "preserve",
    ),
    _family(
        "Meter_D_Out_N",
        "item",
        1,
        800,
        (1,),
        (1,),
        (_EIGHT,),
        "float32_be",
        "meter.d_output",
        "preserve",
    ),
    _family(
        "Meter_Comp_N",
        "item",
        1,
        808,
        (1,),
        (1,),
        (_EIGHT,),
        "float32_be",
        "meter.compressor",
        "preserve",
    ),
    _family(
        "Meter_Out_N",
        "item",
        1,
        816,
        (1,),
        (1,),
        (_EIGHT,),
        "float32_be",
        "meter.output",
        "preserve",
    ),
    _family(
        "DGain_N_N_status",
        "item",
        1,
        824,
        (1, 0),
        (104, 0),
        (_EIGHT, (0,)),
        "uint32_be",
        "channel.gain_status",
        "preserve",
    ),
    _family(
        "COMP_N_N_status",
        "item",
        1,
        825,
        (1, 0),
        (104, 0),
        (_EIGHT, (0,)),
        "uint32_be",
        "channel.compressor_status",
        "preserve",
    ),
    _family(
        "DGain_N_N",
        "item",
        1,
        826,
        (1, 0),
        (104, 0),
        (_EIGHT, (0,)),
        "float32_be",
        "channel.gain",
        "rewrite",
    ),
    _family(
        "COMP_N_N_threshold",
        "item",
        1,
        827,
        (1, 0),
        (104, 0),
        (_EIGHT, (0,)),
        "float32_be",
        "channel.compressor_threshold",
        "rewrite",
    ),
    _family(
        "COMP_N_N_gain",
        "item",
        1,
        828,
        (1, 0),
        (104, 0),
        (_EIGHT, (0,)),
        "float32_be",
        "channel.compressor_makeup_gain",
        "rewrite",
    ),
    _family(
        "COMP_N_N_ratio",
        "item",
        1,
        829,
        (1, 0),
        (104, 0),
        (_EIGHT, (0,)),
        "float32_be",
        "channel.compressor_ratio",
        "rewrite",
    ),
    _family(
        "COMP_N_N_knee",
        "item",
        1,
        830,
        (1, 0),
        (104, 0),
        (_EIGHT, (0,)),
        "float32_be",
        "channel.compressor_knee",
        "rewrite",
    ),
    _family(
        "COMP_N_N_atime",
        "item",
        1,
        831,
        (1, 0),
        (104, 0),
        (_EIGHT, (0,)),
        "float32_be",
        "channel.compressor_attack",
        "rewrite",
    ),
    _family(
        "COMP_N_N_rtime",
        "item",
        1,
        832,
        (1, 0),
        (104, 0),
        (_EIGHT, (0,)),
        "float32_be",
        "channel.compressor_release",
        "rewrite",
    ),
    _family(
        "Delay_N_N",
        "item",
        1,
        833,
        (1, 0),
        (104, 0),
        (_EIGHT, (0,)),
        "uint32_be",
        "channel.delay",
        "rewrite",
    ),
    _family(
        "Meter_N_N",
        "item",
        1,
        834,
        (1, 0),
        (104, 1),
        (_EIGHT, (0, 1, 2)),
        "float32_be",
        "channel.meter",
        "preserve",
    ),
    _family(
        "polarity_out_N_N",
        "item",
        1,
        837,
        (1, 0),
        (104, 0),
        (_EIGHT, (0,)),
        "float32_be",
        "channel.polarity",
        "preserve",
    ),
    _family(
        "PEQ_N_N",
        "filter",
        5,
        838,
        (1, 1),
        (104, 5),
        (_EIGHT, _TEN),
        "float32_be",
        "channel.peq_slot",
        "rewrite",
    ),
    _family(
        "BPF_N_N",
        "filter",
        20,
        888,
        (1, 1),
        (104, 5),
        (_EIGHT, _SPARSE),
        "float32_be",
        "channel.crossover_slot",
        "rewrite",
    ),
)  # fmt: on

#: ``pattern -> Family``.
FAMILY_BY_PATTERN: Final[dict[str, Family]] = {f.pattern: f for f in FAMILIES}


def find_family(name: str) -> tuple[Family, tuple[int, ...]] | None:
    """The family a ``name`` belongs to, plus the index digits it carries.

    The table is scanned in document order so the more specific pattern wins
    (``BM_DGain_1_status`` before ``BM_DGain_1``, ``Meter_1_0`` before ``Meter_In_1``).
    ``None`` means the name is not in the documented map at all.
    """
    for family in FAMILIES:
        matched = family.match(name)
        if matched is not None:
            return family, tuple(int(group) for group in matched.groups())
    return None


# =================================================================================
# the model
# =================================================================================


@dataclass(frozen=True, slots=True)
class Biquad:
    """One stored biquad section: ``b0, b1, b2, -a1, -a2`` with ``a0 = 1`` (doc §6.2).

    The denominator is stored **negated**, so the device runs
    ``y[n] = b0 x[n] + b1 x[n-1] + b2 x[n-2] + na1 y[n-1] + na2 y[n-2]``.
    :attr:`denominator` gives the ``scipy``-style ``a`` back by undoing that flip; code
    that reads the stored words straight gets poles outside the unit circle, which is how
    a codec with the sign backwards announces itself (doc §6.2 proof 2).
    """

    b0: float
    b1: float
    b2: float
    na1: float
    na2: float

    @classmethod
    def from_words(cls, words: Sequence[float], *, where: str = "") -> Biquad:
        if len(words) != 5:
            raise MalformedSettingsError(
                f"{where or 'biquad'}: a section is 5 words, got {len(words)}"
            )
        return cls(
            float(words[0]), float(words[1]), float(words[2]), float(words[3]), float(words[4])
        )

    @property
    def words(self) -> tuple[float, float, float, float, float]:
        return (self.b0, self.b1, self.b2, self.na1, self.na2)

    @property
    def numerator(self) -> tuple[float, float, float]:
        return (self.b0, self.b1, self.b2)

    @property
    def denominator(self) -> tuple[float, float, float]:
        """``a`` with ``a0 = 1``, the stored sign flip undone."""
        return (1.0, -self.na1, -self.na2)

    @property
    def is_identity(self) -> bool:
        """A pass-through section - with either signed zero, since floats are compared."""
        return (
            self.b0 == 1.0
            and self.b1 == 0.0
            and self.b2 == 0.0
            and self.na1 == 0.0
            and self.na2 == 0.0
        )


@dataclass(slots=True)
class FilterSlot:
    """One ``<filter>`` slot: metadata, the decoded sections and the ``bypass`` flag.

    ``applied`` is the contract's reading of ``bypass`` (doc §7): ``bypass == 0`` means
    the slot is in the signal path.  For ``type="adv"`` the coefficients came from
    somewhere else (here MSO) and the metadata is the leftover factory ladder, so
    :attr:`metadata_is_authoritative` is False and callers must publish the coefficients
    instead (doc §6.3).
    """

    name: str
    family: str
    addr: int
    output: int
    slot: int
    filter_type: str
    freq_hz: float
    q: float
    boost_db: float
    bypass: int
    sections: tuple[Biquad, ...]

    @property
    def applied(self) -> bool:
        """``<bypass>0</bypass>`` means *applied*; a missing ``bypass`` means not applied."""
        return self.bypass == 0

    @property
    def coefficients(self) -> tuple[float, ...]:
        return tuple(word for section in self.sections for word in section.words)

    @property
    def active_sections(self) -> tuple[Biquad, ...]:
        """The sections that are not the identity - a 4th-order slot carries two (doc §6.1)."""
        return tuple(section for section in self.sections if not section.is_identity)

    @property
    def is_pass_through(self) -> bool:
        return all(section.is_identity for section in self.sections)

    @property
    def metadata_is_authoritative(self) -> bool:
        """False for ``adv``: imported coefficients, decorative metadata (doc §6.3)."""
        return self.filter_type != "adv"

    @property
    def word_count(self) -> int:
        return 5 * len(self.sections)


@dataclass(slots=True)
class FilterPair:
    """The ``_1``/``_5`` slot pair of one family (a channel BPF pair, a BM crossover pair).

    Only slot indices 1 and 5 exist (doc §2.2), and in every reference preset ``_1`` is
    the low-pass and ``_5`` the high-pass of a Linkwitz-Riley pair - but doc §10 records
    that as inferred from the observed types rather than stated by the format, so the
    pair is keyed by slot index and :attr:`low`/:attr:`high` are labelled conveniences.
    """

    family: str
    output: int
    slots: dict[int, FilterSlot] = field(default_factory=dict)

    def slot(self, index: int) -> FilterSlot:
        try:
            return self.slots[index]
        except KeyError:
            raise SettingsXmlError(
                f"{self.family} pair for output {self.output} has no slot {index}"
            ) from None

    @property
    def ordered(self) -> tuple[FilterSlot, ...]:
        return tuple(self.slots[index] for index in sorted(self.slots))

    @property
    def low(self) -> FilterSlot:
        """Slot 1 - the low-pass in every reference preset."""
        return self.slot(CROSSOVER_SLOT_INDICES[0])

    @property
    def high(self) -> FilterSlot:
        """Slot 5 - the high-pass in every reference preset."""
        return self.slot(CROSSOVER_SLOT_INDICES[1])

    @property
    def applied(self) -> tuple[FilterSlot, ...]:
        return tuple(slot for slot in self.ordered if slot.applied)

    @property
    def is_untouched(self) -> bool:
        """True when both slots are pass-throughs.

        Not the same question as :attr:`applied`: the factory template pair holds real
        crossover filters that are switched off, so it is bypassed and not untouched.
        """
        return all(slot.is_pass_through for slot in self.ordered)


@dataclass(slots=True)
class CompressorParams:
    """The per-output compressor block: threshold, make-up, ratio, knee, times (doc §4).

    All three reference presets sit at the factory defaults with
    ``COMP_<n>_0_status`` 3, so the block is shaped but unexercised; the status word is
    kept as read because what its values mean is still open (doc §10).
    """

    status: int
    threshold_dbfs: float
    makeup_gain_db: float
    ratio: float
    knee_db: float
    attack_ms: float
    release_ms: float

    @property
    def at_factory_defaults(self) -> bool:
        return all(
            getattr(self, name) == value for name, value in COMPRESSOR_FACTORY_DEFAULTS.items()
        )


@dataclass(frozen=True, slots=True)
class MixerRow:
    """One row of a routing matrix: the flag words, the value cells and the polarity cells."""

    index: int
    statuses: tuple[int, ...]
    values: tuple[float, ...]
    polarities: tuple[float, ...]


@dataclass(slots=True)
class MixerMatrix:
    """`BM_Mixer` (nine rows, 1-based) or `Out_Mixer` (eight rows, 0-based).

    The two index conventions are the files' own (doc §2.1) and must not be "fixed".
    Nothing here is interpretable: every value and polarity cell is ``00000000`` in every
    reference preset while the status words are 1 or 2 for reasons no rule reproduces
    (doc §10), so the matrix is preserved, not synthesised.
    """

    pattern_group: str
    first_index: int
    rows: tuple[MixerRow, ...] = ()

    def row(self, index: int) -> MixerRow:
        try:
            return self.rows[index - self.first_index]
        except IndexError:
            raise SettingsXmlError(
                f"{self.pattern_group}: no row {index} (rows start at {self.first_index})"
            ) from None

    def cell(self, row: int, column: int) -> float:
        return self.row(row).values[column - self.first_index]

    @property
    def statuses(self) -> tuple[tuple[int, ...], ...]:
        return tuple(r.statuses for r in self.rows)

    @property
    def values(self) -> tuple[tuple[float, ...], ...]:
        return tuple(r.values for r in self.rows)

    @property
    def polarities(self) -> tuple[tuple[float, ...], ...]:
        return tuple(r.polarities for r in self.rows)

    @property
    def shape(self) -> tuple[int, int]:
        return (len(self.rows), len(self.rows[0].values) if self.rows else 0)

    @property
    def cells_are_quiet(self) -> bool:
        """True when every value and polarity cell is zero, i.e. as shipped upstream."""
        return all(v == 0.0 for r in self.rows for v in r.values) and all(
            p == 0.0 for r in self.rows for p in r.polarities
        )


@dataclass(slots=True)
class MeterBank:
    """The 40 global meter words (doc §4): live telemetry, and 0 in every saved file."""

    input_dbfs: tuple[float, ...] = ()
    d_input_dbfs: tuple[float, ...] = ()
    d_output_dbfs: tuple[float, ...] = ()
    compressor_db: tuple[float, ...] = ()
    output_dbfs: tuple[float, ...] = ()

    @property
    def all_zero(self) -> bool:
        groups = (
            self.input_dbfs,
            self.d_input_dbfs,
            self.d_output_dbfs,
            self.compressor_db,
            self.output_dbfs,
        )
        return all(value == 0.0 for group in groups for value in group)


@dataclass(slots=True)
class ChannelConfig:
    """One output block: gains, delay, compressor, meters, 10 PEQ slots, 2 BPF slots.

    ``gain_db`` is ``DGain_<n>_0`` (the output trim), ``bm_gain_db`` is ``BM_DGain_<n>``
    (the bass-management gain, -10 dB on every output that takes bass management);
    ``delay_samples`` is the ``Delay_<n>_0`` word and ``delay_ms`` is derived from it, per
    doc §3.  The status words are kept as read - what 1/2/3 mean is still open (doc §10).
    """

    number: int
    output_label: str
    gain_db: float
    gain_status: int
    delay_samples: int
    sample_rate_hz: int = DEFAULT_SAMPLE_RATE_HZ
    compressor: CompressorParams = field(
        default_factory=lambda: CompressorParams(0, 0, 0, 0, 0, 0, 0)
    )
    polarity: float = 0.0
    meters: tuple[float, ...] = ()
    peq: tuple[FilterSlot, ...] = ()
    crossovers: FilterPair = field(default_factory=lambda: FilterPair("BPF_N_N", 0))
    bm_gain_db: float = 0.0
    bm_gain_status: int = 0
    bm_crossovers: FilterPair = field(default_factory=lambda: FilterPair("BM_BPF_N_N", 0))

    @property
    def delay_ms(self) -> float:
        return samples_to_ms(self.delay_samples, self.sample_rate_hz)

    @property
    def active_peq(self) -> tuple[FilterSlot, ...]:
        """Applied PEQ slots that do something: an empty slot is applied and audible as
        nothing, which is why "applied" and "non-trivial" are asked for together (doc §7).
        """
        return tuple(slot for slot in self.peq if slot.applied and not slot.is_pass_through)

    @property
    def crossover(self) -> FilterPair:
        """The bass-management crossover pair actually in the path (alias of a longer name)."""
        return self.bm_crossovers


@dataclass(slots=True)
class BassManagement:
    """Bass management as the file states it: per-output gains, the 9x8 matrix, the template.

    ``template`` is the ``BM_BPF_ALL_1``/``BM_BPF_ALL_5`` factory pair the crossover
    editor copies from; it is ``bypass=1`` in every reference file and is preserved (doc §8).
    """

    mixer: MixerMatrix
    template: FilterPair


@dataclass(slots=True)
class RawEntry:
    """One ``<item>``/``<filter>`` element kept whole, so nothing unmodelled is lost.

    ``verbatim`` holds the exact source bytes; :meth:`set_value` replaces a value child
    and drops them, after which :meth:`render` re-emits the element in the canonical
    layout (two-space indent, four-space children).  That split is what makes the
    round trip byte-exact for the parts nobody touched and re-renderable for the parts a
    plan changed - and it is why ``dec``/``hex`` are carried as text: the hex text is the
    only lossless copy of a negative zero (doc §9 reader rule 2).
    """

    tag: str
    name: str
    addr: int
    line: int
    family: str
    indexes: tuple[int, ...]
    children: tuple[tuple[str, str], ...]
    lead: bytes = b""
    verbatim: bytes | None = None

    def child(self, tag: str) -> str:
        """The text of one value child (``dec``, ``hex``, ``freq``, ...)."""
        for child_tag, text in self.children:
            if child_tag == tag:
                return text
        raise MalformedSettingsError(f"{self.name}: no <{tag}> child")

    def child_or(self, tag: str, default: str) -> str:
        """Like :meth:`child` but with a fallback for an optional child."""
        for child_tag, text in self.children:
            if child_tag == tag:
                return text
        return default

    @property
    def dec_text(self) -> str:
        return self.child("dec")

    @property
    def hex_text(self) -> str:
        return self.child("hex")

    @property
    def hex_words(self) -> tuple[str, ...]:
        return _decode_hex_words(self.hex_text, where=self.name)

    @property
    def dec_words(self) -> tuple[str, ...]:
        return _decode_dec_values(self.dec_text, where=self.name)

    @property
    def float_values(self) -> tuple[float, ...]:
        """The ``hex`` words decoded as binary32 - the value the device loads (doc §3)."""
        return tuple(hexf32(word, where=self.name) for word in self.hex_words)

    @property
    def int_value(self) -> int:
        """The single ``hex`` word read as an unsigned int (status and delay words)."""
        words = self.hex_words
        if len(words) != 1:
            raise MalformedSettingsError(f"{self.name}: expected one word, got {len(words)}")
        return hexu32(words[0], where=self.name)

    @property
    def is_dirty(self) -> bool:
        return self.verbatim is None

    def set_value(self, *, dec_text: str | None = None, hex_text: str | None = None) -> None:
        """Replace one or both value children and mark the element re-renderable."""
        if dec_text is None and hex_text is None:
            raise MalformedSettingsError(f"{self.name}: nothing to set")
        if dec_text is not None:
            _decode_dec_values(dec_text, where=f"{self.name} <dec>")
        if hex_text is not None:
            _decode_hex_words(hex_text, where=f"{self.name} <hex>")
        replaced: list[tuple[str, str]] = []
        for child_tag, text in self.children:
            if child_tag == "dec" and dec_text is not None:
                replaced.append(("dec", dec_text))
            elif child_tag == "hex" and hex_text is not None:
                replaced.append(("hex", hex_text))
            else:
                replaced.append((child_tag, text))
        self.children = tuple(replaced)
        self.verbatim = None

    def set_child(self, tag: str, text: str) -> None:
        """Replace one non-value child's text and mark the element re-renderable.

        The child is one of a ``<filter>``'s ``freq``, ``q``, ``boost``, ``type`` or
        ``bypass``; ``dec``/``hex`` go through :meth:`set_value`, which validates them.  A
        child the element does not carry yet is inserted at its documented position, so a
        rewritten filter keeps the ``freq,q,boost,type,bypass,dec,hex`` order the files use
        (doc §1) instead of growing children at the end.
        """
        if tag in ITEM_CHILDREN:
            raise MalformedSettingsError(f"{self.name}: <{tag}> goes through set_value")
        order = FILTER_CHILDREN if self.tag == "filter" else ITEM_CHILDREN
        if tag not in order:
            article = "an" if self.tag[0] in "aeiou" else "a"
            raise MalformedSettingsError(
                f"{self.name}: {article} {self.tag} has no <{tag}> child (its children are"
                f" {', '.join(order)})"
            )
        present = [child_tag for child_tag, _ in self.children]
        if tag in present:
            self.children = tuple(
                (child_tag, text if child_tag == tag else value)
                for child_tag, value in self.children
            )
        else:
            position = next(
                (
                    index
                    for index, child_tag in enumerate(present)
                    if order.index(child_tag) > order.index(tag)
                ),
                len(present),
            )
            self.children = (
                *self.children[:position],
                (tag, text),
                *self.children[position:],
            )
        self.verbatim = None

    def render(self) -> bytes:
        """The element's source text: verbatim when untouched, canonical once modified."""
        if self.verbatim is not None:
            return self.verbatim
        # No leading indent: the whitespace before an element lives in the document's
        # ``lead``, which is also true of the verbatim bytes this stands in for.
        lines = [f'<{self.tag} name="{escape(self.name)}" addr="{self.addr}">']
        for child_tag, text in self.children:
            lines.append(f"    <{child_tag}>{escape(text)}</{child_tag}>")
        lines.append("  </" + self.tag + ">")
        return "\n".join(lines).encode("utf-8")


@dataclass(slots=True)
class _OtherElement:
    """A direct child of ``<setting>`` that is not an item or a filter (label, link, scalar).

    Two things rewrite one: :meth:`DeviceConfig.refresh_lastsaved` (a prologue scalar) and
    :meth:`DeviceConfig.set_label` (a ``<label>``'s ``text`` attribute).  Both drop the
    verbatim bytes and let :meth:`render` re-emit the element in the canonical layout -
    attributes in their original order for a label, element text for a scalar.
    """

    tag: str
    line: int
    lead: bytes
    verbatim: bytes | None = None
    text: str = ""
    attrs: tuple[tuple[str, str], ...] = ()

    def attribute(self, name: str, default: str = "") -> str:
        """One attribute's value (``""`` when the element does not carry it)."""
        for key, value in self.attrs:
            if key == name:
                return value
        return default

    def set_attribute(self, name: str, value: str) -> None:
        """Replace one attribute and mark the element re-renderable.

        The element's own attribute order is kept (a preset writes
        ``name,text,immutable`` and a rewritten label should not look different from one
        the desktop app saved); an attribute the element does not carry yet is appended.
        """
        names = [key for key, _ in self.attrs]
        if name in names:
            self.attrs = tuple((key, value if key == name else held) for key, held in self.attrs)
        else:
            self.attrs = (*self.attrs, (name, value))
        self.verbatim = None

    def render(self) -> bytes:
        if self.verbatim is not None:
            return self.verbatim
        if self.attrs:
            # A label (or any other attribute-only element): self-closing, same order.
            pairs = " ".join(f'{key}="{escape_attribute(value)}"' for key, value in self.attrs)
            return f"<{self.tag} {pairs}/>".encode()
        if not self.text and self.tag not in PROLOGUE_SCALARS:
            return f"<{self.tag}/>".encode()  # a rewritten <link>, and nothing else
        return f"<{self.tag}>{escape(self.text)}</{self.tag}>".encode()


Part = RawEntry | _OtherElement


@dataclass(slots=True)
class SettingsDocument:
    """The byte layout of the file that was read: prologue, parts in order, epilogue.

    Keeping the whitespace between elements (``lead``) and the file's own prologue and
    epilogue is what lets :meth:`serialize` return the input unchanged to the byte,
    including a missing trailing newline (doc §1).
    """

    source: str
    header: bytes
    tail: bytes
    parts: list[Part] = field(default_factory=list)
    root_tag: str = ""
    root_attrs: tuple[tuple[str, str], ...] = ()

    def serialize(self) -> bytes:
        out = [self.header]
        for part in self.parts:
            out.append(part.lead)
            out.append(part.render())
        out.append(self.tail)
        return b"".join(out)

    def replace(self, entry: RawEntry) -> None:
        """Put a modified :class:`RawEntry` back where it came from."""
        for position, part in enumerate(self.parts):
            if isinstance(part, RawEntry) and part.name == entry.name:
                self.parts[position] = entry
                return
        raise SettingsXmlError(f"{self.source}: no element named {entry.name!r} to replace")


@dataclass(slots=True)
class _ChannelAcc:
    """Scratch space while the 104 words of one output block are being collected."""

    number: int
    gain_db: float | None = None
    gain_status: int | None = None
    delay_samples: int | None = None
    compressor_status: int | None = None
    compressor: dict[str, float] = field(default_factory=dict)
    meters: dict[int, float] = field(default_factory=dict)
    polarity: float | None = None
    peq: dict[int, FilterSlot] = field(default_factory=dict)
    bpf: dict[int, FilterSlot] = field(default_factory=dict)
    bm_bpf: dict[int, FilterSlot] = field(default_factory=dict)
    bm_gain_db: float | None = None
    bm_gain_status: int | None = None


@dataclass(slots=True)
class _MixerAcc:
    """Scratch space for one routing matrix, keyed by (row, column)."""

    pattern_group: str
    first_index: int
    row_count: int
    column_count: int
    cells: dict[tuple[int, int], dict[str, float | int]] = field(default_factory=dict)

    def put(self, row: int, column: int, key: str, value: float | int) -> None:
        self.cells.setdefault((row, column), {})[key] = value

    def build(self) -> MixerMatrix:
        missing = [
            (row, column)
            for row in range(self.row_count)
            for column in range(self.column_count)
            for key in ("status", "value", "pol")
            if key not in self.cells.get((row + self.first_index, column + self.first_index), {})
        ]
        if missing:  # pragma: no cover - an absent cell word is also a hole in the map
            row, column = missing[0]
            raise MalformedSettingsError(
                f"{self.pattern_group}: row {row + self.first_index}, column "
                f"{column + self.first_index} is missing one of its status/value/pol"
                f" words ({len(missing)} cells incomplete)"
            )
        rows = tuple(
            MixerRow(
                index=row + self.first_index,
                statuses=tuple(
                    int(self.cells[(row + self.first_index, column + self.first_index)]["status"])
                    for column in range(self.column_count)
                ),
                values=tuple(
                    float(self.cells[(row + self.first_index, column + self.first_index)]["value"])
                    for column in range(self.column_count)
                ),
                polarities=tuple(
                    float(self.cells[(row + self.first_index, column + self.first_index)]["pol"])
                    for column in range(self.column_count)
                ),
            )
            for row in range(self.row_count)
        )
        return MixerMatrix(
            pattern_group=self.pattern_group, first_index=self.first_index, rows=rows
        )


# =================================================================================
# DeviceConfig
# =================================================================================


@dataclass
class DeviceConfig:
    """A whole Flex HT settings file, decoded - plus everything needed to write it back.

    The typed half (``channels``, ``bm_mixer``, ``output_mixer``, ``meters``,
    ``bass_management``) is what an optimiser or an inspector reads; the raw half
    (``raw``, ``document``) is what makes the file survive a round trip untouched
    (ADR decision 8).  The model is mutable, and the ``set_*`` helpers below keep the raw
    text and the typed fields in step so a writer cannot leave the two disagreeing.
    """

    settings_version: str
    settings_defn: str
    dspversion: str
    timestamp: int
    lastsaved_ms: int
    sample_rate_hz: int
    input_labels: tuple[str, ...]
    output_labels: tuple[str, ...]
    channels: tuple[ChannelConfig, ...]
    bass_management: BassManagement
    output_mixer: MixerMatrix
    meters: MeterBank
    raw: dict[str, RawEntry]
    document: SettingsDocument

    # ---------------------------------------------------------------- access
    def channel(self, number: int) -> ChannelConfig:
        """Output *number* (1-based), the block the desktop app calls output *number*."""
        return self._label(self.channels, "output", number)

    def input_label(self, number: int) -> str:
        """Input *number* (1-based): ``Input1`` is the first input."""
        return self._label(self.input_labels, "input", number)

    def output_label(self, number: int) -> str:
        """Output *number* (1-based): ``Output1`` is the first output."""
        return self._label(self.output_labels, "output", number)

    @staticmethod
    def _label(items: tuple[Any, ...], kind: str, number: int) -> Any:
        """One-based lookup that refuses 0 and out-of-range instead of wrapping."""
        if not 1 <= number <= len(items):
            raise SettingsXmlError(f"no {kind} {number}: a Flex HT has {kind}s 1..{len(items)}")
        return items[number - 1]

    def entry(self, name: str) -> RawEntry:
        """The raw element a name names - status word, meter, whatever is in the file."""
        try:
            return self.raw[name]
        except KeyError:
            raise SettingsXmlError(f"no element named {name!r} in this preset") from None

    def filter_slots(self) -> tuple[FilterSlot, ...]:
        """Every ``<filter>`` slot of the file, in address order."""
        slots: list[FilterSlot] = []
        for channel in self.channels:
            slots.extend(channel.peq)
            slots.extend(channel.crossovers.slots.values())
            slots.extend(channel.bm_crossovers.slots.values())
        slots.extend(self.bass_management.template.slots.values())
        return tuple(sorted(slots, key=lambda slot: slot.addr))

    def slot(self, name: str) -> FilterSlot:
        """The filter slot a name names, e.g. ``PEQ_7_1`` or ``BM_BPF_1_1``."""
        for candidate in self.filter_slots():
            if candidate.name == name:
                return candidate
        raise SettingsXmlError(f"no filter slot named {name!r} in this preset")

    @property
    def element_count(self) -> int:
        return len(self.raw)

    @property
    def word_count(self) -> int:
        return sum(
            1 if entry.tag == "item" else len(entry.hex_words) for entry in self.raw.values()
        )

    @property
    def lastsaved_utc(self) -> datetime:
        """``<lastsaved>`` is Unix epoch milliseconds, UTC (doc §1)."""
        return datetime.fromtimestamp(self.lastsaved_ms / 1000.0, UTC)

    @property
    def dirty_elements(self) -> tuple[str, ...]:
        """Names of the elements a writer has changed (so no longer byte-verbatim)."""
        return tuple(name for name, entry in self.raw.items() if entry.is_dirty)

    # ---------------------------------------------------------------- write-back
    def set_element_value(
        self, name: str, *, dec_text: str | None = None, hex_text: str | None = None
    ) -> RawEntry:
        """Replace an element's ``dec``/``hex`` text and re-render just that element."""
        entry = self.entry(name)
        entry.set_value(dec_text=dec_text, hex_text=hex_text)
        self.document.replace(entry)
        return entry

    def set_gain_db(self, output: int, gain_db: float) -> None:
        """Write ``DGain_<n>_0``: ``hex`` the float32, ``dec`` the operator's 0.1 dB step."""
        channel = self.channel(output)
        hex_text = f32hex(gain_db)
        self.set_element_value(
            f"DGain_{output}_0",
            dec_text=format(float(gain_db), f".{GAIN_DECIMALS}f"),
            hex_text=hex_text,
        )
        channel.gain_db = hexf32(hex_text)

    def set_delay_ms(self, output: int, delay_ms: float) -> None:
        """Write ``Delay_<n>_0``: ``hex`` the whole-sample count, ``dec`` the ms to 2 dp."""
        channel = self.channel(output)
        samples = ms_to_samples(delay_ms, self.sample_rate_hz)
        self.set_element_value(
            f"Delay_{output}_0",
            dec_text=format(float(delay_ms), f".{DELAY_DECIMALS}f"),
            hex_text=u32hex(samples),
        )
        channel.delay_samples = samples

    # ---------------------------------------------------------------- labels
    def set_label(self, kind: str, number: int, text: str) -> tuple[str, str]:
        """Rename one ``<label>`` (the desktop app's input/output name) and return old/new.

        The sixteen labels are the only human-readable text a preset holds, and they are
        pure metadata: they are ``<label name="Output1" text="..."/>`` children of
        ``<setting>``, not words in the address space, so renaming one changes no signal
        path and no ``hex`` word (ADR 0004: the daemon's config body has no label field -
        a label reaches the box when the *file* is loaded, not when a word is written).

        The element keeps its own attribute order, and the file stays byte-identical
        everywhere else - the same ``verbatim``-or-rerender split every other writer here
        uses.
        """
        kind = _label_kind(kind)
        name = f"{kind.title()}{int(number)}"
        wanted = clean_label_text(text, where=name)
        part = self._label_element(name)
        old = part.attribute("text")
        if old != wanted:
            part.set_attribute("text", wanted)
        if kind == "input":
            self.input_labels = _replace_at(self.input_labels, int(number) - 1, wanted)
        else:
            self.output_labels = _replace_at(self.output_labels, int(number) - 1, wanted)
        return (old, wanted)

    def set_labels(
        self,
        *,
        inputs: Mapping[int, str] | None = None,
        outputs: Mapping[int, str] | None = None,
    ) -> tuple[tuple[str, str, str], ...]:
        """Rename several labels in one pass; returns ``(name, old, new)`` for what changed.

        Everything is validated before anything is written, so a bad name in the third row
        does not leave the first two renamed - a label edit is a version of the preset, and
        half a version is worse than none.
        """
        wanted: list[tuple[str, int, str]] = [
            (_label_kind(kind), number, text)
            for kind, group in (("input", inputs), ("output", outputs))
            for number, text in (group or {}).items()
        ]
        for kind, number, text in wanted:
            self._label_element(f"{kind.title()}{int(number)}")
            clean_label_text(text, where=f"{kind} {number}")
        changes: list[tuple[str, str, str]] = []
        for kind, number, text in wanted:
            name = f"{kind.title()}{int(number)}"
            old, new = self.set_label(kind, number, text)
            if old != new:
                changes.append((name, old, new))
        return tuple(changes)

    def _label_element(self, name: str) -> _OtherElement:
        """The ``<label name="...">`` element itself (not its text)."""
        for part in self.document.parts:
            if (
                isinstance(part, _OtherElement)
                and part.tag == "label"
                and part.attribute("name") == name
            ):
                return part
        raise MalformedSettingsError(
            f"{self.document.source}: no <label name={name!r}> element to rename"
        )

    def refresh_timestamp(self, step: int = 1) -> None:
        """Bump ``<timestamp>``, the device's own counter, keeping "newer is bigger" mod 2³².

        Doc §1 says no epoch fits the counter and §9 rule 6 says a writer should leave it
        alone, so :meth:`refresh_lastsaved` is the one a writer calls by default.  This
        exists for the case ``mini-yyl.4`` runs into: a plan that deliberately restamps
        the file, where leaving a *stale* timestamp would read as "nothing changed".
        """
        self.timestamp = (int(self.timestamp) + int(step)) & 0xFFFFFFFF
        text = str(self.timestamp)
        for part in self.document.parts:
            if isinstance(part, _OtherElement) and part.tag == "timestamp":
                part.text = text
                part.verbatim = None
                return
        raise MalformedSettingsError(  # pragma: no cover - the prologue is checked first
            f"{self.document.source}: no <timestamp> element to restamp"
        )

    def refresh_lastsaved(self, when: datetime | None = None) -> None:
        """Stamp ``<lastsaved>`` (epoch ms, UTC); ``timestamp`` stays the device's (doc §9)."""
        moment = when or utc_now()
        self.lastsaved_ms = int(moment.timestamp() * 1000)
        text = str(self.lastsaved_ms)
        for part in self.document.parts:
            if isinstance(part, _OtherElement) and part.tag == "lastsaved":
                part.text = text
                part.verbatim = None
                return
        raise MalformedSettingsError(  # pragma: no cover - the prologue is checked first
            f"{self.document.source}: no <lastsaved> element to stamp"
        )

    # ---------------------------------------------------------------- serialise
    def serialize(self) -> bytes:
        """The file again: byte-for-byte the input when nothing was modified."""
        return self.document.serialize()

    def write_to(self, path: str | Path) -> Path:
        """Write :meth:`serialize` to *path* and return it."""
        target = Path(path)
        target.write_bytes(self.serialize())
        return target

    # ---------------------------------------------------------------- reporting
    def summary(self) -> str:
        """A compact digest of the config - the body ``minirew xml inspect`` will print."""

        def crossover_text(pair: FilterPair) -> str:
            applied = pair.applied
            if not applied:
                return "bypassed"
            return ", ".join(f"{slot.filter_type}@{slot.freq_hz:g}" for slot in applied)

        lines = [
            f"miniDSP Flex HT settings {self.settings_version} defn {self.settings_defn}"
            f" dspversion {self.dspversion}",
            f"lastsaved {self.lastsaved_utc.isoformat()} (ms {self.lastsaved_ms}),"
            f" device timestamp {self.timestamp}",
            f"{self.element_count} elements tiling {self.word_count} words,"
            f" {self.sample_rate_hz} Hz implied by Delay_*",
            "",
            "out label        gain/dB delay/ms  BM/dB PEQ-live crossover",
        ]
        for channel in self.channels:
            lines.append(
                f"{channel.number:>3} {channel.output_label:<12}"
                f"{channel.gain_db:>8.1f}{channel.delay_ms:>9.2f}"
                f"{channel.bm_gain_db:>7.1f}{len(channel.active_peq):>9}"
                f"  {crossover_text(channel.bm_crossovers)}"
            )
        return "\n".join(lines)


# =================================================================================
# reading the bytes
# =================================================================================


@dataclass(slots=True)
class _Frame:
    tag: str
    start: int
    lead: bytes
    line: int
    attrs: tuple[tuple[str, str], ...] = ()
    children: dict[str, str] = field(default_factory=dict)
    text: list[str] = field(default_factory=list)


class _Collector:
    """``expat`` events turned into a :class:`SettingsDocument` with byte offsets.

    Positions come from expat's own byte index, so every direct child of ``<setting>`` is
    captured with the exact bytes it occupies - the property the round trip depends on.
    Entities, notations and external references are refused: the vendor format is plain
    ASCII with none of them, and an expanded entity would be a silent rewrite on the way
    back out.
    """

    def __init__(self, data: bytes, source: str) -> None:
        self.data = data
        self.source = source
        self.parser = expat.ParserCreate()
        self.parser.ordered_attributes = True
        self.parser.buffer_text = True
        self.parser.StartElementHandler = self._start
        self.parser.EndElementHandler = self._end
        self.parser.CharacterDataHandler = self._data
        self.parser.EntityDeclHandler = self._entity_decl
        self.parser.ExternalEntityRefHandler = _refuse_external_entity
        self.document = SettingsDocument(source=source, header=b"", tail=b"")
        self.stack: list[_Frame] = []
        self.cursor = 0
        self.root_closed = False

    def run(self) -> SettingsDocument:
        try:
            self.parser.Parse(self.data, True)
        except expat.ExpatError as exc:
            raise MalformedSettingsError(
                f"{self.source}: not well-formed XML: {expat.ErrorString(exc.code)}"
                f" (line {exc.lineno}, column {exc.offset})"
            ) from exc
        if not self.root_closed:  # pragma: no cover - expat refuses an unclosed root
            raise MalformedSettingsError(f"{self.source}: the root element is never closed")
        self.document.tail = self.data[self.cursor :]
        return self.document

    # ---------------------------------------------------------------- handlers
    def _start(self, tag: str, attrs: list[str]) -> None:
        index = self.parser.CurrentByteIndex
        line = self.parser.CurrentLineNumber
        pairs = tuple((attrs[i], attrs[i + 1]) for i in range(0, len(attrs) - 1, 2))
        depth = len(self.stack)
        if depth == 0:
            if self.document.root_tag:  # pragma: no cover - expat rejects a second root
                raise MalformedSettingsError(f"{self.source}: more than one root element")
            close = self.data.find(b">", index)
            if close < 0:  # pragma: no cover - expat has already seen the end of the tag
                raise MalformedSettingsError(f"{self.source}: the root element is never closed")
            self.document.root_tag = tag
            self.document.root_attrs = pairs
            self.document.header = self.data[: close + 1]
            self.cursor = close + 1
        elif depth > 2:
            raise MalformedSettingsError(
                f"{self.source}: <{tag}> at line {line} is nested too deep; value elements"
                " sit directly inside <item>/<filter> and nothing else"
            )
        self.stack.append(
            _Frame(
                tag=tag,
                start=index,
                lead=self.data[self.cursor : index] if depth == 1 else b"",
                line=line,
                attrs=pairs,
            )
        )

    def _end(self, tag: str) -> None:
        if not self.stack:  # pragma: no cover - expat refuses a stray end tag
            raise MalformedSettingsError(f"{self.source}: stray </{tag}>")
        frame = self.stack.pop()
        depth = len(self.stack)
        if frame.tag != tag:  # pragma: no cover - expat checks the nesting itself
            raise MalformedSettingsError(
                f"{self.source}: </{tag}> at line {self.parser.CurrentLineNumber} closes"
                f" <{frame.tag}> opened at line {frame.line}"
            )
        if depth == 0:
            self.root_closed = True
            return
        if depth > 1:
            parent = self.stack[-1]
            text = "".join(frame.text).strip()
            if frame.tag in parent.children:
                raise MalformedSettingsError(
                    f"{self.source}: <{frame.tag}> appears twice inside {parent.tag}"
                    f" {dict(parent.attrs)!r}"
                )
            parent.children[frame.tag] = text
            return
        index = self.parser.CurrentByteIndex
        rest = self.data[index:]
        closing = ("</" + tag).encode("ascii")
        # For the empty-element syntax expat's byte index is already past "/>"; for the
        # paired syntax it points at the "<" of the end tag.
        if rest.startswith(closing):
            close = rest.find(b">")
            if close < 0:  # pragma: no cover - an end tag without a ">" is not well-formed
                raise MalformedSettingsError(
                    f"{self.source}: </{tag}> at line {frame.line} is never closed"
                )
            end = index + close + 1
        else:
            end = index
        self.document.parts.append(self._part(frame, self.data[frame.start : end]))
        self.cursor = end

    def _data(self, text: str) -> None:
        if self.stack:  # pragma: no cover - character data always sits inside the root
            self.stack[-1].text.append(text)

    def _entity_decl(self, *args: object) -> None:
        raise MalformedSettingsError(
            f"{self.source}: entity declarations are not part of the Flex HT format"
        )

    # ---------------------------------------------------------------- parts
    def _part(self, frame: _Frame, verbatim: bytes) -> Part:
        text = "".join(frame.text).strip()
        if frame.tag not in ("item", "filter"):
            return _OtherElement(
                tag=frame.tag,
                line=frame.line,
                lead=frame.lead,
                verbatim=verbatim,
                text=text,
                attrs=frame.attrs,
            )
        attrs = dict(frame.attrs)
        name = attrs.get("name")
        addr = attrs.get("addr")
        if not name or addr is None:
            raise MalformedSettingsError(
                f"{self.source}: line {frame.line}: <{frame.tag}> needs name and addr attributes"
            )
        if not _RE_DIGITS.match(addr):
            raise MalformedSettingsError(
                f"{self.source}: {name}: addr={addr!r} is not a word address"
            )
        family = find_family(name)
        if family is None:
            raise AddressMapError(
                f"{self.source}: {name} (line {frame.line}) is not a name in the Flex HT"
                " address map - this is a different device or a newer format"
            )
        resolved, indexes = family
        if resolved.element != frame.tag:
            raise AddressMapError(
                f"{self.source}: {name} (line {frame.line}) must be a <{resolved.element}>"
                f", found <{frame.tag}>"
            )
        if not resolved.allows(indexes):
            raise AddressMapError(
                f"{self.source}: {name} (line {frame.line}) uses index values outside"
                f" {resolved.pattern}: {indexes}"
            )
        derived = resolved.address(indexes)
        if derived != int(addr):
            raise AddressMapError(
                f"{self.source}: {name} claims addr={addr} but its name puts it at {derived}"
                f" (family {resolved.pattern}); the preset is not for a Flex HT as documented"
            )
        required = ITEM_CHILDREN if frame.tag == "item" else FILTER_CHILDREN
        extra = [tag for tag in frame.children if tag not in required]
        missing = [tag for tag in required if tag not in frame.children]
        # `<bypass>` is optional and, when absent, means *not applied* (ADR decision 5).
        if frame.tag == "filter" and missing == ["bypass"]:
            missing = []
        if extra or missing:
            raise MalformedSettingsError(
                f"{self.source}: {name} (line {frame.line}) has the wrong value children:"
                f" missing {missing}, unexpected {extra}"
            )
        return RawEntry(
            tag=frame.tag,
            name=name,
            addr=int(addr),
            line=frame.line,
            family=resolved.pattern,
            indexes=indexes,
            children=tuple(frame.children.items()),
            lead=frame.lead,
            verbatim=verbatim,
        )


def _refuse_external_entity(*args: object) -> bool:
    """Refuse to fetch anything: a settings file is plain ASCII with no external entities."""
    return False  # pragma: no cover - only reached if a file references an external entity


# =================================================================================
# turning the parts into a model
# =================================================================================


def _need(value: object | None, what: str) -> Any:
    """Unwrap an accumulator the word-space check has already promised is complete."""
    if value is None:  # pragma: no cover - _check_word_space is the one that catches it
        raise MalformedSettingsError(f"{what} is missing from the preset")
    return value


class _Builder:
    """Validate one parsed document and fold it into a :class:`DeviceConfig`."""

    def __init__(
        self,
        document: SettingsDocument,
        *,
        sample_rate_hz: int = DEFAULT_SAMPLE_RATE_HZ,
        known_filter_types: Iterable[str] = KNOWN_FILTER_TYPES,
    ) -> None:
        self.document = document
        self.sample_rate_hz = int(sample_rate_hz)
        self.known_filter_types = frozenset(known_filter_types)
        self.raw: dict[str, RawEntry] = {}
        self.scalars: dict[str, str] = {}
        self.labels: dict[str, str] = {}
        self.channels: dict[int, _ChannelAcc] = {
            number: _ChannelAcc(number) for number in range(1, PORT_COUNT + 1)
        }
        self.bm_mixer = _MixerAcc("BM_Mixer", 1, 9, 8)
        self.out_mixer = _MixerAcc("Out_Mixer", 0, 8, 8)
        self.bm_template: dict[int, FilterSlot] = {}
        self.meters: dict[str, dict[int, float]] = {
            "input": {},
            "d_input": {},
            "d_output": {},
            "compressor": {},
            "output": {},
        }
        self.link_lines: list[int] = []

    # ---------------------------------------------------------------- prologue
    def build(self) -> DeviceConfig:
        if self.document.root_tag != "setting":
            raise MalformedSettingsError(
                f"{self.document.source}: expected a <setting> root element, found"
                f" <{self.document.root_tag or 'nothing'}>"
            )
        for part in self.document.parts:
            self._consume(part)
        self._check_word_space()
        return self._assemble()

    def _consume(self, part: Part) -> None:
        if isinstance(part, RawEntry):
            self._consume_entry(part)
            return
        tag = part.tag
        if tag in PROLOGUE_SCALARS:
            if tag in self.scalars:
                raise MalformedSettingsError(f"{self.document.source}: <{tag}> appears twice")
            if not _RE_DIGITS.match(part.text):
                raise MalformedSettingsError(
                    f"{self.document.source}: <{tag}> holds {part.text!r}, expected digits"
                )
            self.scalars[tag] = part.text
        elif tag == "label":
            attrs = dict(part.attrs) if part.attrs else {}
            name = attrs.get("name", "")
            if name in self.labels:
                raise MalformedSettingsError(f"{self.document.source}: label {name!r} twice")
            if "text" not in attrs:
                raise MalformedSettingsError(
                    f"{self.document.source}: label {name!r} has no text attribute"
                )
            self.labels[name] = attrs["text"]
        elif tag == "link":
            self.link_lines.append(part.line)
            if part.text:
                raise MalformedSettingsError(
                    f"{self.document.source}: <link> is empty in every reference preset;"
                    f" line {part.line} is not"
                )
        else:
            raise MalformedSettingsError(
                f"{self.document.source}: unexpected <{tag}> at line {part.line}"
            )

    # ---------------------------------------------------------------- entries
    def _consume_entry(self, entry: RawEntry) -> None:
        if entry.name in self.raw:
            raise AddressMapError(f"{self.document.source}: {entry.name} appears twice")
        self.raw[entry.name] = entry
        family = FAMILY_BY_PATTERN[entry.family]
        if entry.tag == "filter":
            self._consume_filter(entry, family)
        else:
            self._consume_item(entry, family)

    def _consume_item(self, entry: RawEntry, family: Family) -> None:
        words = entry.hex_words
        if len(words) != 1:
            raise MalformedSettingsError(f"{entry.name}: expected one word, found {len(words)}")
        if len(entry.dec_words) != 1:
            raise MalformedSettingsError(f"{entry.name}: <dec> must hold exactly one value")
        value: float | int = (
            hexf32(words[0], where=entry.name)
            if family.is_float
            else hexu32(words[0], where=entry.name)
        )
        channel = entry.indexes[0]
        target = family.field
        if target.startswith("channel."):
            self._put_channel_item(entry, target, value)
        elif target.startswith("bass_management."):
            self._put_bass_management_item(entry, target, value)
        elif target.startswith("output_mixer."):
            if target.endswith(".cell"):
                self.out_mixer.put(channel, entry.indexes[1], "value", float(value))
            elif target.endswith(".status"):
                self.out_mixer.put(channel, entry.indexes[1], "status", int(value))
            else:
                self.out_mixer.put(channel, entry.indexes[1], "pol", float(value))
        elif target.startswith("meter."):
            self.meters[target.split(".", 1)[1]][channel] = float(value)
        else:  # pragma: no cover - a new family without a home in the model
            raise AddressMapError(f"{entry.name}: no model target for {target!r}")

    def _channel_acc(self, entry: RawEntry) -> _ChannelAcc:
        output = entry.indexes[0]
        if output not in self.channels:  # pragma: no cover - the index ranges forbid it
            raise AddressMapError(f"{entry.name}: output {output} is not a Flex HT output")
        return self.channels[output]

    def _put_channel_item(self, entry: RawEntry, target: str, value: float | int) -> None:
        acc = self._channel_acc(entry)
        if target == "channel.gain":
            acc.gain_db = float(value)
        elif target == "channel.gain_status":
            acc.gain_status = int(value)
        elif target == "channel.delay":
            acc.delay_samples = int(value)
        elif target == "channel.compressor_status":
            acc.compressor_status = int(value)
        elif target.startswith("channel.compressor_"):
            acc.compressor[target.removeprefix("channel.compressor_")] = float(value)
        elif target == "channel.meter":
            acc.meters[entry.indexes[1]] = float(value)
        elif target == "channel.polarity":
            acc.polarity = float(value)
        else:  # pragma: no cover - a new channel family without a home
            raise AddressMapError(f"{entry.name}: no model target for {target!r}")

    def _put_bass_management_item(self, entry: RawEntry, target: str, value: float | int) -> None:
        output = entry.indexes[0]
        if target == "bass_management.gain":
            self._channel_acc(entry).bm_gain_db = float(value)
        elif target == "bass_management.gain_status":
            self._channel_acc(entry).bm_gain_status = int(value)
        elif target == "bass_management.mixer_cell":
            self.bm_mixer.put(output, entry.indexes[1], "value", float(value))
        elif target == "bass_management.mixer_status":
            self.bm_mixer.put(output, entry.indexes[1], "status", int(value))
        else:
            self.bm_mixer.put(output, entry.indexes[1], "pol", float(value))

    def _consume_filter(self, entry: RawEntry, family: Family) -> None:
        words = entry.hex_words
        if len(words) != family.words:
            raise MalformedSettingsError(
                f"{entry.name}: {family.pattern} slots are {family.words} words,"
                f" <hex> holds {len(words)}"
            )
        if len(entry.dec_words) != len(words):
            raise MalformedSettingsError(
                f"{entry.name}: <dec> holds {len(entry.dec_words)} values but <hex> holds"
                f" {len(words)} words"
            )
        filter_type = entry.child("type")
        if filter_type not in self.known_filter_types:
            raise UnknownFilterTypeError(
                f"{entry.name}: filter type {filter_type!r} is not one of"
                f" {sorted(self.known_filter_types)}",
                filter_type=filter_type,
                slot=entry.name,
            )
        # A missing <bypass> means *not applied* (ADR decision 5).
        bypass_text = entry.child_or("bypass", "1")
        if bypass_text not in ("0", "1"):
            raise MalformedSettingsError(f"{entry.name}: <bypass> is {bypass_text!r}, not 0 or 1")
        values = tuple(hexf32(word, where=entry.name) for word in words)
        sections = tuple(
            Biquad.from_words(values[offset : offset + 5], where=entry.name)
            for offset in range(0, len(values), 5)
        )
        slot = FilterSlot(
            name=entry.name,
            family=family.pattern,
            addr=entry.addr,
            output=entry.indexes[0],
            slot=entry.indexes[-1],
            filter_type=filter_type,
            freq_hz=_number(entry, "freq"),
            q=_number(entry, "q"),
            boost_db=_number(entry, "boost"),
            bypass=int(bypass_text),
            sections=sections,
        )
        output = entry.indexes[0]
        # the index ranges in FAMILIES already forbid an unknown output
        if family.field.startswith("channel.") and output not in self.channels:  # pragma: no cover
            raise AddressMapError(f"{entry.name}: output {output} is not a Flex HT output")
        if family.field == "channel.peq_slot":
            self.channels[output].peq[slot.slot] = slot
        elif family.field == "channel.crossover_slot":
            self.channels[output].bpf[slot.slot] = slot
        elif family.field == "bass_management.crossover_slot":
            self.channels[output].bm_bpf[slot.slot] = slot
        elif family.field == "bass_management.template_slot":
            self.bm_template[slot.slot] = slot
        else:  # pragma: no cover - a new filter family without a home
            raise AddressMapError(f"{entry.name}: no model target for {family.field!r}")

    # ---------------------------------------------------------------- checks
    def _check_word_space(self) -> None:
        """Rebuild the word space and refuse a file that does not tile it (doc §2, §9.6)."""
        claimed: dict[int, str] = {}
        for entry in self.raw.values():
            words = 1 if entry.tag == "item" else len(entry.hex_words)
            for offset in range(words):
                address = entry.addr + offset
                if address in claimed:  # pragma: no cover - names, not addresses, are free
                    raise AddressMapError(
                        f"{self.document.source}: word {address} is claimed by both"
                        f" {claimed[address]} and {entry.name}"
                    )
                claimed[address] = entry.name
        if len(self.raw) != ELEMENT_COUNT or set(claimed) != set(range(WORD_COUNT)):
            holes = sorted(set(range(WORD_COUNT)) - set(claimed))
            extra = sorted(set(claimed) - set(range(WORD_COUNT)))
            detail = f", first missing word {holes[0]}" if holes else ""
            detail += f", first word past the map {extra[0]}" if extra else ""
            raise AddressMapError(
                f"{self.document.source}: {len(self.raw)} elements covering"
                f" {len(claimed)} words; a Flex HT preset is {ELEMENT_COUNT} elements"
                f" tiling {WORD_COUNT} words ({len(holes)} words missing{detail})"
            )
        if len(self.link_lines) != 1:
            raise MalformedSettingsError(
                f"{self.document.source}: expected exactly one <link/>, found"
                f" {len(self.link_lines)}"
            )
        for tag in PROLOGUE_SCALARS:
            if tag not in self.scalars:
                raise MalformedSettingsError(
                    f"{self.document.source}: <{tag}> missing from the prologue"
                )
        for number in range(1, PORT_COUNT + 1):
            for prefix in ("Input", "Output"):
                if f"{prefix}{number}" not in self.labels:
                    raise MalformedSettingsError(
                        f"{self.document.source}: label {prefix}{number} is missing"
                    )
        stray = sorted(
            set(self.labels)
            - {f"{p}{n}" for p in ("Input", "Output") for n in range(1, PORT_COUNT + 1)}
        )
        if stray:
            raise AddressMapError(
                f"{self.document.source}: labels not named Input<n>/Output<n>: {stray}"
            )

    # ---------------------------------------------------------------- assembly
    def _assemble(self) -> DeviceConfig:
        root = dict(self.document.root_attrs)
        for attribute in ("version", "defn"):
            if attribute not in root:
                raise MalformedSettingsError(
                    f"{self.document.source}: <setting> has no {attribute!r} attribute"
                )
        channels = tuple(self._channel(number) for number in range(1, PORT_COUNT + 1))
        return DeviceConfig(
            settings_version=root["version"],
            settings_defn=root["defn"],
            dspversion=self.scalars["dspversion"],
            timestamp=int(self.scalars["timestamp"]),
            lastsaved_ms=int(self.scalars["lastsaved"]),
            sample_rate_hz=self.sample_rate_hz,
            input_labels=tuple(self.labels[f"Input{n}"] for n in range(1, PORT_COUNT + 1)),
            output_labels=tuple(self.labels[f"Output{n}"] for n in range(1, PORT_COUNT + 1)),
            channels=channels,
            bass_management=BassManagement(
                mixer=self.bm_mixer.build(),
                template=FilterPair(
                    family="BM_BPF_ALL_N",
                    output=0,
                    slots={slot: self.bm_template[slot] for slot in sorted(self.bm_template)},
                ),
            ),
            output_mixer=self.out_mixer.build(),
            meters=MeterBank(
                input_dbfs=self._meter_row("input"),
                d_input_dbfs=self._meter_row("d_input"),
                d_output_dbfs=self._meter_row("d_output"),
                compressor_db=self._meter_row("compressor"),
                output_dbfs=self._meter_row("output"),
            ),
            raw=self.raw,
            document=self.document,
        )

    def _meter_row(self, key: str) -> tuple[float, ...]:
        row = self.meters[key]
        return tuple(_need(row.get(n), f"Meter_{key}_{n}") for n in range(1, PORT_COUNT + 1))

    def _channel(self, number: int) -> ChannelConfig:
        acc = self.channels[number]
        compressor = CompressorParams(
            status=_need(acc.compressor_status, f"COMP_{number}_0_status"),
            threshold_dbfs=_need(acc.compressor.get("threshold"), f"COMP_{number}_0_threshold"),
            makeup_gain_db=_need(acc.compressor.get("makeup_gain"), f"COMP_{number}_0_gain"),
            ratio=_need(acc.compressor.get("ratio"), f"COMP_{number}_0_ratio"),
            knee_db=_need(acc.compressor.get("knee"), f"COMP_{number}_0_knee"),
            attack_ms=_need(acc.compressor.get("attack"), f"COMP_{number}_0_atime"),
            release_ms=_need(acc.compressor.get("release"), f"COMP_{number}_0_rtime"),
        )
        return ChannelConfig(
            number=number,
            output_label=self.labels[f"Output{number}"],
            gain_db=_need(acc.gain_db, f"DGain_{number}_0"),
            gain_status=_need(acc.gain_status, f"DGain_{number}_0_status"),
            delay_samples=_need(acc.delay_samples, f"Delay_{number}_0"),
            sample_rate_hz=self.sample_rate_hz,
            compressor=compressor,
            polarity=_need(acc.polarity, f"polarity_out_{number}_0"),
            meters=tuple(_need(acc.meters.get(k), f"Meter_{number}_{k}") for k in range(3)),
            peq=tuple(
                _need(acc.peq.get(s), f"PEQ_{number}_{s}")
                for s in range(1, PEQ_SLOTS_PER_OUTPUT + 1)
            ),
            crossovers=FilterPair(
                family="BPF_N_N",
                output=number,
                slots={
                    s: _need(acc.bpf.get(s), f"BPF_{number}_{s}") for s in CROSSOVER_SLOT_INDICES
                },
            ),
            bm_gain_db=_need(acc.bm_gain_db, f"BM_DGain_{number}"),
            bm_gain_status=_need(acc.bm_gain_status, f"BM_DGain_{number}_status"),
            bm_crossovers=FilterPair(
                family="BM_BPF_N_N",
                output=number,
                slots={
                    s: _need(acc.bm_bpf.get(s), f"BM_BPF_{number}_{s}")
                    for s in CROSSOVER_SLOT_INDICES
                },
            ),
        )


def _number(entry: RawEntry, child: str) -> float:
    text = entry.child(child)
    try:
        return float(text)
    except ValueError as exc:
        raise MalformedSettingsError(f"{entry.name}: <{child}> is {text!r}, not a number") from exc


# =================================================================================
# entry points
# =================================================================================


def loads(
    data: str | bytes,
    *,
    source: str = "<memory>",
    sample_rate_hz: int = DEFAULT_SAMPLE_RATE_HZ,
    extra_filter_types: Iterable[str] = (),
) -> DeviceConfig:
    """Parse settings XML from *data*; see :func:`parse` for the contract."""
    raw = data.encode("utf-8") if isinstance(data, str) else data
    document = _Collector(raw, source).run()
    return _Builder(
        document,
        sample_rate_hz=sample_rate_hz,
        known_filter_types=KNOWN_FILTER_TYPES | frozenset(extra_filter_types),
    ).build()


def parse(
    source: str | Path,
    *,
    sample_rate_hz: int = DEFAULT_SAMPLE_RATE_HZ,
    extra_filter_types: Iterable[str] = (),
) -> DeviceConfig:
    """Read one Flex HT settings file into a :class:`DeviceConfig`.

    Everything is validated on the way in: names against the documented address map, the
    ``addr`` attribute against the address derived from the name, word counts, the
    ``<type>`` vocabulary, the prologue, the sixteen labels and the tiling of the 1 656
    words.  A file that fails any of that is not this format and raises a typed
    :class:`~minirew.errors.SettingsXmlError` subclass rather than producing a half-read
    model.
    """
    path = Path(source)
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise SettingsXmlError(f"cannot read {path}: {exc}") from exc
    return loads(
        raw,
        source=str(path),
        sample_rate_hz=sample_rate_hz,
        extra_filter_types=extra_filter_types,
    )


def dumps(config: DeviceConfig) -> bytes:
    """Serialise *config* again; byte-for-byte the input when nothing was modified."""
    return config.serialize()
