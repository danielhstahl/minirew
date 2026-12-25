"""The biquad design + float32 coefficient codec (``mini-yyl.3``) as assertions.

``src/minirew/minidsp/biquads.py`` implements ``docs/minidsp-xml.md`` §6; this file is the
evidence.  The heart is :class:`TestReferenceSlots`, one case per ``<filter>`` element of
the three presets in ``tests/fixtures/minidsp/``: rebuild the slot from its own
``<type>``/``<freq>``/``<q>``/``<boost>`` and compare with the file - ``hex`` bit for bit
(the only tolerated text difference is a signed zero in identity padding) and ``dec`` to a
relative 1e-9, because the app's ``dec`` is the float64 design and its ``hex`` is that
design quantised to binary32.  Everything else supports that claim:

* :class:`TestCoefficientCodec` - the ``dec``/``hex`` text formats and the quantiser;
* :class:`TestSlotLayout` - the reference array layout: sections then identity padding;
* :class:`TestResponse` - ``scipy``'s ``sosfreqz`` on the stored words vs the design curve;
* :class:`TestInverse` - words back to ``(freq, Q, gain)`` for verification;
* :class:`TestTypeVocabulary` - the ``<type>`` table and the errors for the rest;
* :class:`TestWriterBridge` - a designed slot written through ``DeviceConfig`` and read back.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from minirew.errors import (
    BiquadDesignError,
    UnknownFilterTypeError,
)
from minirew.minidsp import biquads as bq
from minirew.minidsp.config_io import (
    KNOWN_FILTER_TYPES,
    DeviceConfig,
    FilterSlot,
    hexf32,
    parse,
)

REPO = Path(__file__).resolve().parents[1]
FIXTURE_DIR = REPO / "tests" / "fixtures" / "minidsp"

FILES = {
    "A": "Flex HTx-settings-2.xml",
    "B": "Flex HTx-settings-2-extradbbumpright.xml",
    "C": "channel_and_bm.xml",
}
ALIASES = sorted(FILES)

#: ``dec`` may not drift further than this from our float64 design (docs §6).
DEC_RTOL = 1e-9
#: Every slot of every preset, as ``alias:name`` pairs, at collection time.
SLOT_IDS = [
    f"{alias}:{slot.name}"
    for alias in ALIASES
    for slot in parse(FIXTURE_DIR / FILES[alias]).filter_slots()
]


@pytest.fixture(scope="module")
def configs() -> dict[str, DeviceConfig]:
    return {alias: parse(FIXTURE_DIR / name) for alias, name in FILES.items()}


def signed_zero_normalised(words: Any) -> list[float]:
    """The words with negative zero folded onto positive zero (docs §3)."""
    return [0.0 if word == 0.0 else word for word in words]


def rel_error(got: float, want: float) -> float:
    return abs(got - want) / abs(want) if want else abs(got - want)


class TestCoefficientCodec:
    """``dec`` is a rendering of the float64 design, ``hex`` is the binary32 value."""

    def test_hex_list_is_big_endian_binary32_in_order(self) -> None:
        values = [1.0, -10.0, 1.2, 0.4]
        assert bq.coeffs_to_hex(values) == "3f800000,c1200000,3f99999a,3ecccccd"
        # a float32 cannot hold 1.2: the words decode as the quantized values do
        assert bq.hex_to_coeffs("3f800000,c1200000,3f99999a,3ecccccd") == tuple(
            bq.quantize(value) for value in values
        )

    def test_quantize_is_the_binary32_round(self) -> None:
        # the file prints the double; the word is the float32 it rounds to (docs §6)
        assert rel_error(bq.quantize(0.9853143226242235), 0.9853143095970154) == 0.0
        assert bq.quantize(0.1) == hexf32("3dcccccd")
        assert bq.quantize(1.0) == 1.0

    def test_dec_value_is_the_file_s_own_number_format(self) -> None:
        # shortest round-trip decimal, plain notation, no trailing ".0"
        assert bq.dec_value(1.0) == "1"
        assert bq.dec_value(0.0) == "0"
        assert bq.dec_value(-0.0) == "0", "either signed zero prints as 0 (docs §3)"
        assert bq.dec_value(-1.9815733958753616) == "-1.9815733958753616"
        assert bq.dec_value(0.000042443368140115214) == "0.000042443368140115214"
        assert bq.dec_value(0.9853143226242235) == "0.9853143226242235"
        assert bq.dec_value(1e-05) == "0.00001", "never scientific notation"
        assert bq.dec_value(1e16) == "10000000000000000"

    def test_dec_rendering_reproduces_every_reference_dec(self, configs: dict) -> None:
        checked = 0
        for alias in ALIASES:
            config = configs[alias]
            for slot in config.filter_slots():
                text = config.entry(slot.name).dec_text
                assert bq.coeffs_to_dec(bq.dec_coeffs(text)) == text, f"{alias}:{slot.name}"
                checked += len(bq.dec_coeffs(text))
        assert checked > 3000, f"only {checked} dec entries checked"

    def test_dec_and_hex_text_are_generated_from_the_same_numbers(self) -> None:
        values = [0.9853143226242235, -1.9525251108204074, 0.0, 1.0]
        hex_text, dec_text = bq.coeffs_to_hex_and_dec(values)
        assert bq.hex_to_coeffs(hex_text) == tuple(bq.quantize(v) for v in values)
        assert bq.dec_coeffs(dec_text) == tuple(values)

    def test_a_non_finite_coefficient_is_refused(self) -> None:
        with pytest.raises(BiquadDesignError, match="finite"):
            bq.dec_value(float("nan"))
        with pytest.raises(BiquadDesignError, match="finite"):
            bq.coeffs_to_hex([float("inf")])

    def test_a_junk_dec_entry_is_refused(self) -> None:
        with pytest.raises(BiquadDesignError, match="not a number"):
            bq.dec_coeffs("1.0,PK,0")
        assert bq.dec_coeffs("") == ()
        assert bq.hex_to_coeffs("") == ()


class TestSlotLayout:
    """The reference array layout: five words per section, then identity padding."""

    def test_a_fourth_order_slot_is_two_sections_plus_identity(self) -> None:
        design = bq.design("LRLPF_4", 100.0)
        assert len(design.coefficients) == bq.CROSSOVER_SLOT_WORDS
        assert design.word_count == bq.CROSSOVER_SLOT_WORDS
        assert len(design.sections) == 4
        assert len(design.active_sections) == 2
        assert all(section.is_identity for section in design.padding_sections)
        assert design.coefficients[10:] == (1.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0)

    def test_a_peaking_slot_is_one_section_and_no_padding(self) -> None:
        design = bq.design("PK", 158.0, 0.7, -8.5)
        assert len(design.coefficients) == bq.PEQ_SLOT_WORDS
        assert len(design.sections) == 1

    def test_second_order_types_fill_one_section_of_the_slot(self) -> None:
        for name in ("LRLPF_2", "LRHPF_2", "BWLPF_2", "BWHPF_2"):
            design = bq.design(name, 200.0)
            assert len(design.active_sections) == 1, name
            assert len(design.sections) == 4, name

    def test_the_two_lr_sections_are_identical_and_the_bw_two_are_not(self) -> None:
        lr = bq.linkwitz_riley(100.0, 4)
        assert lr[0] == lr[1]
        bw = bq.butterworth(149.0, 4)
        assert bw[0] != bw[1]
        assert bq.section_q(bw[0]) < bq.section_q(bw[1]), "lowest Q / pole radius first"

    def test_lr2_is_the_single_butterworth2_section(self) -> None:
        assert bq.linkwitz_riley(300.0, 2) == bq.butterworth(300.0, 2)
        assert bq.section_q(bq.linkwitz_riley(300.0, 2)[0]) == pytest.approx(0.70710678, abs=1e-6)

    def test_each_family_keeps_its_passband(self) -> None:
        low = bq.design("LRLPF_4", 100.0)
        high = bq.design("LRHPF_4", 100.0)
        assert bq.gain_db(low.sections, 1000.0) < -20.0
        assert bq.gain_db(low.sections, 10.0) == pytest.approx(0.0, abs=1e-3)
        assert bq.gain_db(high.sections, 10.0) < -20.0
        assert bq.gain_db(high.sections, 1000.0) == pytest.approx(0.0, abs=1e-3)

    def test_padding_is_harmless_and_overflow_is_refused(self) -> None:
        sections = bq.butterworth(500.0, 4)
        assert bq.pad_sections(sections, slot_words=20)[:2] == sections
        assert bq.pad_sections(sections, slot_words=10) == sections
        assert bq.identity_sections(0) == ()
        with pytest.raises(BiquadDesignError, match="whole number of sections"):
            bq.pad_sections(sections, slot_words=7)
        with pytest.raises(BiquadDesignError, match="do not fit"):
            bq.pad_sections(sections, slot_words=5)
        with pytest.raises(BiquadDesignError, match="negative"):
            bq.identity_sections(-1)

    def test_section_words_are_the_stored_convention(self) -> None:
        # [b0, b1, b2, -a1, -a2] with a0 = 1 (docs §6.2)
        section = bq.peaking(158.0, 0.7, -8.5)
        assert section.denominator == pytest.approx((1.0, -1.9525251108204074, 0.9529427829329166))
        assert section.words == (section.b0, section.b1, section.b2, section.na1, section.na2)

    def test_design_inputs_outside_the_device_s_range_are_refused(self) -> None:
        with pytest.raises(BiquadDesignError, match="Nyquist"):
            bq.peaking(30_000.0, 0.7, 0.0)
        with pytest.raises(BiquadDesignError, match="Nyquist"):
            bq.peaking(0.0, 0.7, 0.0)
        with pytest.raises(BiquadDesignError, match="Q must be"):
            bq.peaking(158.0, 0.0, 3.0)
        with pytest.raises(BiquadDesignError, match="finite"):
            bq.peaking(158.0, 0.7, float("nan"))
        with pytest.raises(BiquadDesignError, match="Nyquist"):
            bq.butterworth(-1.0, 4)
        with pytest.raises(BiquadDesignError, match="order"):
            bq.butterworth(100.0, 8)
        with pytest.raises(BiquadDesignError, match="order"):
            bq.linkwitz_riley(100.0, 6)
        with pytest.raises(BiquadDesignError, match="passband"):
            bq.butterworth(100.0, 4, ftype="bandstop")


class TestReferenceSlots:
    """Every ``<filter>`` of every preset, rebuilt from its own metadata."""

    @pytest.mark.parametrize("slot_id", SLOT_IDS)
    def test_rebuild_matches_the_file(self, slot_id: str, configs: dict) -> None:
        alias, _, name = slot_id.partition(":")
        slot: FilterSlot = configs[alias].slot(name)
        entry = configs[alias].entry(name)

        if slot.filter_type == "adv":
            # imported coefficients: metadata is decoration, so design must refuse (§6.3)
            with pytest.raises(BiquadDesignError, match="imported coefficients"):
                bq.design(slot.filter_type, slot.freq_hz, slot.q, slot.boost_db, slot=name)
            assert bq.coeffs_to_hex(slot.coefficients) == entry.hex_text
            return

        design = bq.design(slot.filter_type, slot.freq_hz, slot.q, slot.boost_db, slot=name)
        assert len(design.coefficients) == len(slot.coefficients), "slot geometry"

        # 1. hex, bit for bit; a signed zero in identity padding is the one exception
        if design.hex_text != entry.hex_text:
            assert signed_zero_normalised(design.quantized_coefficients) == signed_zero_normalised(
                slot.coefficients
            ), f"{slot_id}: designed {design.hex_text} != file {entry.hex_text}"

        # 2. dec, as a float64 design: the file prints the double, not the widened float32
        reference = bq.dec_coeffs(entry.dec_text)
        for got, want in zip(design.coefficients, reference, strict=True):
            assert rel_error(got, want) <= DEC_RTOL, f"{slot_id}: {got!r} vs {want!r}"

        # 3. the text pair a writer emits must agree with itself
        assert bq.hex_to_coeffs(design.hex_text) == design.quantized_coefficients
        assert bq.dec_coeffs(design.dec_text) == design.coefficients

    def test_the_census_covers_all_three_preset_types(self, configs: dict) -> None:
        """The parametrised cases really are every filter element, of every family."""
        assert len(SLOT_IDS) == 3 * 114
        observed: set[str] = set()
        for alias in ALIASES:
            names = {name.partition(":")[2] for name in SLOT_IDS if name.startswith(f"{alias}:")}
            slots = configs[alias].filter_slots()
            assert {slot.name for slot in slots} == names
            observed.update(slot.filter_type for slot in slots)
        assert observed == set(KNOWN_FILTER_TYPES)

    def test_the_empty_peaking_slots_are_the_identity(self, configs: dict) -> None:
        """A PK slot with ``boost`` 0 stores the identity, not the all-pass formula (§6.3)."""
        empty = real = 0
        for alias in ALIASES:
            for slot in configs[alias].filter_slots():
                if slot.filter_type != "PK":
                    continue
                designed = bq.design("PK", slot.freq_hz, slot.q, slot.boost_db)
                formula = bq.peaking(slot.freq_hz, slot.q or 0.707, slot.boost_db)
                if slot.boost_db == 0.0:
                    empty += 1
                    assert designed.sections[0].is_identity, slot.name
                    assert not formula.is_identity, "the raw formula is an all-pass, not nothing"
                else:
                    real += 1
                    assert not designed.sections[0].is_identity, slot.name
                    assert designed.sections[0] == formula
        assert empty + real == 228, "228 PK slots across the three presets"
        assert real == 6, "the two MSO-era PEQ cuts, three times over"

    def test_the_mso_sections_cannot_be_rebuilt_but_survive_a_round_trip(
        self, configs: dict
    ) -> None:
        adv = [slot for slot in configs["A"].filter_slots() if slot.filter_type == "adv"]
        assert len(adv) == 6
        for slot in adv:
            words = bq.coeffs_to_hex(slot.coefficients)
            assert words == configs["A"].entry(slot.name).hex_text
            assert bq.hex_to_coeffs(words) == tuple(slot.coefficients)


class TestResponse:
    """``scipy.signal.sosfreqz`` on the stored words, against the design curve."""

    def test_sos_undoes_the_stored_sign_flip(self) -> None:
        slot = parse(FIXTURE_DIR / FILES["A"]).slot("BM_BPF_1_1")
        sos = bq.sos_of(slot.sections)
        assert sos.shape == (4, 6)
        assert sos[:, 3].tolist() == [1.0, 1.0, 1.0, 1.0]
        poles = np.roots(sos[0, 3:])
        assert np.all(np.abs(poles) < 1.0), "the negated reading is the stable one (docs §6.2)"
        # reading words 4-5 as +a1, +a2 instead puts the poles outside the unit circle
        naive = np.roots([1.0, slot.sections[0].na1, slot.sections[0].na2])
        assert np.any(np.abs(naive) > 1.0)

    def test_identity_padding_does_not_change_the_response(self) -> None:
        design = bq.design("LRLPF_4", 100.0)
        grid = np.logspace(0, math.log10(20_000), 256)
        padded = design.response(grid)
        bare = bq.response(design.active_sections, grid)
        assert padded.deviation_db(bare) < 1e-12
        assert design.gain_db_at(100.0) == pytest.approx(-6.0206, abs=1e-3)
        assert padded.gain_at(100.0) == pytest.approx(-6.0206, abs=0.01), "grid interpolation"

    def test_reference_crossovers_match_the_ideal_response(self) -> None:
        config = parse(FIXTURE_DIR / FILES["A"])
        grid = np.logspace(0, math.log10(20_000), 400)
        cases = {"BM_BPF_1_1": "LRLPF_4", "BM_BPF_3_1": "BWLPF_4", "BM_BPF_1_5": "LRHPF_4"}
        for name, filter_type in cases.items():
            slot = config.slot(name)
            stored = bq.response(slot.sections, grid)
            ideal = bq.response(bq.design(filter_type, slot.freq_hz).active_sections, grid)
            band = ideal.magnitude_db > -60.0
            deviation = float(np.max(np.abs(stored.magnitude_db[band] - ideal.magnitude_db[band])))
            assert deviation < 0.01, f"{name}: {deviation} dB off the design curve"

    def test_corner_gain_names_the_family(self) -> None:
        """LR4 sums to -6.02 dB at fc, BW4 sits at -3.01 dB (docs §6.3)."""
        assert bq.gain_db(bq.design("LRLPF_4", 100.0).sections, 100.0) == pytest.approx(
            -6.0206, abs=1e-3
        )
        assert bq.gain_db(bq.design("BWLPF_4", 149.0).sections, 149.0) == pytest.approx(
            -3.0103, abs=1e-3
        )
        assert bq.gain_db(bq.design("PK", 158.0, 0.7, -8.5).sections, 158.0) == pytest.approx(
            -8.5, abs=1e-6
        )

    def test_a_pk_slot_peaks_where_it_says(self) -> None:
        design = bq.design("PK", 500.0, 4.0, 6.0)
        grid = np.logspace(math.log10(50.0), math.log10(5_000.0), 512)
        response = design.response(grid)
        peak = float(np.max(response.magnitude_db))
        assert peak == pytest.approx(6.0, abs=0.02), "the grid misses the exact peak"
        assert grid[int(np.argmax(response.magnitude_db))] == pytest.approx(500.0, rel=0.03)
        assert response.magnitude_db[0] == pytest.approx(0.0, abs=0.01), "unity away from f0"

    def test_deviation_needs_the_same_grid(self) -> None:
        design = bq.design("LRLPF_4", 100.0)
        one = design.response(np.logspace(0, 4, 32))
        other = design.response(np.logspace(0, 4, 64))
        with pytest.raises(BiquadDesignError, match="same frequency grid"):
            one.deviation_db(other)


class TestInverse:
    """Words back to ``(freq, Q, gain)`` - the check that a written slot is what was meant."""

    @pytest.mark.parametrize(
        ("freq_hz", "q", "boost_db"),
        [(20.0, 0.707, -12.0), (158.0, 0.7, -8.5), (1_000.0, 4.0, 6.0), (12_000.0, 2.0, 0.5)],
    )
    def test_peaking_round_trips_in_float64(
        self, freq_hz: float, q: float, boost_db: float
    ) -> None:
        decoded = bq.decode_peaking(bq.peaking(freq_hz, q, boost_db))
        assert decoded.freq_hz == pytest.approx(freq_hz, rel=1e-9)
        assert decoded.q == pytest.approx(q, rel=1e-9)
        assert decoded.boost_db == pytest.approx(boost_db, abs=1e-9)

    def test_peaking_round_trips_through_the_words(self) -> None:
        """What a reader gets from float32 words: close, with the float32 slack visible."""
        for freq_hz, q, boost_db in ((158.0, 0.7, -8.5), (690.0, 0.7, 0.1), (500.0, 4.0, 6.0)):
            section = bq.quantize_section(bq.peaking(freq_hz, q, boost_db))
            decoded = bq.decode_peaking(section)
            assert decoded.freq_hz == pytest.approx(freq_hz, rel=1e-4)
            assert decoded.q == pytest.approx(q, rel=1e-3)
            assert decoded.boost_db == pytest.approx(boost_db, abs=5e-3)

    def test_decoding_the_reference_peaking_slots(self, configs: dict) -> None:
        slot = configs["A"].slot("PEQ_1_4")
        assert (slot.freq_hz, slot.q, slot.boost_db) == (158.0, 0.7, -8.5)
        decoded = bq.decode_peaking(bq.hex_to_coeffs(configs["A"].entry("PEQ_1_4").hex_text))
        assert decoded.freq_hz == pytest.approx(158.0, rel=1e-4)
        assert decoded.q == pytest.approx(0.7, rel=1e-3)
        assert decoded.boost_db == pytest.approx(-8.5, abs=5e-3)

    def test_a_shape_that_is_not_peaking_is_refused(self) -> None:
        with pytest.raises(BiquadDesignError, match="pass-through"):
            bq.decode_peaking(bq.identity_sections(1)[0])
        with pytest.raises(BiquadDesignError, match="not a peaking section"):
            bq.decode_peaking(bq.design("LRLPF_4", 100.0).sections[0].words)
        with pytest.raises(BiquadDesignError, match="is 5 words"):
            bq.decode_peaking((1.0, 0.0, 0.0))

    def test_crossover_round_trips_the_corner_and_the_qs(self) -> None:
        lr = bq.design("LRLPF_4", 100.0)
        decoded = bq.decode_crossover(lr.sections)
        assert decoded.freq_hz == pytest.approx(100.0, rel=1e-6)
        assert decoded.section_qs == pytest.approx((0.70710678, 0.70710678), abs=1e-6)
        assert decoded.family == "linkwitz_riley"

        bw = bq.design("BWLPF_4", 149.0)
        decoded_bw = bq.decode_crossover(bw.sections)
        assert decoded_bw.freq_hz == pytest.approx(149.0, rel=1e-6)
        assert decoded_bw.section_qs[0] == pytest.approx(0.5412, abs=1e-3)
        assert decoded_bw.section_qs[1] == pytest.approx(1.3066, abs=1e-3)
        assert decoded_bw.family == "butterworth"

    def test_decoding_a_reference_crossover_slot_finds_its_documented_corner(
        self, configs: dict
    ) -> None:
        for name, corner in (("BM_BPF_1_1", 100.0), ("BM_BPF_3_1", 149.0), ("BM_BPF_1_5", 100.0)):
            slot = configs["A"].slot(name)
            decoded = bq.decode_crossover(slot.sections)
            assert decoded.freq_hz == pytest.approx(corner, rel=1e-3), name
            assert len(decoded.section_qs) == 2

    def test_a_slot_of_pass_throughs_has_no_crossover(self) -> None:
        with pytest.raises(BiquadDesignError, match="pass-through sections"):
            bq.decode_crossover(bq.identity_sections(4))

    def test_degenerate_sections_are_refused_rather_than_reported_as_metadata(self) -> None:
        # a section whose words have no (freq, Q, gain) reading: b1 == -word4 keeps them
        # "peaking-shaped" so the positivity guards are what stop them
        with pytest.raises(BiquadDesignError, match="must be positive"):
            bq.decode_peaking((-1.0, 0.0, 0.0, 0.0, 0.0))
        with pytest.raises(BiquadDesignError, match="must be positive"):
            bq.decode_peaking((0.5, 0.0, 0.5, 0.0, 0.0))
        # poles on the imaginary axis (1 + z^-2): undamped, so no Q
        assert bq.section_q((0.1, 0.0, 0.1, 0.0, -1.0)) == math.inf
        assert bq.section_corner_hz((0.1, 0.0, 0.1, 0.0, -1.0)) == 12_000.0
        params = bq.CrossoverParams(100.0, ())
        with pytest.raises(BiquadDesignError, match="no sections"):
            _ = params.family

    def test_the_design_exposes_its_spec_and_its_sos(self) -> None:
        design = bq.design("BWLPF_4", 149.0)
        assert design.spec is bq.FILTER_TYPES["BWLPF_4"]
        assert design.sos.shape == (4, 6)
        # no sections at all reads as a pass-through, so sos_of never returns an empty array
        assert bq.sos_of(())[0].tolist() == [1.0, 0.0, 0.0, 1.0, 0.0, 0.0]


class TestTypeVocabulary:
    """The ``<type>`` table, and the two errors for the types that cannot be designed."""

    def test_observed_types_are_exactly_the_corpus_vocabulary(self) -> None:
        observed = {spec.name for spec in bq.FILTER_TYPES.values() if spec.observed}
        assert observed == set(KNOWN_FILTER_TYPES)

    def test_type_table_names_the_designer_and_the_slot(self) -> None:
        assert bq.spec_of("PK").family == "peaking"
        assert bq.spec_of("PK").slot_words == bq.PEQ_SLOT_WORDS
        assert bq.spec_of("LRLPF_4").family == "linkwitz_riley"
        assert bq.spec_of("LRLPF_4").passband == "lowpass"
        assert bq.spec_of("BWHPF_4").order == 4
        assert bq.spec_of("BWHPF_4").sections == 2
        assert bq.spec_of("LRLPF_4").sections == 2
        assert bq.spec_of("LRLPF_2").sections == 1
        assert bq.spec_of("PK").sections == 1
        assert bq.spec_of("adv").rebuildable is False

    def test_an_unknown_type_is_a_different_device(self) -> None:
        with pytest.raises(UnknownFilterTypeError) as excinfo:
            bq.design("LRLPF_8", 100.0, slot="BM_BPF_1_1")
        assert excinfo.value.filter_type == "LRLPF_8"
        assert excinfo.value.slot == "BM_BPF_1_1"

    def test_adv_refuses_to_be_designed(self) -> None:
        with pytest.raises(BiquadDesignError, match="display decoration"):
            bq.design("adv", 20.0, 0.7, 0.0, slot="PEQ_7_1")

    def test_an_empty_peaking_slot_is_the_identity_unless_asked_otherwise(self) -> None:
        assert bq.design("PK", 158.0, 0.7, 0.0).sections[0].is_identity
        assert not bq.design("PK", 158.0, 0.7, 0.0, empty_is_identity=False).sections[0].is_identity

    def test_a_non_default_sample_rate_is_honoured(self) -> None:
        at_48 = bq.design("LRLPF_4", 100.0)
        at_96 = bq.design("LRLPF_4", 100.0, sample_rate_hz=96_000)
        assert at_48.hex_text != at_96.hex_text
        assert at_96.sample_rate_hz == 96_000
        assert bq.gain_db(at_96.sections, 100.0, sample_rate_hz=96_000) == pytest.approx(
            -6.0206, abs=1e-3
        )
        assert at_96.gain_db_at(100.0) == pytest.approx(-6.0206, abs=1e-3)


class TestWriterBridge:
    """A designed slot written through ``DeviceConfig`` and read back from the bytes."""

    def test_a_written_slot_reads_back_as_the_design(self, tmp_path: Path) -> None:
        config = parse(FIXTURE_DIR / FILES["A"])
        design = bq.design("PK", 500.0, 4.0, -6.0)
        hex_text, dec_text = bq.coeffs_to_hex_and_dec(design.coefficients)
        config.set_element_value("PEQ_1_3", dec_text=dec_text, hex_text=hex_text)
        assert config.dirty_elements == ("PEQ_1_3",)

        target = config.write_to(tmp_path / "written.xml")
        again = parse(target)
        slot = again.slot("PEQ_1_3")
        assert slot.coefficients == design.quantized_coefficients
        assert bq.decode_peaking(slot.sections[0]).boost_db == pytest.approx(-6.0, abs=1e-4)
        assert slot.applied, "bypass is not the codec's business (docs §7)"
        assert again.entry("PEQ_1_3").hex_text == hex_text

        # and the rest of the file is untouched, so only one element differs from A
        original = parse(FIXTURE_DIR / FILES["A"])
        changed = [
            name
            for name in original.raw
            if original.entry(name).hex_text != again.entry(name).hex_text
        ]
        assert changed == ["PEQ_1_3"]

    def test_a_written_lr4_pair_reproduces_the_reference_words(self) -> None:
        low = bq.design("LRLPF_4", 100.0)
        high = bq.design("LRHPF_4", 100.0)
        reference = parse(FIXTURE_DIR / FILES["A"])
        assert low.hex_text == reference.entry("BM_BPF_1_1").hex_text
        assert high.hex_text == reference.entry("BM_BPF_1_5").hex_text
