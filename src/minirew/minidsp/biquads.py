"""Design, quantise and read back the biquads the Flex HT actually runs.

``config_io`` reads a preset and writes one back; this module is the arithmetic half of
the codec (``docs/minidsp-xml.md`` §6, and ``mini-yyl.3``): it turns a filter slot's
*metadata* - ``<type>``, ``<freq>``, ``<q>``, ``<boost>`` - into the coefficient array the
device loads, and reads those words back as ``(freq, Q, gain)`` so a round trip can be
checked against the design it came from.  Everything here is validated against the three
reference presets in ``tests/fixtures/minidsp/``: rebuilding their 330 rebuildable slots
(342 elements less the 12 whose ``type=adv`` coefficients MSO wrote) reproduces the file's
``hex`` **bit for bit** - the only text differences are 7 slots whose identity padding holds
a negative zero - and its ``dec`` to a relative 5.6e-12 (``tests/test_minidsp_biquads.py``).

Three things the fixtures force on this code; everything else here follows from them:

* **the stored convention** (docs §6.2): five words per section, ``[b0, b1, b2, -a1, -a2]``
  with ``a0 = 1`` - the denominator negated.  :class:`~minirew.minidsp.config_io.Biquad`
  carries those words and :attr:`~minirew.minidsp.config_io.Biquad.denominator` undoes the
  flip for ``scipy``.
* **float64 design, binary32 words** (docs §3, §6): the maths below runs in double and the
  words are ``struct.pack(">f", ...)`` - big-endian binary32, eight lower-case hex digits.
  ``dec`` prints the *float64 design*, not the widened float32: the file writes
  ``0.9853143226242235`` where its word ``3f7c3d8f`` widens to ``0.9853143095970154``.  The
  identity a codec has to keep is ``f32hex(float(dec)) == hex``, which is exactly why the
  design stays in double and the words are quantised once, at the end.
* **one slot, one or four biquads** (docs §6.1): a ``PEQ_*`` slot is 5 words (one section);
  a ``BPF_*``/``BM_BPF_*`` slot is 20 words, sections 1-2 carrying the filter and 3-4 the
  identity.  :func:`design` returns exactly that layout.

    from minirew.minidsp import biquads as bq

    lr = bq.design("LRLPF_4", 100.0)      # a 20-word crossover slot, as the file writes it
    lr.hex_text                            # '38320538,38b20538,...,3f800000,00000000,...'
    len(lr.coefficients)                   # 20
    lr.gain_db_at(100.0)                   # -6.0206 dB: the LR4 corner, from the words
    bq.decode_peaking(bq.peaking(158.0, 0.7, -8.5))   # back to (freq, Q, gain)
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Final, Literal

import numpy as np
from scipy import signal

from ..errors import BiquadDesignError, UnknownFilterTypeError
from .config_io import (
    DEFAULT_SAMPLE_RATE_HZ,
    IDENTITY_SECTION,
    Biquad,
    f32hex,
    hexf32,
)

__all__ = [
    "CROSSOVER_SLOT_WORDS",
    "FILTER_TYPES",
    "ORDERS",
    "PEQ_SLOT_WORDS",
    "SECTION_WORDS",
    "Biquad",
    "BiquadDesignError",
    "CrossoverParams",
    "FilterDesign",
    "FilterTypeSpec",
    "FrequencyResponse",
    "PeakingParams",
    "butterworth",
    "coeffs_to_dec",
    "coeffs_to_hex",
    "coeffs_to_hex_and_dec",
    "dec_coeffs",
    "dec_value",
    "decode_crossover",
    "decode_peaking",
    "design",
    "gain_db",
    "hex_to_coeffs",
    "identity_sections",
    "linkwitz_riley",
    "pad_sections",
    "peaking",
    "quantize",
    "quantize_section",
    "response",
    "section_corner_hz",
    "section_q",
    "sos_of",
    "spec_of",
]

#: ``Passband`` is the low-pass/high-pass choice, spelled the way ``scipy`` spells it.
Passband = Literal["lowpass", "highpass"]
#: The four designer families a ``<type>`` string can name.
Family = Literal["peaking", "butterworth", "linkwitz_riley", "imported"]

#: Words per stored section (docs §6.2).
SECTION_WORDS: Final = 5
#: A ``PEQ_<n>_<slot>`` slot: one biquad (docs §6.1).
PEQ_SLOT_WORDS: Final = 5
#: A ``BPF_*``/``BM_BPF_*`` slot: four sections, the last two normally the identity (§6.1).
CROSSOVER_SLOT_WORDS: Final = 20
#: Orders the codec designs.  A slot is one or two biquads, so nothing else fits (docs §6.1).
ORDERS: Final = (2, 4)

_ALIASES: Final[dict[str, str]] = {
    "low": "lowpass",
    "lp": "lowpass",
    "lpf": "lowpass",
    "lo": "lowpass",
    "high": "highpass",
    "hp": "highpass",
    "hpf": "highpass",
    "hi": "highpass",
}


# =================================================================================
# the filter-type vocabulary (docs §6.3)
# =================================================================================


@dataclass(frozen=True, slots=True)
class FilterTypeSpec:
    """What one ``<type>`` string means, as data.

    ``family`` says which designer produces the words, ``passband`` and ``order`` are that
    designer's arguments, ``slot_words`` is the slot the type is packed into and
    ``rebuildable`` is False for ``adv``, whose coefficients came from somewhere else and
    whose ``freq``/``q``/``boost`` are leftover display decoration (docs §6.3).
    ``observed`` records whether the string actually occurs in a reference preset: the
    ``*_2`` names are the codec's own second-order spelling, accepted for writing and
    reading but not attested by the three fixtures.
    """

    name: str
    family: Family
    passband: str
    order: int
    slot_words: int
    rebuildable: bool
    observed: bool

    @property
    def sections(self) -> int:
        """Biquad sections the family produces (before slot padding)."""
        if self.family == "peaking":
            return 1
        if self.family == "butterworth":
            return self.order // 2
        return 1 if self.order == 2 else 2


def _spec(
    name: str,
    family: Family,
    passband: str = "",
    order: int = 2,
    slot_words: int = PEQ_SLOT_WORDS,
    *,
    rebuildable: bool = True,
    observed: bool = True,
) -> FilterTypeSpec:
    return FilterTypeSpec(
        name=name,
        family=family,
        passband=passband,
        order=order,
        slot_words=slot_words,
        rebuildable=rebuildable,
        observed=observed,
    )


#: Every ``<type>`` the codec knows: the six the fixtures show plus the second-order
#: spellings the design functions support (``LRLPF_2`` ... ``BWHPF_2``).
FILTER_TYPES: Final[dict[str, FilterTypeSpec]] = {
    s.name: s
    for s in (
        _spec("PK", "peaking"),
        _spec("adv", "imported", rebuildable=False),
        _spec("LRLPF_2", "linkwitz_riley", "lowpass", 2, CROSSOVER_SLOT_WORDS, observed=False),
        _spec("LRLPF_4", "linkwitz_riley", "lowpass", 4, CROSSOVER_SLOT_WORDS),
        _spec("LRHPF_2", "linkwitz_riley", "highpass", 2, CROSSOVER_SLOT_WORDS, observed=False),
        _spec("LRHPF_4", "linkwitz_riley", "highpass", 4, CROSSOVER_SLOT_WORDS),
        _spec("BWLPF_2", "butterworth", "lowpass", 2, CROSSOVER_SLOT_WORDS, observed=False),
        _spec("BWLPF_4", "butterworth", "lowpass", 4, CROSSOVER_SLOT_WORDS),
        _spec("BWHPF_2", "butterworth", "highpass", 2, CROSSOVER_SLOT_WORDS, observed=False),
        _spec("BWHPF_4", "butterworth", "highpass", 4, CROSSOVER_SLOT_WORDS),
    )
}


def spec_of(filter_type: str, *, slot: str = "") -> FilterTypeSpec:
    """The :class:`FilterTypeSpec` behind a ``<type>`` string.

    An unseen type is a different device or a newer app, not something to guess at
    (:class:`~minirew.errors.UnknownFilterTypeError`, docs §9.3).
    """
    spec = FILTER_TYPES.get(filter_type)
    if spec is None:
        raise UnknownFilterTypeError(
            f"{slot or 'filter'}: filter type {filter_type!r} is not one of "
            f"{', '.join(sorted(FILTER_TYPES))}",
            filter_type=filter_type,
            slot=slot or filter_type,
        )
    return spec


# =================================================================================
# float32 coefficient codec (docs §3, §6)
# =================================================================================


def quantize(value: float) -> float:
    """The binary32 round a float64 design value takes on its way into a word.

    The device computes in double and stores single, so a coefficient *is*
    ``quantize(design)``; comparing designs in float64 and words in float32 is what makes
    a rebuilt slot agree bit-for-bit while its ``dec`` text differs in the 12th digit.
    """
    return hexf32(f32hex(float(value)))


def dec_value(value: float) -> str:
    """Render one coefficient the way a ``<dec>`` entry is printed.

    The reference files print the *shortest round-trip* decimal of the double, in plain
    notation with no exponent and no trailing ``.0``: ``1``, ``-1.9815733958753616``,
    ``0.000042443368140115214``.  Both signs of zero print as ``0`` (docs §3), which is
    exactly why ``dec`` is a rendering and ``hex`` is the value.  Verified against all
    3 240 ``<dec>`` entries of the three presets.
    """
    number = float(value)
    if not math.isfinite(number):
        raise BiquadDesignError(f"{value!r} is not a finite coefficient")
    if number == 0.0:
        return "0"
    text = repr(number)
    if "e" in text or "E" in text:
        text = format(Decimal(text), "f")
    if text.endswith(".0"):
        text = text[:-2]
    return text


def coeffs_to_dec(values: Sequence[float]) -> str:
    """The ``<dec>`` body of a slot: comma-separated float64 values."""
    return ",".join(dec_value(value) for value in values)


def coeffs_to_hex(values: Sequence[float]) -> str:
    """The ``<hex>`` body of a slot: comma-separated big-endian binary32 words.

    A non-finite value is a broken design, not a word: ``inf`` and ``nan`` pack happily and
    a preset that loads them bricks the signal path, so they are refused here.
    """
    words = []
    for value in values:
        if not math.isfinite(float(value)):
            raise BiquadDesignError(f"{value!r} is not a finite coefficient")
        words.append(f32hex(value))
    return ",".join(words)


def coeffs_to_hex_and_dec(values: Sequence[float]) -> tuple[str, str]:
    """Both children of a slot at once, from one list of float64 coefficients.

    The pair a writer hands to
    :meth:`~minirew.minidsp.config_io.DeviceConfig.set_element_value`; keeping them in one
    call is what stops ``dec`` and ``hex`` disagreeing.
    """
    return coeffs_to_hex(values), coeffs_to_dec(values)


def _entries(text: str) -> list[str]:
    if not text.strip():
        return []
    return [word.strip() for word in text.split(",")]


def hex_to_coeffs(text: str) -> tuple[float, ...]:
    """Parse a ``<hex>`` body into values (big-endian binary32, exact in a double)."""
    return tuple(hexf32(word, where="filter <hex>") for word in _entries(text))


def dec_coeffs(text: str) -> tuple[float, ...]:
    """Parse a ``<dec>`` body into values - the app's float64, wider than the words."""
    out: list[float] = []
    for entry in _entries(text):
        try:
            out.append(float(entry))
        except ValueError:
            raise BiquadDesignError(f"filter <dec>: {entry!r} is not a number") from None
    return tuple(out)


# =================================================================================
# section plumbing: the stored convention, quantised and padded (docs §6.1, §6.2)
# =================================================================================


def quantize_section(section: Biquad | Sequence[float]) -> Biquad:
    """A whole section as the device runs it: every word through :func:`quantize`."""
    return Biquad(*(quantize(word) for word in _words(section)))


def _as_biquad(section: Biquad | Sequence[float]) -> Biquad:
    return section if isinstance(section, Biquad) else Biquad.from_words(_words(section))


def _words(section: Biquad | Sequence[float], *, where: str = "section") -> tuple[float, ...]:
    """The five stored words of a section, whatever shape it arrived in."""
    if isinstance(section, Biquad):
        return section.words
    words = tuple(float(w) for w in section)
    if len(words) != SECTION_WORDS:
        raise BiquadDesignError(f"{where}: a section is {SECTION_WORDS} words, got {len(words)}")
    return words


def identity_sections(count: int) -> tuple[Biquad, ...]:
    """``count`` pass-through sections - the padding of a 20-word slot (docs §6.1)."""
    if count < 0:
        raise BiquadDesignError(f"cannot make a negative number ({count}) of sections")
    return tuple(Biquad(*IDENTITY_SECTION) for _ in range(int(count)))


def pad_sections(
    sections: Sequence[Biquad], *, slot_words: int = CROSSOVER_SLOT_WORDS
) -> tuple[Biquad, ...]:
    """Pad a section list out to a whole slot with identity sections.

    This is the reference array layout: ``[b0,b1,b2,-a1,-a2]`` per section, then
    ``1,0,0,0,0`` for every unused section.  A 4th-order crossover fills two of the four
    slots of a 20-word array and leaves the last two alone (docs §6.1, §9 writer rule 4).
    """
    words = int(slot_words)
    if words % SECTION_WORDS:
        raise BiquadDesignError(f"a slot is a whole number of sections, not {slot_words} words")
    capacity = words // SECTION_WORDS
    if len(sections) > capacity:
        raise BiquadDesignError(f"{len(sections)} sections do not fit a {words}-word slot")
    return tuple(sections) + identity_sections(capacity - len(sections))


def sos_of(sections: Sequence[Biquad | Sequence[float]]) -> np.ndarray:
    """The sections as a ``scipy`` SOS array: ``[b0, b1, b2, 1, a1, a2]`` per row.

    The stored ``-a1, -a2`` are flipped back here (docs §6.2), so an SOS built from a slot
    read straight as ``a`` would put the poles outside the unit circle.
    """
    rows = []
    for section in sections:
        b0, b1, b2, na1, na2 = _words(section)
        rows.append((b0, b1, b2, 1.0, -na1, -na2))
    if not rows:
        rows = [(*IDENTITY_SECTION[:3], 1.0, 0.0, 0.0)]
    return np.asarray(rows, dtype=float)


# =================================================================================
# designs
# =================================================================================


def _check_frequency(freq_hz: float, sample_rate: int, *, what: str) -> float:
    frequency = float(freq_hz)
    if not math.isfinite(frequency) or not 0.0 < frequency < sample_rate / 2.0:
        raise BiquadDesignError(
            f"{what} {freq_hz} Hz is outside 0..{sample_rate / 2.0:g} Hz (the Nyquist limit)"
        )
    return frequency


def _check_passband(ftype: str) -> Passband:
    band = _ALIASES.get(str(ftype).strip().lower(), str(ftype).strip().lower())
    if band not in ("lowpass", "highpass"):
        raise BiquadDesignError(f"passband {ftype!r} is not 'lowpass' or 'highpass'")
    return band  # type: ignore[return-value]


def _check_order(order: int) -> int:
    if int(order) not in ORDERS:
        raise BiquadDesignError(f"order {order} is not one of {ORDERS}")
    return int(order)


def peaking(
    freq_hz: float,
    q: float,
    boost_db: float,
    *,
    sample_rate_hz: int = DEFAULT_SAMPLE_RATE_HZ,
) -> Biquad:
    """The device's ``type=PK`` section: an RBJ peaking/equaliser biquad.

    With ``G = 10**(boost/40)``, ``w0 = 2 pi f0 / fs`` and ``alpha = sin(w0) / (2 Q)``::

        b = [1 + alpha*G, -2 cos(w0), 1 - alpha*G]
        a = [1 + alpha/G, -2 cos(w0), 1 - alpha/G]

    divided by ``a[0]`` and stored negated in the last two words.  Two things matter here
    and both are proved by the fixtures (docs §6.3): the denominator uses ``alpha/G``, so
    ``|H(f0)|`` is exactly ``boost_db`` (the textbook ``a = [1 - alpha*G, ...]`` variant
    makes ``b`` the reverse of ``a``, an all-pass); and the maths runs in float64, because
    that is what reproduces the reference ``dec`` text.
    """
    f0 = _check_frequency(freq_hz, sample_rate_hz, what="peaking centre frequency")
    quality = float(q)
    if not math.isfinite(quality) or quality <= 0.0:
        raise BiquadDesignError(f"peaking Q must be > 0, got {q}")
    gain = float(boost_db)
    if not math.isfinite(gain):
        raise BiquadDesignError(f"peaking boost must be finite, got {boost_db}")
    g = 10.0 ** (gain / 40.0)
    w0 = 2.0 * math.pi * f0 / sample_rate_hz
    cos_w0, sin_w0 = math.cos(w0), math.sin(w0)
    alpha = sin_w0 / (2.0 * quality)
    b = (1.0 + alpha * g, -2.0 * cos_w0, 1.0 - alpha * g)
    a = (1.0 + alpha / g, -2.0 * cos_w0, 1.0 - alpha / g)
    a0 = a[0]
    return Biquad(
        b[0] / a0,
        b[1] / a0,
        b[2] / a0,
        -(a[1] / a0),
        -(a[2] / a0),
    )


def _conjugate_poles(poles: np.ndarray) -> list[tuple[complex, complex]]:
    """Group a pole list into conjugate pairs, lowest radius (lowest ``Q``) first.

    That ordering is the one the reference files use for a 4th-order Butterworth: Q 0.5412
    then 1.3066, pole radii ascending (docs §6.3).
    """
    pairs: list[tuple[complex, complex]] = []
    used: set[int] = set()
    for i, pole in enumerate(poles):
        if i in used:
            continue
        for j in range(i + 1, len(poles)):
            if j in used or abs(pole - np.conj(poles[j])) > 1e-9:
                continue
            pairs.append((complex(pole), complex(poles[j])))
            used.update({i, j})
            break
    if len(used) != len(poles):  # pragma: no cover - orders 2 and 4 always pair up
        raise BiquadDesignError(f"cannot pair {len(poles)} prototype poles into conjugate pairs")
    return sorted(pairs, key=lambda pair: abs(pair[0]))


def _normalised_section(pole: complex, mate: complex, band: Passband) -> Biquad:
    """One biquad from a digital pole pair, normalised to unity gain in the passband.

    The poles come from ``scipy`` (bilinear, prewarped, so the corner lands exactly on
    ``fc``); the numerator is then set from the denominator rather than split across the
    sections, which is what the device does: ``b0 = (1 + a1 + a2)/4`` for a low-pass -
    unity at DC - and ``b0 = (1 - a1 + a2)/4`` for a high-pass - unity at Nyquist - with
    ``b = b0 * [1, +-2, 1]``.  Splitting ``scipy``'s overall gain evenly instead lands the
    two sections of a 4th-order Butterworth ~0.5 % off the reference words.
    """
    denominator = np.poly([pole, mate])  # [1, a1, a2] in z^-1
    a1 = float(np.real(denominator[1]))
    a2 = float(np.real(denominator[2]))
    if band == "lowpass":
        b0 = (1.0 + a1 + a2) / 4.0
        sign = 1.0
    else:
        b0 = (1.0 - a1 + a2) / 4.0
        sign = -1.0
    return Biquad(b0, sign * 2.0 * b0, b0, -a1, -a2)


def butterworth(
    freq_hz: float,
    order: int = 4,
    *,
    ftype: str = "lowpass",
    sample_rate_hz: int = DEFAULT_SAMPLE_RATE_HZ,
) -> tuple[Biquad, ...]:
    """The sections of a Butterworth low-/high-pass: ``order`` 2 -> one biquad, 4 -> two.

    A 4th-order Butterworth is two *different* biquads (Q 0.5412 then 1.3066), so its slot
    holds two sections and ``|H(fc)|`` is -3.01 dB; each section is unity-gain in the
    passband, so the cascade is too (docs §6.3).
    """
    fc = _check_frequency(freq_hz, sample_rate_hz, what="Butterworth corner frequency")
    band = _check_passband(ftype)
    _check_order(order)
    _, poles, _ = signal.butter(
        int(order), fc, "low" if band == "lowpass" else "high", output="zpk", fs=sample_rate_hz
    )
    return tuple(_normalised_section(pole, mate, band) for pole, mate in _conjugate_poles(poles))


def linkwitz_riley(
    freq_hz: float,
    order: int = 4,
    *,
    ftype: str = "lowpass",
    sample_rate_hz: int = DEFAULT_SAMPLE_RATE_HZ,
) -> tuple[Biquad, ...]:
    """The sections of a Linkwitz-Riley low-/high-pass (the Flex HT crossovers).

    ``LR(2n)`` is two identical Butterworth-``n`` sections summed in acoustic quadrature,
    so LR4 - the crossover every reference preset uses - is the same biquad twice and
    ``|H(fc)| = -6.02 dB``.  LR2 is the degenerate case: a single second-order Butterworth
    (Q 0.7071), which is why ``LR2 == BW2`` here (docs §6.3).
    """
    _check_order(order)
    sections = butterworth(freq_hz, 2, ftype=ftype, sample_rate_hz=sample_rate_hz)
    return sections if order == 2 else sections * 2


# =================================================================================
# a whole slot: metadata in, dec/hex out
# =================================================================================


@dataclass(frozen=True, slots=True)
class FilterDesign:
    """A designed slot: the metadata it came from, its sections and both renderings.

    ``sections`` is already padded to ``slot_words`` (5 for a ``PEQ_*`` slot, 20 for a
    ``BPF_*``/``BM_BPF_*`` one), so :attr:`coefficients` can go straight into
    :meth:`~minirew.minidsp.config_io.DeviceConfig.set_element_value` and
    :attr:`hex_text` is byte-comparable with the file's ``<hex>``.
    """

    filter_type: str
    freq_hz: float
    q: float
    boost_db: float
    sections: tuple[Biquad, ...]
    sample_rate_hz: int = DEFAULT_SAMPLE_RATE_HZ
    slot_words: int = CROSSOVER_SLOT_WORDS

    @property
    def spec(self) -> FilterTypeSpec:
        return spec_of(self.filter_type)

    @property
    def active_sections(self) -> tuple[Biquad, ...]:
        """The sections that carry the filter; the rest is identity padding (docs §6.1)."""
        return tuple(section for section in self.sections if not section.is_identity)

    @property
    def padding_sections(self) -> tuple[Biquad, ...]:
        return tuple(section for section in self.sections if section.is_identity)

    @property
    def word_count(self) -> int:
        return SECTION_WORDS * len(self.sections)

    @property
    def coefficients(self) -> tuple[float, ...]:
        """The slot's words, float64, in stored order - the ``dec`` numbers."""
        return tuple(word for section in self.sections for word in section.words)

    @property
    def dec_text(self) -> str:
        return coeffs_to_dec(self.coefficients)

    @property
    def hex_text(self) -> str:
        return coeffs_to_hex(self.coefficients)

    @property
    def quantized_coefficients(self) -> tuple[float, ...]:
        """The float64 design after the binary32 round - what the device really runs."""
        return tuple(quantize(value) for value in self.coefficients)

    @property
    def sos(self) -> np.ndarray:
        return sos_of(self.sections)

    def response(self, freqs: Sequence[float] | np.ndarray) -> FrequencyResponse:
        return response(self.sections, freqs, sample_rate_hz=self.sample_rate_hz)

    def gain_db_at(self, freq_hz: float) -> float:
        return gain_db(self.sections, freq_hz, sample_rate_hz=self.sample_rate_hz)


def design(
    filter_type: str,
    freq_hz: float = 0.0,
    q: float = 0.0,
    boost_db: float = 0.0,
    *,
    sample_rate_hz: int = DEFAULT_SAMPLE_RATE_HZ,
    slot: str = "",
    empty_is_identity: bool = True,
) -> FilterDesign:
    """Rebuild one filter slot from exactly what the file says about it.

    This is the entry point the golden tests use, and the one a writer wants: hand it a
    slot's ``<type>``, ``<freq>``, ``<q>`` and ``<boost>`` and it returns the coefficient
    array - padded to the type's slot size - that the desktop app would have written.

    Two rules from the fixtures are built in:

    * ``type="adv"`` cannot be designed: its coefficients came from MSO and its metadata is
      the leftover factory ladder, so asking is a mistake rather than a typo
      (:class:`~minirew.errors.BiquadDesignError`, docs §6.3).
    * a ``PK`` slot with ``boost == 0`` is an *empty* slot and stores the identity, not the
      formula result (which at ``G = 1`` is an all-pass); pass ``empty_is_identity=False``
      for an explicit 0 dB peaking section.
    """
    spec = spec_of(filter_type, slot=slot)
    if not spec.rebuildable:
        raise BiquadDesignError(
            f"{slot or 'filter'}: type {filter_type!r} carries imported coefficients; its "
            "freq/q/boost are display decoration and do not describe its words (docs §6.3)"
        )
    if spec.family == "peaking":
        if float(boost_db) == 0.0 and empty_is_identity:
            sections: tuple[Biquad, ...] = identity_sections(1)
        else:
            sections = (peaking(freq_hz, q, boost_db, sample_rate_hz=sample_rate_hz),)
    else:
        designer = butterworth if spec.family == "butterworth" else linkwitz_riley
        sections = designer(freq_hz, spec.order, ftype=spec.passband, sample_rate_hz=sample_rate_hz)
    return FilterDesign(
        filter_type=spec.name,
        freq_hz=float(freq_hz),
        q=float(q),
        boost_db=float(boost_db),
        sections=pad_sections(sections, slot_words=spec.slot_words),
        sample_rate_hz=int(sample_rate_hz),
        slot_words=spec.slot_words,
    )


# =================================================================================
# reading words back as metadata (the verification half)
# =================================================================================


@dataclass(frozen=True, slots=True)
class PeakingParams:
    """The ``(freq, Q, gain)`` a ``PK`` section was designed from."""

    freq_hz: float
    q: float
    boost_db: float


@dataclass(frozen=True, slots=True)
class CrossoverParams:
    """The corner and the per-section ``Q`` a low-/high-pass slot was built from."""

    freq_hz: float
    section_qs: tuple[float, ...]

    @property
    def family(self) -> str:
        """``'linkwitz_riley'`` when every section shares one ``Q``, else ``'butterworth'``.

        An LR4 is the same biquad twice (one ``Q``, repeated); a BW4 is two different
        sections (0.5412 and 1.3066).  A single section reads as Linkwitz-Riley, which is
        the same filter as a second-order Butterworth (docs §6.3).
        """
        if not self.section_qs:
            raise BiquadDesignError("no sections to classify")
        first = self.section_qs[0]
        return (
            "butterworth"
            if any(abs(q - first) > 1e-6 for q in self.section_qs)
            else "linkwitz_riley"
        )


def decode_peaking(
    section: Biquad | Sequence[float], *, sample_rate_hz: int = DEFAULT_SAMPLE_RATE_HZ
) -> PeakingParams:
    """Invert the RBJ peaking design: words back to ``(freq_hz, q, boost_db)``.

    With ``a0 = 1`` the stored section is

        b0 = (1 + aG)/A0,  b2 = (1 - aG)/A0,  -a2 = -(1 - a/G)/A0

    so ``b0 + b2 = 2/A0``, whence ``cos(w0) = -b1 / (b0 + b2)`` (and the same identity
    says ``b1 == -na1``, which is how a section that is not a peaking one is caught);
    ``b0 - b2 = 2 aG/A0`` and ``1 + na2 = 2 (a/G)/A0`` give ``G**2 = (b0 - b2)/(1 + na2)``
    and ``alpha = sqrt((b0 - b2)(1 + na2))/(b0 + b2)``, i.e. ``Q = sin(w0)/(2 alpha)``.
    A pass-through section carries no centre frequency and is refused.
    """
    b0, b1, b2, na1, na2 = _words(section)
    if b0 == 1.0 and b1 == 0.0 and b2 == 0.0 and na1 == 0.0 and na2 == 0.0:
        raise BiquadDesignError("a pass-through section has no freq/Q/boost to report")
    scale = max(abs(b0), abs(b1), 1e-12)
    if abs(b1 + na1) > 1e-3 * scale:
        raise BiquadDesignError(
            f"not a peaking section: b1={b1!r} and word 4={na1!r} should be one value negated"
        )
    summed = b0 + b2
    if summed <= 0.0 or 1.0 + na2 <= 0.0:
        raise BiquadDesignError("not a peaking section: b0+b2 and 1+word5 must be positive")
    cos_w0 = max(-1.0, min(1.0, -b1 / summed))
    w0 = math.acos(cos_w0)
    gain_squared = (b0 - b2) / (1.0 + na2)
    alpha = math.sqrt(max((b0 - b2) * (1.0 + na2), 0.0)) / summed
    if gain_squared <= 0.0:
        raise BiquadDesignError("not a peaking section: (b0-b2)/(1+word5) must be positive")
    quality = math.sin(w0) / (2.0 * alpha) if alpha > 0.0 else math.inf
    return PeakingParams(
        freq_hz=sample_rate_hz * w0 / (2.0 * math.pi),
        q=quality,
        boost_db=20.0 * math.log10(gain_squared),
    )


def _digital_poles(section: Biquad | Sequence[float]) -> np.ndarray:
    """The two poles of a stored section (denominator read with the sign flip undone)."""
    _b0, _b1, _b2, na1, na2 = _words(section)
    return np.roots([1.0, -na1, -na2])


def _analog_pole(pole: complex, sample_rate: int) -> complex:
    """Inverse bilinear: the analog prototype pole a digital pole came from."""
    return 2.0 * sample_rate * (pole - 1.0) / (pole + 1.0)


def section_corner_hz(
    section: Biquad | Sequence[float], *, sample_rate_hz: int = DEFAULT_SAMPLE_RATE_HZ
) -> float:
    """The corner frequency of one section, read off its poles.

    ``s = 2 fs (z - 1)/(z + 1)`` inverts the bilinear transform, and a second-order
    Butterworth/Linkwitz-Riley section has ``|s| = omega_c`` - which is why the estimate
    survives float32 quantisation of the words (a few 1e-5 relative at 149 Hz).
    """
    poles = _digital_poles(section)
    s = _analog_pole(complex(poles[0]), int(sample_rate_hz))
    return sample_rate_hz * math.atan(abs(s) / (2.0 * sample_rate_hz)) / math.pi


def section_q(
    section: Biquad | Sequence[float], *, sample_rate_hz: int = DEFAULT_SAMPLE_RATE_HZ
) -> float:
    """The ``Q`` of one section, read off its poles (0.7071 for a Butterworth pair)."""
    poles = _digital_poles(section)
    s = _analog_pole(complex(poles[0]), int(sample_rate_hz))
    if s.real == 0.0:
        return math.inf
    return abs(s) / (2.0 * abs(s.real))


def decode_crossover(
    sections: Sequence[Biquad | Sequence[float]],
    *,
    sample_rate_hz: int = DEFAULT_SAMPLE_RATE_HZ,
) -> CrossoverParams:
    """Invert a low-/high-pass slot: corner frequency plus each section's ``Q``.

    Identity padding is ignored, so a whole 20-word slot can be handed in.  An LR4 gives
    one section ``Q`` twice (0.7071), a BW4 two different ones (0.5412, 1.3066), which is
    how a reader tells the families apart without the ``type`` field (docs §6.3).
    """
    used = [section for section in sections if not _as_biquad(section).is_identity]
    if not used:
        raise BiquadDesignError("a slot of pass-through sections has no crossover to report")
    corners = [section_corner_hz(section, sample_rate_hz=sample_rate_hz) for section in used]
    return CrossoverParams(
        freq_hz=sum(corners) / len(corners),
        section_qs=tuple(section_q(section, sample_rate_hz=sample_rate_hz) for section in used),
    )


# =================================================================================
# the response evaluator (compare the words with the design curve)
# =================================================================================


@dataclass(frozen=True, slots=True, eq=False)
class FrequencyResponse:
    """A magnitude/phase grid, for comparing stored words with a design curve."""

    freqs: np.ndarray
    magnitude_db: np.ndarray
    phase_deg: np.ndarray

    def gain_at(self, freq_hz: float) -> float:
        """Magnitude in dB at a grid point, by interpolation (see :func:`gain_db`)."""
        return float(np.interp(float(freq_hz), self.freqs, self.magnitude_db))

    def deviation_db(self, other: FrequencyResponse) -> float:
        """Worst absolute magnitude difference against another response on the same grid."""
        if self.freqs.shape != other.freqs.shape or not np.array_equal(self.freqs, other.freqs):
            raise BiquadDesignError("deviation_db needs two responses on the same frequency grid")
        return float(np.max(np.abs(self.magnitude_db - other.magnitude_db)))


def response(
    sections: Sequence[Biquad | Sequence[float]],
    freqs: Sequence[float] | np.ndarray,
    *,
    sample_rate_hz: int = DEFAULT_SAMPLE_RATE_HZ,
) -> FrequencyResponse:
    """Magnitude (dB) and unwrapped phase (degrees) of a slot or a design on ``freqs``.

    ``scipy.signal.sosfreqz`` over :func:`sos_of` - so the identity padding of a 20-word
    slot is in the cascade and multiplies by one, which is what lets a test feed a whole
    reference slot straight in.
    """
    grid = np.asarray(freqs, dtype=float)
    sos = sos_of(sections)
    _, h = signal.sosfreqz(sos, worN=grid, fs=sample_rate_hz)
    return FrequencyResponse(
        freqs=grid,
        magnitude_db=20.0 * np.log10(np.maximum(np.abs(h), 1e-300)),
        phase_deg=np.degrees(np.unwrap(np.angle(h))),
    )


def gain_db(
    sections: Sequence[Biquad | Sequence[float]],
    freq_hz: float,
    *,
    sample_rate_hz: int = DEFAULT_SAMPLE_RATE_HZ,
) -> float:
    """The exact gain of a slot/sections at one frequency, in dB."""
    sos = sos_of(sections)
    _, h = signal.sosfreqz(sos, worN=np.asarray([float(freq_hz)]), fs=sample_rate_hz)
    return float(20.0 * math.log10(max(abs(h[0]), 1e-300)))
