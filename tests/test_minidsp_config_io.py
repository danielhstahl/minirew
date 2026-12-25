"""The Flex HT settings reader (``mini-yyl.2``) as assertions.

Everything is checked against the three real presets in ``tests/fixtures/minidsp/`` and
against ``tests/fixtures/expected.json`` (the owner's own notes, transcribed), so nothing
here restates a number the fixtures already carry.  The groups:

* the float32 / uint32 word codecs and the delay codec, on the anchors from the docs;
* the embedded family table is what ``data/minidsp_addr_map.json`` says, and its address
  formulas reproduce the ``addr`` of all 690 elements of every preset;
* ``parse`` round-trips an unmodified file **byte for byte**, and the model behind it
  (gains, delays, PEQ and crossover slots, labels, matrices, meters, compressor);
* the numbers ``docs/minidsp-xml.md`` enumerates: the SPL trims, the MSO sections, the
  inverted ``<bypass>``, the crossover pairs, the factory defaults;
* typed errors for the ways a file can be wrong: unknown filter type, unparseable hex,
  an address outside the map, a missing element, XML that is not well-formed.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from minirew.errors import (
    AddressMapError,
    HexWordError,
    MalformedSettingsError,
    SettingsXmlError,
    UnknownFilterTypeError,
)
from minirew.minidsp.config_io import (
    ELEMENT_COUNT,
    FAMILIES,
    IDENTITY_SECTION,
    KNOWN_FILTER_TYPES,
    WORD_COUNT,
    Biquad,
    DeviceConfig,
    FilterPair,
    MeterBank,
    MixerMatrix,
    MixerRow,
    RawEntry,
    SettingsDocument,
    dumps,
    f32hex,
    find_family,
    hexf32,
    hexu32,
    loads,
    ms_to_samples,
    parse,
    samples_to_ms,
    u32hex,
)

REPO = Path(__file__).resolve().parents[1]
FIXTURE_DIR = REPO / "tests" / "fixtures" / "minidsp"
MSO_DIR = REPO / "tests" / "fixtures" / "mso"
ADDR_MAP_PATH = REPO / "data" / "minidsp_addr_map.json"
EXPECTED_PATH = REPO / "tests" / "fixtures" / "expected.json"

FILES = {
    "A": "Flex HTx-settings-2.xml",
    "B": "Flex HTx-settings-2-extradbbumpright.xml",
    "C": "channel_and_bm.xml",
}
ALIASES = sorted(FILES)

#: Slots whose ``bypass`` value cannot mean anything but applied/bypassed (docs §7).
BYPASS_PROOF_SLOTS = [
    ("A", "PEQ_7_1", True),
    ("A", "PEQ_7_3", True),
    ("A", "PEQ_8_1", True),
    ("A", "BM_BPF_1_1", True),
    ("A", "BM_BPF_1_5", True),
    ("A", "PEQ_1_1", True),
    ("A", "PEQ_1_4", False),
    ("A", "BPF_1_1", False),
    ("C", "PEQ_1_4", False),
    ("C", "BM_BPF_3_5", False),
]


# ---------------------------------------------------------------------------------
# fixtures and little helpers
# ---------------------------------------------------------------------------------


@pytest.fixture(scope="session")
def addr_map() -> dict[str, Any]:
    return json.loads(ADDR_MAP_PATH.read_text(encoding="utf-8"))


@pytest.fixture(scope="session")
def expected() -> dict[str, Any]:
    return json.loads(EXPECTED_PATH.read_text(encoding="utf-8"))


@pytest.fixture(scope="session")
def configs() -> dict[str, DeviceConfig]:
    """All three presets, parsed once for the whole session (parse is not the slow part)."""
    return {alias: parse(FIXTURE_DIR / name) for alias, name in FILES.items()}


@pytest.fixture(scope="session")
def sources() -> dict[str, str]:
    return {
        alias: (FIXTURE_DIR / name).read_text(encoding="utf-8") for alias, name in FILES.items()
    }


@pytest.fixture
def config_a() -> DeviceConfig:
    """A fresh parse for the tests that mutate the model."""
    return parse(FIXTURE_DIR / FILES["A"])


def parse_bytes(raw: bytes) -> DeviceConfig:
    return loads(raw, source="<bytes>")


def patched(source: str, old: str, new: str) -> str:
    """One deliberate edit to a preset, for the error and write-back tests."""
    assert source.count(old) >= 1, f"the fixture does not contain {old!r}"
    return source.replace(old, new, 1)


def parse_text(text: str, **kwargs: Any) -> DeviceConfig:
    return loads(text, source="<test>", **kwargs)


def mso_sections(which: int) -> list[list[float]]:
    """MSO's exported biquads as ``[[b0, b1, b2, a1, a2], ...]`` in file order."""
    text = (MSO_DIR / f"Sub Channel {which}.txt").read_text(encoding="utf-8")
    values = [float(tok.split("=")[1]) for tok in text.replace(",", " ").split() if "=" in tok]
    return [values[i : i + 5] for i in range(0, len(values), 5)]


def differ(a: str, b: str) -> list[tuple[str, str]]:
    """The lines two files disagree on, as (left, right) pairs."""
    return [(x, y) for x, y in zip(a.splitlines(), b.splitlines(), strict=True) if x != y]


# ---------------------------------------------------------------------------------
# 1. the word codecs
# ---------------------------------------------------------------------------------


class TestWordCodecs:
    def test_float32_anchors_from_the_docs(self) -> None:
        assert f32hex(1.0) == "3f800000"
        assert f32hex(-10.0) == "c1200000"
        assert f32hex(1.2) == "3f99999a"
        assert f32hex(0.4) == "3ecccccd"
        assert hexf32("3f99999a") == pytest.approx(1.2, abs=1e-6)

    def test_every_word_of_the_whole_corpus_round_trips(self, configs: dict) -> None:
        words = 0
        for config in configs.values():
            for entry in config.raw.values():
                for word in entry.hex_words:
                    assert f32hex(hexf32(word)) == word
                    words += 1
        assert words == WORD_COUNT * 3

    def test_integer_families_are_not_read_as_floats(self, configs: dict) -> None:
        """``00000002`` is 2, not the denormal 2.8e-45 - the status words decide that."""
        status = configs["A"].entry("DGain_1_0_status")
        assert status.int_value == 2
        assert hexu32("00000002") == 2
        assert hexf32("00000002") < 1e-40

    def test_unparseable_hex_words_are_refused(self) -> None:
        for bad in ("3eccccd", "zxcvbnmq", "", " 3ec", "0x3ecccccd"):
            with pytest.raises(HexWordError):
                hexf32(bad, where="DGain_1_0")
            with pytest.raises(HexWordError):
                hexu32(bad)

    def test_integer_words_must_fit_one_word(self) -> None:
        assert u32hex(576) == "00000240"
        with pytest.raises(HexWordError):
            u32hex(-1)
        with pytest.raises(HexWordError):
            u32hex(2**32)

    def test_delays_travel_as_whole_samples_at_48k(self, configs: dict) -> None:
        """Every delay word is ``round(dec_ms * 48)`` and prints back to 2 dp (docs §3)."""
        for alias in ALIASES:
            for channel in configs[alias].channels:
                entry = configs[alias].entry(f"Delay_{channel.number}_0")
                ms = float(entry.dec_text)
                assert channel.delay_samples == ms_to_samples(ms), entry.name
                assert channel.delay_ms == samples_to_ms(channel.delay_samples)

    def test_delay_codec_anchors(self) -> None:
        assert ms_to_samples(12.0) == 576
        assert ms_to_samples(12.3) == 590
        assert ms_to_samples(11.35) == 545
        assert samples_to_ms(576) == 12.0
        assert samples_to_ms(590) == 12.29  # 12.2917 ms printed to the file's 2 dp


# ---------------------------------------------------------------------------------
# 2. the family table and the word space
# ---------------------------------------------------------------------------------


class TestAddressMap:
    def test_embedded_table_is_the_committed_addr_map(self, addr_map: dict[str, Any]) -> None:
        """The package carries the map so it needs no data file - and must not drift."""
        assert len(FAMILIES) == len(addr_map["families"]) == 29
        by_pattern = {f["pattern"]: f for f in addr_map["families"]}
        for family in FAMILIES:
            row = by_pattern[family.pattern]
            row_encoding = "float32_be" if row["encoding"].startswith("float32_be") else "uint32_be"
            assert family.element == row["element"], family.pattern
            assert family.words == row["words_per_entry"], family.pattern
            assert family.encoding == row_encoding, family.pattern
            assert family.write_policy == row["write_policy"], family.pattern
            assert family.base_addr == row["addr"]["base_addr"], family.pattern
            assert family.strides == tuple(row["addr"]["strides"]), family.pattern
            assert family.base_indices == tuple(row["addr"]["base_indices"]), family.pattern
            assert family.index_values == tuple(
                tuple(values) for values in row["index_values"].values()
            ), family.pattern

    def test_every_documented_address_is_derived_from_its_name(self, configs: dict) -> None:
        """The formula half of the map, re-proved on real elements rather than on itself."""
        checked = 0
        for entry in configs["A"].raw.values():
            family, indexes = find_family(entry.name)  # type: ignore[misc]
            assert family is not None and indexes is not None, entry.name
            assert family.allows(indexes), entry.name
            assert family.address(indexes) == entry.addr, entry.name
            checked += 1
        assert checked == ELEMENT_COUNT

    def test_find_family_refuses_names_outside_the_map(self) -> None:
        assert find_family("NotAthing_1") is None
        assert find_family("DGain_1_0") is not None
        # the more specific pattern wins, in document order
        assert find_family("BM_DGain_4_status")[0].pattern == "BM_DGain_N_status"  # type: ignore[index]
        assert find_family("Meter_3_1")[0].pattern == "Meter_N_N"  # type: ignore[index]
        assert find_family("Meter_In_3")[0].pattern == "Meter_In_N"  # type: ignore[index]

    def test_elements_tile_the_word_space_in_every_preset(self, configs: dict) -> None:
        for alias, config in configs.items():
            claimed: dict[int, str] = {}
            for entry in config.raw.values():
                words = 1 if entry.tag == "item" else len(entry.hex_words)
                for offset in range(words):
                    claimed.setdefault(entry.addr + offset, entry.name)
            assert len(config.raw) == ELEMENT_COUNT, alias
            assert config.word_count == WORD_COUNT, alias
            assert set(claimed) == set(range(WORD_COUNT)), alias

    def test_output_block_geometry_is_what_the_docs_draw(self, configs: dict) -> None:
        for channel in configs["A"].channels:
            base = 824 + 104 * (channel.number - 1)
            assert configs["A"].entry(f"DGain_{channel.number}_0_status").addr == base
            assert configs["A"].entry(f"Delay_{channel.number}_0").addr == base + 9
            assert configs["A"].entry(f"PEQ_{channel.number}_1").addr == base + 14
            assert configs["A"].entry(f"BPF_{channel.number}_5").addr == base + 84
            assert channel.peq[0].addr == base + 14
            assert channel.peq[-1].addr == base + 59


# ---------------------------------------------------------------------------------
# 3. the round trip
# ---------------------------------------------------------------------------------


class TestRoundTrip:
    @pytest.mark.parametrize("alias", ALIASES)
    def test_an_unmodified_file_round_trips_byte_for_byte(self, alias: str) -> None:
        path = FIXTURE_DIR / FILES[alias]
        config = parse(path)
        assert config.serialize() == path.read_bytes(), alias
        assert dumps(config) == path.read_bytes(), alias

    @pytest.mark.parametrize("alias", ALIASES)
    def test_a_parsed_file_reparses_to_the_same_model(self, alias: str, configs: dict) -> None:
        again = parse_bytes(configs[alias].serialize())
        assert again.channels[3].gain_db == configs[alias].channels[3].gain_db
        assert again.serialize() == configs[alias].serialize()
        assert again.timestamp == configs[alias].timestamp

    @pytest.mark.parametrize("alias", ALIASES)
    def test_the_file_has_no_trailing_newline_and_keeps_it(self, alias: str) -> None:
        raw = (FIXTURE_DIR / FILES[alias]).read_bytes()
        assert not raw.endswith(b"\n")
        assert raw.endswith(b"</setting>")

    @pytest.mark.parametrize("alias", ALIASES)
    def test_every_element_is_kept_verbatim_in_document_order(
        self, alias: str, configs: dict
    ) -> None:
        config = configs[alias]
        assert all(entry.verbatim is not None for entry in config.raw.values())
        items = [entry.addr for entry in config.raw.values() if entry.tag == "item"]
        filters = [entry.addr for entry in config.raw.values() if entry.tag == "filter"]
        assert items == sorted(items)
        assert filters == sorted(filters)

    def test_prologue_and_epilogue_are_kept_too(self, configs: dict) -> None:
        document = configs["A"].document
        assert document.header.startswith(b'<?xml version="1.0"?>\n<setting version=')
        assert document.tail == b"\n</setting>"
        assert document.root_tag == "setting"


# ---------------------------------------------------------------------------------
# 4. prologue, labels and the scalars the owner's notes record
# ---------------------------------------------------------------------------------


class TestPrologueAndLabels:
    @pytest.mark.parametrize("alias", ALIASES)
    def test_root_attributes_and_prologue_scalars(
        self, alias: str, configs: dict, expected: dict
    ) -> None:
        config = configs[alias]
        device = expected["device"]
        assert config.settings_version == device["settings_version"]
        assert config.settings_defn == device["settings_defn"]
        assert config.dspversion == device["dspversion"]
        assert config.timestamp > 0
        assert config.sample_rate_hz == device["samplerate_hz"]

    def test_lastsaved_reads_as_the_documented_utc_dates(self, configs: dict) -> None:
        assert configs["A"].lastsaved_utc.strftime("%Y-%m-%d") == "2024-06-14"
        assert configs["B"].lastsaved_utc.strftime("%Y-%m-%d") == "2024-06-14"
        assert configs["C"].lastsaved_utc.strftime("%Y-%m-%d") == "2024-06-08"

    def test_labels_are_the_channel_names_the_ui_shows(self, configs: dict, expected: dict) -> None:
        for name, row in expected["channels"].items():
            label = configs["A"].output_labels[row["output"] - 1]
            assert label == row["label"], name
        assert configs["A"].input_labels == (
            "L-Front",
            "R-Front",
            "LFE",
            "Center",
            "L-Surround",
            "R-Surround",
            "L-Back",
            "R-Back",
        )
        assert configs["A"].input_label(3) == "LFE"
        assert configs["A"].output_label(7) == "SubFront"

    def test_the_earlier_preset_still_carries_the_factory_labels(self, configs: dict) -> None:
        assert configs["C"].output_labels[0] == "Output 1"
        assert configs["C"].channel(1).output_label == "Output 1"

    def test_output_gains_are_the_documented_spl_and_mso_trims(
        self, configs: dict, expected: dict
    ) -> None:
        spl = expected["expected"]["spl"]["gains_db"]
        mso = expected["expected"]["mso"]["device_dgain_db"]
        by_output = {row["output"]: name for name, row in expected["channels"].items()}
        for output, name in by_output.items():
            want = mso[name] if name in mso else spl[name]
            assert configs["A"].channel(output).gain_db == pytest.approx(want, abs=1e-6)
        assert all(channel.gain_db == 0.0 for channel in configs["C"].channels), (
            "the pre-calibration preset has no trims"
        )

    def test_the_right_satellite_is_one_db_louder_in_preset_b(self, configs: dict) -> None:
        assert configs["B"].channel(2).gain_db - configs["A"].channel(2).gain_db == pytest.approx(
            1.0, abs=1e-6
        )

    def test_gains_sit_on_the_tenth_of_a_db_step(self, configs: dict) -> None:
        for config in configs.values():
            for channel in config.channels:
                assert round(channel.gain_db * 10) == pytest.approx(channel.gain_db * 10)

    def test_bass_management_gain_is_minus_ten_on_every_used_output(
        self, configs: dict, expected: dict
    ) -> None:
        unused = expected["device"]["unused_outputs"]
        for config in configs.values():
            for channel in config.channels:
                if channel.number in unused:
                    assert channel.bm_gain_db == 0.0, channel.number
                else:
                    assert channel.bm_gain_db == pytest.approx(-10.0, abs=1e-6), channel.number
                assert channel.bm_gain_status == 2

    def test_delays_match_the_owner_s_time_alignment_notes(
        self, configs: dict, expected: dict
    ) -> None:
        delays = expected["expected"]["time_alignment"]["delays_ms"]
        rate = expected["device"]["samplerate_hz"]
        for name, row in expected["channels"].items():
            if row["role"] not in {"satellite", "sub"}:
                continue
            want_samples = round(delays[name] * rate / 1000.0)
            assert configs["A"].channel(row["output"]).delay_samples == want_samples, name
        assert all(channel.delay_samples == 0 for channel in configs["C"].channels)

    def test_status_words_stay_in_the_observed_vocabulary(self, configs: dict) -> None:
        for config in configs.values():
            assert {channel.gain_status for channel in config.channels} == {2}
            assert {channel.compressor.status for channel in config.channels} == {3}

    def test_compressor_blocks_are_factory_defaults(self, configs: dict) -> None:
        for config in configs.values():
            for channel in config.channels:
                compressor = channel.compressor
                assert compressor.at_factory_defaults, channel.number
                assert compressor.threshold_dbfs == -30.0
                assert compressor.makeup_gain_db == 0.0
                assert compressor.ratio == 4.0
                assert compressor.knee_db == 20.0
                assert compressor.attack_ms == 40.0
                assert compressor.release_ms == 100.0

    def test_meters_are_zero_and_matrices_are_quiet(self, configs: dict) -> None:
        for config in configs.values():
            assert config.meters.all_zero
            assert config.output_mixer.cells_are_quiet
            assert config.bass_management.mixer.cells_are_quiet
            assert all(channel.meters == (0.0, 0.0, 0.0) for channel in config.channels)
            assert all(channel.polarity == 0.0 for channel in config.channels)

    def test_matrix_shapes_and_index_conventions(self, configs: dict) -> None:
        bm = configs["A"].bass_management.mixer
        out = configs["A"].output_mixer
        assert bm.shape == (9, 8)
        assert bm.first_index == 1
        assert bm.row(1).statuses[0] == 2  # BM_Mixer_1_1_status, the odd flag
        assert out.shape == (8, 8)
        assert out.first_index == 0
        assert out.row(0).statuses[0] == 2
        assert out.cell(0, 0) == 0.0
        assert [row.index for row in out.rows] == list(range(8))


# ---------------------------------------------------------------------------------
# 5. the filter slots
# ---------------------------------------------------------------------------------


class TestFilterSlots:
    def test_slot_census(self, configs: dict) -> None:
        for config in configs.values():
            assert len(config.filter_slots()) == 114
            assert config.filter_slots() == tuple(
                sorted(config.filter_slots(), key=lambda slot: slot.addr)
            )
            for channel in config.channels:
                assert len(channel.peq) == 10
                assert [slot.slot for slot in channel.peq] == list(range(1, 11))
                assert sorted(channel.crossovers.slots) == [1, 5]
                assert sorted(channel.bm_crossovers.slots) == [1, 5]

    @pytest.mark.parametrize("alias,name,applied", BYPASS_PROOF_SLOTS)
    def test_bypass_zero_means_applied(
        self, alias: str, name: str, applied: bool, configs: dict
    ) -> None:
        """The inverted polarity, on the slots that force the reading (docs §7)."""
        slot = configs[alias].slot(name)
        assert slot.applied is applied, (alias, name)

    def test_the_mso_sections_are_the_sub_correction_and_are_applied(
        self, configs: dict, expected: dict
    ) -> None:
        """Six ``adv`` slots, and their words are bit-for-bit MSO's export (docs §6.2)."""
        adv = [slot for slot in configs["A"].filter_slots() if slot.filter_type == "adv"]
        assert len(adv) == 6
        assert all(slot.applied and not slot.metadata_is_authoritative for slot in adv)
        for which, prefix in ((1, "PEQ_7"), (2, "PEQ_8")):
            for index, section in enumerate(mso_sections(which), start=1):
                entry = configs["A"].entry(f"{prefix}_{index}")
                assert list(entry.hex_words) == [f32hex(value) for value in section]
        assert {channel.number for channel in configs["A"].channels if channel.active_peq} == {7, 8}
        for number in (7, 8):
            label = expected["channels"]["SubFront" if number == 7 else "SubBack"]["label"]
            assert configs["A"].channel(number).output_label == label
            assert len(configs["A"].channel(number).active_peq) == 3

    def test_no_peq_is_live_on_the_satellites(self, configs: dict) -> None:
        """The owner's notes: the satellites have no PEQ. Only true with 0 = applied."""
        for number in (1, 2, 4, 5, 6):
            assert configs["A"].channel(number).active_peq == ()

    def test_the_leftover_cut_is_parked_behind_bypass(self, configs: dict) -> None:
        """A real -8.5 dB cut at 158 Hz that somebody switched off - and left in place."""
        for alias in ("A", "C"):
            slot = configs[alias].slot("PEQ_1_4")
            assert (slot.filter_type, slot.freq_hz, slot.q, slot.boost_db) == (
                "PK",
                158.0,
                0.7,
                -8.5,
            )
            assert slot.applied is False
            assert not slot.is_pass_through
        assert configs["A"].slot("PEQ_1_6").boost_db == pytest.approx(0.1)
        assert configs["A"].slot("PEQ_1_6").freq_hz == 690.0

    def test_empty_slots_are_applied_pass_throughs_on_the_factory_ladder(
        self, configs: dict
    ) -> None:
        empties = [
            slot
            for channel in configs["A"].channels
            for slot in channel.peq
            if slot.is_pass_through
        ]
        assert len(empties) >= 70
        assert all(slot.applied for slot in empties)
        ladder = {
            index: {slot.freq_hz for slot in empties if slot.slot == index}
            for index in range(1, 11)
        }
        assert ladder == {index: {20.0 * 2 ** (index - 1)} for index in range(1, 11)}

    def test_satellite_crossovers_are_the_documented_lr4_pair(
        self, configs: dict, expected: dict
    ) -> None:
        plan = expected["expected"]["crossover"]
        satellites = [
            row["output"] for row in expected["channels"].values() if row["role"] == "satellite"
        ]
        for alias in ("A", "B"):
            for output in satellites:
                pair = configs[alias].channel(output).bm_crossovers
                assert pair.low.filter_type == plan["device_lp_type"], (alias, output)
                assert pair.high.filter_type == plan["device_hp_type"], (alias, output)
                assert pair.low.freq_hz == pair.high.freq_hz == plan["satellites_hz"]
                assert [slot.applied for slot in pair.ordered] == [True, True]
        # the earlier preset still had the centre at the pre-MSO corner
        centre = expected["channels"]["C"]["output"]
        pair = configs["C"].channel(centre).bm_crossovers
        assert pair.low.freq_hz == pair.high.freq_hz == plan["pre_mso_c_hz"]

    def test_the_unused_output_does_not_have_a_complete_crossover_pair(
        self, configs: dict, expected: dict
    ) -> None:
        for alias, config in configs.items():
            for output in expected["device"]["unused_outputs"]:
                pair = config.channel(output).bm_crossovers
                assert not pair.high.applied, (alias, output)
                assert len(pair.applied) < 2

    def test_the_per_output_bpf_pair_is_bypassed_everywhere(self, configs: dict) -> None:
        """100 Hz band-limiting a full-range satellite would be audible; it is off."""
        for config in configs.values():
            for channel in config.channels:
                assert channel.crossovers.applied == ()
                assert channel.crossovers.is_untouched is False

    def test_the_template_pair_is_untouched_in_every_preset(self, configs: dict) -> None:
        for config in configs.values():
            template = config.bass_management.template
            # the factory pair the crossover editor copies from: real filters, never
            # applied - which is exactly why "bypassed" is not "empty" (docs §7)
            assert sorted(template.slots) == [1, 5]
            assert template.applied == ()
            assert not template.is_untouched
            assert template.low.filter_type.startswith("LR")

    def test_fourth_order_slots_fill_two_sections_and_pad_the_rest(self, configs: dict) -> None:
        cascades = [slot for slot in configs["A"].filter_slots() if len(slot.sections) == 4]
        assert len(cascades) == 34
        for slot in cascades:
            assert slot.word_count == 20
            assert len(slot.active_sections) == 2
            assert all(section.is_identity for section in slot.sections[2:])
            assert slot.coefficients[:5] == slot.active_sections[0].words

    def test_linkwitz_riley_sections_are_identical_and_butterworth_sections_are_not(
        self, configs: dict
    ) -> None:
        lr = configs["A"].slot("BM_BPF_1_1")
        bw = configs["A"].slot("BM_BPF_3_1")
        assert lr.active_sections[0] == lr.active_sections[1]
        assert bw.active_sections[0] != bw.active_sections[1]

    def test_the_denominator_is_stored_negated(self, configs: dict) -> None:
        """Read straight, a 100 Hz LR4 has poles outside the unit circle (docs §6.2)."""
        section = configs["A"].slot("BM_BPF_1_1").sections[0]
        assert section.denominator == (1.0, -section.na1, -section.na2)
        assert section.numerator == (section.b0, section.b1, section.b2)
        negated = np.roots([1.0, *section.denominator[1:]])
        naive = np.roots([1.0, section.na1, section.na2])
        assert max(abs(negated)) < 1.0
        assert max(abs(naive)) > 1.0

    def test_biquad_rejects_a_wrong_length(self) -> None:
        with pytest.raises(MalformedSettingsError):
            Biquad.from_words([1.0, 0.0, 0.0, 0.0], where="PEQ_1_1")
        identity = Biquad.from_words(list(IDENTITY_SECTION))
        assert identity.is_identity
        assert identity.words == IDENTITY_SECTION
        assert Biquad(1.0, 0.0, 0.0, -0.0, 0.0).is_identity, "signed zero is still zero"

    def test_slot_lookup_and_errors(self, configs: dict) -> None:
        assert configs["A"].slot("PEQ_1_1").addr == 838
        with pytest.raises(SettingsXmlError):
            configs["A"].slot("PEQ_1_11")
        with pytest.raises(SettingsXmlError):
            configs["A"].channel(9)
        with pytest.raises(SettingsXmlError):
            configs["A"].channel(0)  # no negative-index wrap-around
        with pytest.raises(SettingsXmlError):
            configs["A"].entry("no_such_word")


# ---------------------------------------------------------------------------------
# 6. the raw map: what the model does not interpret survives anyway
# ---------------------------------------------------------------------------------


class TestRawMap:
    def test_every_element_is_in_the_map_with_its_text(self, configs: dict) -> None:
        raw = configs["A"].raw
        assert len(raw) == ELEMENT_COUNT
        assert configs["A"].element_count == ELEMENT_COUNT
        for name, entry in raw.items():
            assert entry.name == name
            assert entry.hex_text and entry.dec_text
            assert entry.render() == entry.verbatim
            assert entry.line > 0 and entry.family and entry.indexes

    def test_signed_zero_words_survive_as_text_but_compare_as_values(self, configs: dict) -> None:
        """The 26 negative zeros: ``hex`` text keeps the sign, value comparison ignores it."""
        a = configs["A"].entry("BM_BPF_3_1")
        b = configs["B"].entry("BM_BPF_3_1")
        assert "80000000" in a.hex_text
        assert "80000000" not in b.hex_text
        assert a.float_values == b.float_values

    def test_fields_the_model_does_not_model_keep_their_text(self, configs: dict) -> None:
        assert configs["A"].entry("Meter_In_1").hex_text == "00000000"
        assert configs["A"].entry("BM_Mixer_1_1_status").dec_text == "2"
        assert configs["A"].entry("Out_Mixer_0_0").hex_words == ("00000000",)
        assert configs["A"].entry("DGain_1_0").float_values[0] == pytest.approx(0.4, abs=1e-6)

    def test_raw_entry_child_access(self, configs: dict) -> None:
        slot = configs["A"].entry("PEQ_1_4")
        assert slot.child("type") == "PK"
        assert slot.child_or("bypass", "1") == "1"
        assert slot.child_or("nope", "fallback") == "fallback"
        assert slot.dec_words and len(slot.dec_words) == len(slot.hex_words)
        with pytest.raises(MalformedSettingsError):
            slot.child("nope")
        with pytest.raises(MalformedSettingsError):
            _ = configs["A"].entry("BM_BPF_1_1").int_value  # twenty words, not one

    def test_raw_entry_set_value_marks_it_dirty(self, config_a: DeviceConfig) -> None:
        entry = config_a.entry("DGain_1_0")
        assert isinstance(entry, RawEntry)
        entry.set_value(dec_text="1.0")
        assert entry.dec_text == "1.0" and entry.is_dirty and entry.verbatim is None

    def test_hex_words_may_be_upper_case(self, configs: dict, sources: dict) -> None:
        assert hexf32("3ECCCCCD") == hexf32("3ecccccd")
        upper = patched(sources["A"], "<hex>3ecccccd</hex>", "<hex>3ECCCCCD</hex>")
        assert parse_text(upper).channel(1).gain_db == pytest.approx(0.4, abs=1e-6)


# ---------------------------------------------------------------------------------
# 7. changing one value: the rest of the file must not move
# ---------------------------------------------------------------------------------


class TestWriteBack:
    def test_an_untouched_config_is_not_dirty(self, config_a: DeviceConfig) -> None:
        assert config_a.dirty_elements == ()

    def test_bumping_one_gain_reproduces_preset_b_apart_from_the_documented_noise(
        self, config_a: DeviceConfig, sources: dict
    ) -> None:
        config_a.set_gain_db(2, 2.2)
        assert config_a.dirty_elements == ("DGain_2_0",)
        assert config_a.channel(2).gain_db == pytest.approx(2.2, abs=1e-6)
        rows = differ(config_a.serialize().decode("utf-8"), sources["B"])
        assert len(rows) == 5, rows  # two timestamps + three signed-zero coefficient lines
        for left, _ in rows:
            assert "timestamp" in left or "lastsaved" in left or "80000000" in left, left

    def test_a_modified_element_is_re_rendered_in_the_canonical_layout(
        self, config_a: DeviceConfig
    ) -> None:
        config_a.set_gain_db(1, 0.5)
        text = config_a.serialize().decode("utf-8")
        assert (
            '\n  <item name="DGain_1_0" addr="826">\n    <dec>0.5</dec>\n'
            "    <hex>3f000000</hex>\n  </item>" in text
        )

    def test_set_delay_ms_writes_samples_in_hex_and_milliseconds_in_dec(
        self, config_a: DeviceConfig
    ) -> None:
        config_a.set_delay_ms(1, 5.5)
        entry = config_a.entry("Delay_1_0")
        assert entry.dec_text == "5.50"
        assert entry.hex_text == "00000108"  # 264 samples
        assert config_a.channel(1).delay_samples == 264
        assert config_a.channel(1).delay_ms == 5.5

    def test_refresh_lastsaved_stamps_only_that_element(self, config_a: DeviceConfig) -> None:
        before = config_a.lastsaved_ms
        config_a.refresh_lastsaved()
        assert config_a.lastsaved_ms > before
        assert config_a.dirty_elements == ()
        text = config_a.serialize().decode("utf-8")
        assert f"<lastsaved>{config_a.lastsaved_ms}</lastsaved>" in text
        assert "<timestamp>" in text

    def test_write_back_helpers_refuse_nonsense(self, config_a: DeviceConfig) -> None:
        with pytest.raises(SettingsXmlError):
            config_a.set_element_value("no_such_element", hex_text="00000000")
        with pytest.raises(MalformedSettingsError):
            config_a.entry("DGain_1_0").set_value()
        with pytest.raises(HexWordError):
            config_a.set_element_value("DGain_1_0", hex_text="nope")
        with pytest.raises(MalformedSettingsError):
            config_a.set_element_value("DGain_1_0", dec_text="not a number")

    def test_write_to_a_path_writes_the_same_bytes(
        self, config_a: DeviceConfig, tmp_path: Path
    ) -> None:
        target = config_a.write_to(tmp_path / "copy.xml")
        assert target.read_bytes() == (FIXTURE_DIR / FILES["A"]).read_bytes()

    def test_replacing_a_foreign_element_is_refused(self, config_a: DeviceConfig) -> None:
        document = SettingsDocument(source="<empty>", header=b"", tail=b"")
        with pytest.raises(SettingsXmlError):
            document.replace(config_a.entry("DGain_1_0"))


# ---------------------------------------------------------------------------------
# 8. typed errors
# ---------------------------------------------------------------------------------


class TestTypedErrors:
    def test_unknown_filter_type_names_the_slot(self, sources: dict) -> None:
        text = patched(
            sources["A"],
            "<boost>-8.5</boost>\n    <type>PK</type>",
            "<boost>-8.5</boost>\n    <type>BERRY</type>",
        )
        with pytest.raises(UnknownFilterTypeError) as caught:
            parse_text(text)
        assert caught.value.filter_type == "BERRY"
        assert caught.value.slot == "PEQ_1_4"
        # ... and an explicit extension of the vocabulary accepts it
        tolerant = parse_text(text, extra_filter_types=("BERRY",))
        assert tolerant.slot("PEQ_1_4").filter_type == "BERRY"

    def test_unparseable_hex_is_a_hex_error(self, sources: dict) -> None:
        for bad in ("<hex>3eccccd</hex>", "<hex>zecccccd</hex>", "<hex></hex><junk/>"):
            with pytest.raises((HexWordError, MalformedSettingsError)):
                parse_text(patched(sources["A"], "<hex>3ecccccd</hex>", bad))

    def test_dec_and_hex_must_agree_on_the_number_of_words(self, sources: dict) -> None:
        with pytest.raises(MalformedSettingsError):
            parse_text(patched(sources["A"], "<dec>0.4</dec>", "<dec>0.4,0.4</dec>"))
        text = patched(sources["A"], "<hex>3f7c3d8f,bff9ec58", "<hex>3f7c3d8f")
        with pytest.raises(MalformedSettingsError):
            parse_text(text)

    def test_a_slot_with_the_wrong_word_count_is_refused(self, sources: dict) -> None:
        short = patched(
            sources["A"],
            "<hex>3f7c3d8f,bff9ec58,3f77b680,3ff9ec58,bf73f40f</hex>",
            "<hex>3f7c3d8f,bff9ec58,3f77b680,3ff9ec58</hex>",
        )
        with pytest.raises(MalformedSettingsError):
            parse_text(short)

    def test_an_address_that_disagrees_with_its_name_is_an_address_map_error(
        self, sources: dict
    ) -> None:
        text = patched(
            sources["A"], '<item name="DGain_1_0" addr="826">', '<item name="DGain_1_0" addr="900">'
        )
        with pytest.raises(AddressMapError, match="826"):
            parse_text(text)

    def test_a_name_outside_the_map_is_an_address_map_error(self, sources: dict) -> None:
        text = patched(
            sources["A"], '<item name="Meter_1_0" addr="834">', '<item name="Meter_X_0" addr="834">'
        )
        with pytest.raises(AddressMapError, match="Meter_X_0"):
            parse_text(text)

    def test_an_index_outside_the_map_is_an_address_map_error(self, sources: dict) -> None:
        text = patched(
            sources["A"],
            '<filter name="BM_BPF_1_1" addr="272">',
            '<filter name="BM_BPF_1_2" addr="277">',
        )
        with pytest.raises(AddressMapError, match="BM_BPF_1_2"):
            parse_text(text)

    def test_an_item_where_a_filter_belongs_is_refused(self, sources: dict) -> None:
        text = patched(
            sources["A"], '<item name="Meter_1_0" addr="834">', '<item name="PEQ_1_1" addr="838">'
        )
        with pytest.raises(AddressMapError, match="must be a <filter>"):
            parse_text(text)

    def test_addresses_must_be_digits(self, sources: dict) -> None:
        text = patched(
            sources["A"], '<item name="DGain_1_0" addr="826">', '<item name="DGain_1_0" addr="x">'
        )
        with pytest.raises(MalformedSettingsError):
            parse_text(text)

    def test_attributes_must_be_there(self, sources: dict) -> None:
        text = patched(
            sources["A"], '<item name="DGain_1_0" addr="826">', '<item name="DGain_1_0">'
        )
        with pytest.raises(MalformedSettingsError):
            parse_text(text)

    def test_repeated_elements_are_refused(self, sources: dict) -> None:
        block = '  <item name="DGain_1_0" addr="826">\n    <dec>0.4</dec>\n    <hex>3ecccccd</hex>\n  </item>\n'
        text = sources["A"].replace(block, block + block, 1)
        assert text != sources["A"]
        with pytest.raises(AddressMapError, match="appears twice"):
            parse_text(text)

    def test_a_missing_element_is_refused(self, sources: dict) -> None:
        block = '  <item name="DGain_1_0" addr="826">\n    <dec>0.4</dec>\n    <hex>3ecccccd</hex>\n  </item>\n'
        assert block in sources["A"]
        with pytest.raises(AddressMapError, match="690 elements"):
            parse_text(sources["A"].replace(block, "", 1))

    def test_malformed_xml_is_reported_with_its_position(self, sources: dict) -> None:
        with pytest.raises(MalformedSettingsError, match="not well-formed"):
            parse_text(sources["A"].replace("</setting>", ""))

    def test_a_different_root_is_refused(self, sources: dict) -> None:
        text = (
            sources["A"].replace("<setting ", "<settings ", 1).replace("</setting>", "</settings>")
        )
        with pytest.raises(MalformedSettingsError, match="expected a <setting> root"):
            parse_text(text)

    def test_an_empty_document_is_refused(self) -> None:
        with pytest.raises(AddressMapError):
            parse_text('<setting version="1.1.17" defn="2.0"/>')

    def test_nesting_too_deep_is_refused(self, sources: dict) -> None:
        text = patched(sources["A"], "<hex>3ecccccd</hex>", "<hex><b>3ecccccd</b></hex>")
        with pytest.raises(MalformedSettingsError, match="too deep"):
            parse_text(text)

    def test_an_unexpected_top_level_element_is_refused(self, sources: dict) -> None:
        text = sources["A"].replace("<dspversion>", "<mystery/>\n  <dspversion>", 1)
        with pytest.raises(MalformedSettingsError, match="unexpected <mystery>"):
            parse_text(text)

    def test_entity_declarations_are_refused(self, sources: dict) -> None:
        text = sources["A"].replace(
            '<setting version="1.1.17" defn="2.0">',
            '<!DOCTYPE setting [<!ENTITY x "y">]><setting version="1.1.17" defn="2.0">',
            1,
        )
        with pytest.raises(MalformedSettingsError, match="entity"):
            parse_text(text)

    def test_missing_and_extra_value_children_are_refused(self, sources: dict) -> None:
        with pytest.raises(MalformedSettingsError, match="wrong value children"):
            parse_text(patched(sources["A"], "    <dec>0.4</dec>\n", ""))
        with pytest.raises(MalformedSettingsError, match="wrong value children"):
            parse_text(
                patched(sources["A"], "<hex>3ecccccd</hex>", "<hex>3ecccccd</hex><why>?</why>")
            )

    def test_a_missing_bypass_means_not_applied(self, sources: dict) -> None:
        """ADR decision 5: absent <bypass> is the safe reading, not an error."""
        text = patched(sources["A"], "    <bypass>1</bypass>\n", "")
        config = parse_text(text)
        assert config.slot("PEQ_1_4").applied is False
        assert config.slot("PEQ_1_4").bypass == 1

    def test_a_bypass_that_is_not_a_flag_is_refused(self, sources: dict) -> None:
        with pytest.raises(MalformedSettingsError, match="not 0 or 1"):
            parse_text(patched(sources["A"], "<bypass>1</bypass>", "<bypass>maybe</bypass>"))

    def test_metadata_that_is_not_a_number_is_refused(self, sources: dict) -> None:
        with pytest.raises(MalformedSettingsError, match="freq"):
            parse_text(patched(sources["A"], "<freq>158</freq>", "<freq>hundred</freq>"))

    def test_prologue_scalars_must_be_digits(self, sources: dict) -> None:
        with pytest.raises(MalformedSettingsError, match="timestamp"):
            parse_text(
                patched(
                    sources["A"], "<timestamp>3522065641</timestamp>", "<timestamp>soon</timestamp>"
                )
            )
        with pytest.raises(MalformedSettingsError, match="appears twice"):
            text = sources["A"].replace(
                "<timestamp>3522065641</timestamp>",
                "<timestamp>1</timestamp>\n  <timestamp>3522065641</timestamp>",
                1,
            )
            parse_text(text)

    def test_labels_are_checked(self, sources: dict) -> None:
        with pytest.raises(MalformedSettingsError, match="text attribute"):
            parse_text(
                patched(
                    sources["A"],
                    '<label name="Input1" text="L-Front" immutable="false"/>',
                    '<label name="Input1"/>',
                )
            )
        with pytest.raises(MalformedSettingsError, match="label Output3 is missing"):
            parse_text(patched(sources["A"], 'name="Output3"', 'name="OutputThirteen"'))
        with pytest.raises(MalformedSettingsError, match="label 'Input1' twice"):
            text = sources["A"].replace(
                '<label name="Input1" text="L-Front" immutable="false"/>',
                '<label name="Input1" text="L-Front" immutable="false"/>\n  <label name="Input1" text="again"/>',
                1,
            )
            parse_text(text)

    def test_the_link_must_be_there_and_empty(self, sources: dict) -> None:
        with pytest.raises(MalformedSettingsError, match="exactly one <link/>"):
            parse_text(sources["A"].replace("  <link/>\n", "", 1))
        with pytest.raises(MalformedSettingsError, match="is empty"):
            parse_text(patched(sources["A"], "<link/>", "<link>idea</link>"))

    def test_a_file_that_cannot_be_read_is_a_typed_error(self, tmp_path: Path) -> None:
        with pytest.raises(SettingsXmlError, match="cannot read"):
            parse(tmp_path / "not-here.xml")

    # ---------------------------------------------------------------------------------
    # 9. the model's surface
    # ---------------------------------------------------------------------------------

    def test_a_value_child_repeated_inside_one_element_is_refused(self, sources: dict) -> None:
        text = patched(sources["A"], "<dec>0.4</dec>", "<dec>0.4</dec>\n    <dec>0.4</dec>")
        with pytest.raises(MalformedSettingsError, match="appears twice inside"):
            parse_text(text)

    def test_an_item_word_that_is_not_exactly_one_word_is_refused(self, sources: dict) -> None:
        text = patched(sources["A"], "<hex>3ecccccd</hex>", "<hex>3ecccccd,3f800000</hex>")
        with pytest.raises(MalformedSettingsError, match="expected one word"):
            parse_text(text)

    def test_a_filter_whose_dec_and_hex_disagree_is_refused(self, sources: dict) -> None:
        text = patched(
            sources["A"],
            "<dec>0.9853143226242235,",
            "<dec>0.9853143226242235,1.0,",
        )
        with pytest.raises(MalformedSettingsError, match="holds 6 values"):
            parse_text(text)

    def test_a_missing_prologue_scalar_is_refused(self, sources: dict) -> None:
        with pytest.raises(MalformedSettingsError, match="<dspversion> missing"):
            parse_text(sources["A"].replace("  <dspversion>113</dspversion>\n", "", 1))

    def test_a_label_outside_the_input_and_output_names_is_refused(self, sources: dict) -> None:
        text = sources["A"].replace(
            "  <link/>", '  <label name="Output9" text="Extra"/>\n  <link/>', 1
        )
        with pytest.raises(AddressMapError, match="Output9"):
            parse_text(text)

    def test_the_root_attributes_are_required(self, sources: dict) -> None:
        with pytest.raises(MalformedSettingsError, match="defn"):
            parse_text(sources["A"].replace(' defn="2.0"', "", 1))


class TestModelSurface:
    def test_parse_accepts_a_path_or_a_string(self, configs: dict) -> None:
        from_str = parse(str(FIXTURE_DIR / FILES["A"]))
        assert from_str.channel(1).gain_db == configs["A"].channel(1).gain_db
        assert dumps(from_str) == dumps(configs["A"])

    def test_sample_rate_is_a_parameter_of_the_codec(self, config_a: DeviceConfig) -> None:
        assert config_a.channel(1).delay_samples == 576
        assert config_a.channel(1).delay_ms == 12.0
        assert samples_to_ms(576, 96_000) == 6.0

    def test_summary_names_every_channel_and_its_config(self, configs: dict) -> None:
        text = configs["A"].summary()
        assert "SubFront" in text and "Sat Left" in text
        assert "LRLPF_4@100" in text
        assert len(text.splitlines()) == 8 + 5
        assert "BWLPF_4@120" in configs["C"].summary()

    def test_empty_collections_behave(self) -> None:
        assert MeterBank().all_zero
        matrix = MixerMatrix(pattern_group="Out_Mixer", first_index=0)
        assert matrix.shape == (0, 0)
        assert matrix.values == ()
        with pytest.raises(SettingsXmlError):
            matrix.row(3)
        assert MixerRow(index=0, statuses=(), values=(), polarities=()).index == 0
        pair = FilterPair(family="BPF_N_N", output=1)
        assert pair.ordered == () and pair.applied == () and pair.is_untouched
        with pytest.raises(SettingsXmlError):
            _ = pair.low
        with pytest.raises(SettingsXmlError):
            pair.slot(4)

    def test_the_model_is_mutable_for_a_writer(self, config_a: DeviceConfig) -> None:
        """Slots are mutable on purpose: that is how a plan turns into a file (mini-yyl.4)."""
        pair = config_a.channel(1).bm_crossovers
        assert config_a.channel(1).crossover is pair
        for slot in pair.ordered:
            slot.bypass = 1
        assert pair.applied == ()
        assert "bypassed" in config_a.summary()

    def test_port_numbers_outside_the_device_are_refused(self, configs: dict) -> None:
        with pytest.raises(SettingsXmlError, match="no input 0"):
            configs["A"].input_label(0)
        with pytest.raises(SettingsXmlError, match="outputs 1..8"):
            configs["A"].output_label(9)

    def test_matrix_views_expose_rows_as_tuples(self, configs: dict) -> None:
        matrix = configs["A"].output_mixer
        assert len(matrix.statuses) == 8 and len(matrix.polarities) == 8
        assert matrix.statuses[0][0] == 2
        assert matrix.polarities == tuple((0.0,) * 8 for _ in range(8))

    def test_known_filter_types_are_the_documented_six(self) -> None:
        assert frozenset({"PK", "adv", "LRLPF_4", "LRHPF_4", "BWLPF_4", "BWHPF_4"}) == (
            KNOWN_FILTER_TYPES
        )
