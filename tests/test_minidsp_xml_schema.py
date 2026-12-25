"""The Flex HT settings-XML spike as assertions (``mini-yyl.1``).

This is the "scratch test" the spike's acceptance criterion asks for, plus the guards that
keep the spike honest afterwards:

* the float32 word codec reproduces the reference hex strings — for a sampled set of at
  least 50 values, and for the whole 4 272-word corpus;
* the address map is complete and regular (690 elements tiling 1 656 words, every family an
  affine function of its index digits), and ``data/minidsp_addr_map.json`` is what the
  fixtures still produce;
* the inverted ``<bypass>`` polarity holds for the slots that prove it, in every preset;
* the ``PK`` design formula and the LR4/BW4 section generators reproduce the device's
  coefficients (bit-for-bit for PK, within 0.01 dB of the ideal response for the cascades);
* every ``file.xml:LINE name`` citation in ``docs/minidsp-xml.md`` really names that element.

Everything here is data-driven: nothing restates a number that the fixtures already carry.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import numpy as np
import pytest
from scipy import signal

REPO = Path(__file__).resolve().parents[1]
FIXTURE_DIR = REPO / "tests" / "fixtures" / "minidsp"
ADDR_MAP_PATH = REPO / "data" / "minidsp_addr_map.json"
DOC_PATH = REPO / "docs" / "minidsp-xml.md"
SPIKE_SRC = REPO / "scripts" / "dev" / "minidsp_spike.py"
ADDRMAP_SRC = REPO / "scripts" / "dev" / "minidsp_addrmap.py"

FILES = {
    "A": "Flex HTx-settings-2.xml",
    "B": "Flex HTx-settings-2-extradbbumpright.xml",
    "C": "channel_and_bm.xml",
}

#: Slots whose ``bypass`` value cannot mean anything but "applied"/"bypassed"; see docs §7.
BYPASS_PROOF_SLOTS = [
    ("A", "PEQ_7_1", "0"),
    ("A", "PEQ_7_3", "0"),
    ("A", "PEQ_8_1", "0"),
    ("A", "BM_BPF_1_1", "0"),
    ("A", "BM_BPF_1_5", "0"),
    ("A", "PEQ_1_1", "0"),
    ("A", "PEQ_1_4", "1"),
    ("A", "BPF_1_1", "1"),
    ("C", "PEQ_1_4", "1"),
    ("C", "BM_BPF_3_5", "1"),
]


def _load(name: str, path: Path) -> ModuleType:
    """Import a module out of scripts/dev (scripts/ is not a package)."""
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


sp = _load("minidsp_spike_under_test", SPIKE_SRC)
am = _load("minidsp_addrmap_under_test", ADDRMAP_SRC)


@pytest.fixture(scope="session")
def addr_map() -> dict[str, Any]:
    return json.loads(ADDR_MAP_PATH.read_text(encoding="utf-8"))


@pytest.fixture(scope="session")
def spike_facts() -> dict[str, Any]:
    return sp.report(quiet=True)


@pytest.fixture(scope="session")
def corpus() -> dict[str, list[dict[str, Any]]]:
    return {alias: sp.read(alias) for alias in sorted(FILES)}


def family_of(name: str) -> str:
    return re.sub(r"\d+", "N", name)


def sample_pairs() -> list[tuple[str, str, str]]:
    """>= 50 (name, dec, hex) pairs, spread evenly over the whole corpus.

    Signed-zero words (``hex`` ``80000000`` printed as ``0``) are left out here because the
    encoder cannot reproduce them from ``dec`` by construction; they get their own test.
    """
    pairs = [p for p in sp.citation_pairs() if p[2] != "80000000"]
    step = max(1, len(pairs) // 64)
    return pairs[::step][:64] if len(pairs) >= 64 else pairs


# =================================================================================
# 1. the float32 word codec
# =================================================================================


class TestFloat32Codec:
    def test_encoder_anchors_from_the_ticket(self) -> None:
        assert sp.f32hex(1.0) == "3f800000"
        assert sp.f32hex(-10.0) == "c1200000"
        assert sp.f32hex(1.2) == "3f99999a"
        assert sp.f32hex(0.4) == "3ecccccd"
        assert sp.hexf32("3f800000") == 1.0
        assert sp.hexf32("bf7b4df5") < 0.0

    @pytest.mark.parametrize("name,dec,hexword", sample_pairs())
    def test_encoder_reproduces_a_sampled_reference_value(
        self, name: str, dec: str, hexword: str
    ) -> None:
        assert sp.f32hex(float(dec)) == hexword, f"{name}: dec={dec} hex={hexword}"

    def test_sample_is_big_enough_to_mean_something(self) -> None:
        assert len(sample_pairs()) >= 50

    def test_encoder_reproduces_the_whole_corpus_apart_from_signed_zero(self) -> None:
        offenders = []
        checked = 0
        for alias in sorted(FILES):
            for name, dec, hexword in sp.float32_pairs(alias):
                checked += 1
                if sp.f32hex(float(dec)) == hexword:
                    continue
                if hexword == "80000000" and float(dec) == 0.0:
                    continue  # negative zero: dec prints 0, hex keeps the sign
                offenders.append((alias, name, dec, hexword))
        assert checked >= 4000
        assert offenders == []

    def test_decoder_round_trips_every_word(self, corpus: dict) -> None:
        """Word text in -> value -> word text out is the identity, signed zeros included."""
        for alias in sorted(FILES):
            for entry in corpus[alias]:
                for word in entry["hex"]:
                    assert sp.f32hex(sp.hexf32(word)) == word

    def test_signed_zero_words_are_the_documented_exception(self) -> None:
        """``dec`` prints ``0`` where the word is negative zero; that is the whole of the
        encoder's residual, and it only ever happens in unused coefficient sections."""
        offenders = 0
        for alias in sorted(FILES):
            for name, dec, hexword in sp.float32_pairs(alias):
                if hexword == "80000000":
                    assert float(dec) == 0.0, (alias, name, dec)
                    offenders += 1
        assert offenders == 26

    def test_negative_zero_is_the_only_text_difference(self, corpus: dict) -> None:
        """A and B hold the same configuration in three pass-through sections but one writes
        ``80000000`` where the other writes ``00000000``: comparison must be on values."""
        a = sp.find("A", "BM_BPF_3_1")
        b = sp.find("B", "BM_BPF_3_1")
        assert a["hex"] != b["hex"]
        assert sp.decode_words(a["hex"]) == sp.decode_words(b["hex"])
        assert "80000000" in a["hex"] and "80000000" not in b["hex"]


# =================================================================================
# 2. the integer families
# =================================================================================


class TestIntegerFamilies:
    def test_delay_words_are_whole_samples_at_48k(self) -> None:
        for alias in sorted(FILES):
            delays = [e for e in sp.items_of(alias) if re.fullmatch(r"Delay_\d+_0", e["name"])]
            assert len(delays) == 8
            for entry in delays:
                ms = float(entry["dec"][0])
                assert sp.ms_to_samples(ms) == int(entry["hex"][0], 16), entry["name"]

    def test_the_ms_rounding_rule_has_no_ties(self) -> None:
        """At 0.01 ms granularity, ms * 48 is a multiple of 12/25, never a half-integer, so
        the round-to-nearest tie rule is unobservable and cannot bite."""
        for hundredths in range(0, 200_000):
            ms = hundredths / 100.0
            assert abs(ms * 48 - round(ms * 48)) != 0.5

    def test_status_words_stay_in_the_observed_vocabulary(self) -> None:
        seen: dict[str, set[str]] = {}
        for alias in sorted(FILES):
            for entry in sp.items_of(alias):
                if not entry["name"].endswith("_status"):
                    continue
                seen.setdefault(family_of(entry["name"]), set()).add(entry["dec"][0])
        assert {k: sorted(v) for k, v in sorted(seen.items())} == {
            "BM_DGain_N_status": ["2"],
            "BM_Mixer_N_N_status": ["1", "2"],
            "COMP_N_N_status": ["3"],
            "DGain_N_N_status": ["2"],
            "Out_Mixer_N_N_status": ["1", "2"],
        }

    def test_meters_are_zero_in_a_saved_file(self) -> None:
        for alias in sorted(FILES):
            meters = [e for e in sp.items_of(alias) if family_of(e["name"]).startswith("Meter")]
            assert len(meters) == 40 + 24
            assert all(set(e["dec"]) == {"0"} and set(e["hex"]) == {"00000000"} for e in meters)

    def test_float_lookalikes_are_not_decoded_as_floats(self) -> None:
        """A status word read as binary32 is a denormal; that is how you spot the int families."""
        assert sp.hexf32("00000002") < 1e-40
        assert sp.hexf32("00000240") < 1e-40  # Delay_1_0: 576 samples, not 8e-43


# =================================================================================
# 3. the address space
# =================================================================================


class TestAddressSpace:
    def test_elements_tile_the_word_space_exactly(self) -> None:
        entries = sp.read("A")
        assert len(entries) == 690
        covered: dict[int, int] = {}
        for entry in entries:
            words = 1 if entry["tag"] == "item" else len(entry["hex"])
            for offset in range(words):
                addr = entry["addr"] + offset
                covered[addr] = covered.get(addr, 0) + 1
        assert set(covered.values()) == {1}, "two elements claim one word"
        assert len(covered) == max(covered) + 1 == 1656, "gap in the address map"

    def test_the_three_presets_agree_on_names_addresses_and_lengths(self, corpus: dict) -> None:
        reference = [(e["name"], e["addr"], len(e["hex"])) for e in corpus["A"]]
        for alias in sorted(FILES):
            assert [(e["name"], e["addr"], len(e["hex"])) for e in corpus[alias]] == reference

    def test_document_order_is_items_then_filters_ascending(self) -> None:
        entries = sp.read("A")
        items = [e["addr"] for e in entries if e["tag"] == "item"]
        filters = [e["addr"] for e in entries if e["tag"] == "filter"]
        assert items == sorted(items)
        assert filters == sorted(filters)

    def test_output_block_layout_is_identical_for_all_eight_outputs(self) -> None:
        entries = sp.read("A")
        layout: dict[int, list[tuple[int, str, int]]] = {}
        for n in range(1, 9):
            base = 824 + 104 * (n - 1)
            block = sorted(
                (e["addr"] - base, e["name"].replace(f"_{n}_", "_n_"), len(e["hex"]))
                for e in entries
                if base <= e["addr"] < base + 104
            )
            layout[n] = block
        assert len({str(v) for v in layout.values()}) == 1
        first = layout[1]
        assert first[0][1] == "DGain_n_0_status"
        assert first[-1][0] + first[-1][2] == 104
        assert sum(w for _, _, w in first) == 104

    def test_every_address_formula_fits(self, addr_map: dict[str, Any]) -> None:
        misfits = [
            f["pattern"] for f in addr_map["families"] if not f["addr"]["all_addresses_predicted"]
        ]
        assert misfits == []

    def test_committed_addr_map_is_what_the_fixtures_produce(
        self, addr_map: dict[str, Any]
    ) -> None:
        assert am.build() == addr_map, "run scripts/dev/minidsp_addrmap.py"

    def test_addr_map_declares_no_rewrite_free_zones(self, addr_map: dict[str, Any]) -> None:
        """Each family carries a write policy, and 'preserve' is the majority verdict for the
        families whose semantics the fixtures do not determine."""
        policies = {f["pattern"]: f["write_policy"] for f in addr_map["families"]}
        assert all(value in {"rewrite", "preserve"} for value in policies.values())
        for pattern in ("Out_Mixer_N_N", "BM_Mixer_N_N", "Meter_In_N", "DGain_N_N_status"):
            assert policies[pattern] == "preserve", pattern
        for pattern in ("DGain_N_N", "Delay_N_N", "PEQ_N_N", "BM_BPF_N_N"):
            assert policies[pattern] == "rewrite", pattern


# =================================================================================
# 4. bypass polarity
# =================================================================================


class TestBypassPolarity:
    def test_documented_slots_carry_the_documented_bypass(self) -> None:
        for alias, name, expected in BYPASS_PROOF_SLOTS:
            entry = sp.find(alias, name)
            assert entry["bypass"] == expected, f"{alias}:{name}"

    def test_applied_means_bypass_zero(self) -> None:
        assert sp.is_applied(sp.find("A", "PEQ_7_1")) is True
        assert sp.is_applied(sp.find("A", "PEQ_1_4")) is False

    def test_at_least_three_independent_slots_point_the_same_way(self) -> None:
        """Slots with real coefficients and external provenance are applied; slots that must be
        silent are not."""
        applied = [sp.find("A", "PEQ_7_1"), sp.find("A", "PEQ_7_3"), sp.find("A", "PEQ_8_1")]
        bypassed = [sp.find("A", "PEQ_1_4"), sp.find("A", "BPF_1_1"), sp.find("C", "BM_BPF_3_5")]
        assert all(sp.is_applied(e) for e in applied)
        assert all(not sp.is_applied(e) for e in bypassed)
        # and the MSO provenance is independent of this file: it comes from the .txt exports
        for entry in applied:
            assert not sp.is_identity(sp.stages_of(sp.decode_words(entry["hex"]))[0])

    def test_the_active_peq_set_is_exactly_the_two_sub_outputs(self) -> None:
        """Upstream's notes: no PEQ on the satellites. That only holds with 0 = applied."""
        active: dict[int, int] = {}
        for entry in sp.filters_of("A"):
            if not re.fullmatch(r"PEQ_\d+_\d+", entry["name"]) or not sp.is_applied(entry):
                continue
            if sp.is_identity(sp.stages_of(sp.decode_words(entry["hex"]))[0]):
                continue
            output = int(re.findall(r"\d+", entry["name"])[0])
            active[output] = active.get(output, 0) + 1
        assert active == {7: 3, 8: 3}

    def test_empty_slots_are_applied_pass_throughs(self) -> None:
        """'Identity coefficients' must not be read as 'off': every empty PEQ slot is bypass=0."""
        empties = [
            e
            for e in sp.filters_of("A")
            if e["name"].startswith("PEQ_")
            and sp.is_identity(sp.stages_of(sp.decode_words(e["hex"]))[0])
        ]
        assert len(empties) >= 70
        assert all(e["bypass"] == "0" for e in empties)

    def test_bass_management_crossovers_are_applied_except_on_the_unused_output(self) -> None:
        assert sp.is_applied(sp.find("A", "BM_BPF_1_1")) is True
        assert sp.is_applied(sp.find("A", "BM_BPF_1_5")) is True
        assert sp.is_applied(sp.find("A", "BM_BPF_2_1")) is True
        assert sp.is_applied(sp.find("A", "BM_BPF_3_1")) is True
        assert sp.is_applied(sp.find("A", "BM_BPF_3_5")) is False

    def test_template_crossover_pair_is_never_applied(self) -> None:
        assert all(not sp.is_applied(e) for e in sp.filters_of("A") if "ALL" in e["name"])


# =================================================================================
# 5. filter geometry and design
# =================================================================================


class TestFilterGeometry:
    def test_slot_word_counts(self) -> None:
        for entry in sp.filters_of("A"):
            words = len(entry["hex"])
            if entry["name"].startswith("PEQ_"):
                assert words == 5, entry["name"]
            else:
                assert words == 20, entry["name"]

    def test_stride_and_base_of_each_slot_family(self) -> None:
        assert sp.find("A", "PEQ_1_1")["addr"] == 838
        assert sp.find("A", "PEQ_1_10")["addr"] == 883
        assert sp.find("A", "PEQ_2_1")["addr"] == 942
        assert sp.find("A", "BPF_1_1")["addr"] == 888
        assert sp.find("A", "BPF_1_5")["addr"] == 908
        assert sp.find("A", "BM_BPF_8_5")["addr"] == 572
        assert sp.find("A", "BM_BPF_ALL_5")["addr"] == 20

    def test_crossover_slots_use_two_sections_and_pad_the_rest_with_identity(self) -> None:
        cascades = [e for e in sp.filters_of("A") if not e["name"].startswith("PEQ_")]
        assert len(cascades) == 34
        for entry in cascades:
            stages = sp.stages_of(sp.decode_words(entry["hex"]))
            assert len(stages) == 4
            assert all(sp.is_identity(s) for s in stages[2:])
            assert not any(sp.is_identity(s) for s in stages[:2])

    def test_empty_peq_slots_sit_on_the_factory_ladder(self) -> None:
        ladder: dict[int, set[float]] = {}
        for entry in sp.filters_of("A"):
            if not re.fullmatch(r"PEQ_\d+_\d+", entry["name"]):
                continue
            if not sp.is_identity(sp.stages_of(sp.decode_words(entry["hex"]))[0]):
                continue
            ladder.setdefault(int(re.findall(r"\d+", entry["name"])[-1]), set()).add(entry["freq"])
        assert ladder == {slot: {20.0 * 2 ** (slot - 1)} for slot in range(1, 11)}

    def test_denominator_is_stored_negated(self) -> None:
        """Read straight, the poles of a 100 Hz LR4 are outside the unit circle; negated, they
        are not. A codec with this sign backwards designs screaming filters."""
        stage = sp.stages_of(sp.decode_words(sp.find("A", "BM_BPF_1_1")["hex"]))[0]
        negated = sp.pole_radii(stage)
        naive = sorted(round(float(abs(z)), 4) for z in np.roots([1, stage[3], stage[4]]))
        assert max(negated) < 1.0
        assert max(naive) > 1.0


class TestFilterDesign:
    def test_pk_slots_reproduce_bit_for_bit(self, spike_facts: dict[str, Any]) -> None:
        rows = spike_facts["pk_slots_recomputed"]
        assert len(rows) == 2
        assert all(row["bit_exact"] for row in rows)
        for row in rows:
            assert row["cite"].split()[-1] in {"PEQ_1_4", "PEQ_1_6"}

    def test_the_textbook_pk_variant_is_an_allpass_and_therefore_wrong(self) -> None:
        g = 10.0 ** (-8.5 / 40.0)
        w0 = 2 * np.pi * 158.0 / sp.SAMPLE_RATE_HZ
        alpha = np.sin(w0) / 1.4
        b = [1 + alpha * g, -2 * np.cos(w0), 1 - alpha * g]
        a = [1 - alpha * g, -2 * np.cos(w0), 1 + alpha * g]
        h = signal.freqz(b, a, worN=np.logspace(1, 4, 200), fs=sp.SAMPLE_RATE_HZ)[1]
        assert np.allclose(np.abs(h), 1.0, atol=1e-9)

    def test_cascades_match_the_ideal_response(self, spike_facts: dict[str, Any]) -> None:
        rows = spike_facts["cascade_checks"]
        assert len(rows) == 34
        assert max(row["max_dev_dB_in_band"] for row in rows) < 0.01
        assert max(row["max_dev_dB_vs_designed"] for row in rows) < 0.01

    def test_every_rebuildable_slot_rebuilds_from_its_own_metadata(
        self, spike_facts: dict[str, Any]
    ) -> None:
        """The §6 contract of the codec: 330 slots, hex exact bar signed zeros, dec to 1e-9.

        330 = 342 slots over the three presets minus the 12 ``adv`` ones, whose metadata is
        decoration; the 7 slots whose ``hex`` text differs are identity padding where the
        file wrote ``80000000`` (§3, §6.1).
        """
        assert spike_facts["slot_rebuild_count"] == 330
        assert spike_facts["slot_rebuild_signed_zero_only"] == 330
        assert spike_facts["slot_rebuild_bit_exact"] == 323
        assert spike_facts["slot_rebuild_worst_dec_rel"] <= 1e-9
        assert spike_facts["slot_rebuild_pk_dec_text_verbatim"] is True
        for row in spike_facts["slot_rebuilds"]:
            assert row["apart_from_signed_zero"], row["cite"]
            assert row["dec_worst_rel"] <= 1e-9, row["cite"]

    def test_linkwitz_riley_is_two_identical_sections_and_butterworth_is_not(self) -> None:
        lr = sp.find("A", "BM_BPF_1_1")
        bw = sp.find("A", "BM_BPF_3_1")
        lr_sections = [s for s in sp.stages_of(sp.decode_words(lr["hex"])) if not sp.is_identity(s)]
        bw_sections = [s for s in sp.stages_of(sp.decode_words(bw["hex"])) if not sp.is_identity(s)]
        assert lr_sections[0] == lr_sections[1]
        assert bw_sections[0] != bw_sections[1]
        assert sp.pole_radii(bw_sections[0]) < sp.pole_radii(bw_sections[1])

    def test_corner_gain_says_which_family_it_is(self) -> None:
        for name, expected in (("BM_BPF_1_1", -6.0206), ("BPF_1_1", -3.0103)):
            entry = sp.find("A", name)
            sections = [
                s for s in sp.stages_of(sp.decode_words(entry["hex"])) if not sp.is_identity(s)
            ]
            got = float(sp.cascade_response_dB(sections, np.array([entry["freq"]]))[0])
            assert got == pytest.approx(expected, abs=2e-4), name

    def test_adv_metadata_does_not_describe_its_coefficients(
        self, spike_facts: dict[str, Any]
    ) -> None:
        rows = spike_facts["adv_slots"]
        assert len(rows) == 6
        assert not any(row["metadata_matches_stored_coefficients"] for row in rows)
        assert all(row["bypass"] == "0" for row in rows)

    def test_mso_exports_are_what_the_device_loaded(self, spike_facts: dict[str, Any]) -> None:
        rows = spike_facts["mso_cross_check"]
        assert len(rows) == 6
        assert all(row["bit_exact_to_mso_export"] for row in rows)
        assert all(row["type"] == "adv" and row["bypass"] == "0" for row in rows)


# =================================================================================
# 6. scalar meanings
# =================================================================================


class TestScalars:
    def test_bass_management_gain_is_down_10_db_on_used_outputs(self) -> None:
        for alias in sorted(FILES):
            gains = {
                e["name"]: float(e["dec"][0])
                for e in sp.items_of(alias)
                if re.fullmatch(r"BM_DGain_\d+", e["name"])
            }
            assert len(gains) == 8
            assert gains["BM_DGain_3"] == 0.0  # the unused output
            assert all(v == -10.0 for k, v in gains.items() if k != "BM_DGain_3")

    def test_gain_word_holds_the_documented_trim(self) -> None:
        assert float(sp.find("A", "DGain_1_0")["dec"][0]) == pytest.approx(0.4)
        assert float(sp.find("B", "DGain_2_0")["dec"][0]) == pytest.approx(2.2)
        assert float(sp.find("A", "DGain_2_0")["dec"][0]) == pytest.approx(1.2)
        assert all(
            float(e["dec"][0]) == 0.0
            for e in sp.items_of("C")
            if re.fullmatch(r"DGain_\d+_0", e["name"])
        )

    def test_gain_step_is_one_tenth_of_a_db(self) -> None:
        for alias in sorted(FILES):
            for entry in sp.items_of(alias):
                if re.fullmatch(r"DGain_\d+_0", entry["name"]):
                    value = float(entry["dec"][0])
                    assert round(value * 10) == value * 10, entry["name"]

    def test_scalars_the_ticket_assumed_do_not_exist(self) -> None:
        """No ``Delay_*_status`` and no per-meter status word; the index suffix is always ``_0``."""
        names = {e["name"] for e in sp.items_of("A")}
        assert not [n for n in names if n.startswith("Delay_") and n.endswith("_status")]
        assert not [n for n in names if n.startswith("Meter_") and n.endswith("_status")]
        assert {n.split("_")[2] for n in names if re.fullmatch(r"DGain_\d+_\d+", n)} == {"0"}
        assert {n.split("_")[1] for n in names if re.fullmatch(r"DGain_\d+_\d+", n)} == {
            str(i) for i in range(1, 9)
        }


# =================================================================================
# 7. the docs themselves
# =================================================================================


class TestDocumentCitations:
    def test_the_document_exists_and_is_organised(self) -> None:
        text = DOC_PATH.read_text(encoding="utf-8")
        for heading in (
            "## 2. One flat word address space",
            "## 3. `dec` vs `hex`, and the float32 codec",
            "## 5. The 104-word output block",
            "## 7. The `<bypass>` polarity: 0 means applied",
            "## 8. Ranges a rewrite must leave alone",
            "## 10. What the fixtures do **not** settle",
        ):
            assert heading in text, heading

    def test_every_citation_names_the_element_on_the_line_it_cites(self) -> None:
        text = DOC_PATH.read_text(encoding="utf-8")
        citations = sp.RE_CITATION.findall(text)
        assert len(citations) >= 40, f"only {len(citations)} citations - the doc drifted?"
        cache: dict[str, list[str]] = {}
        for filename, line, name in citations:
            path = FIXTURE_DIR / filename
            assert path.exists(), f"no such fixture: {filename}"
            lines = cache.setdefault(filename, path.read_text().splitlines())
            assert 1 <= int(line) <= len(lines), f"{filename}:{line} is past the end"
            body = lines[int(line) - 1]
            if name in {"timestamp", "lastsaved", "dspversion", "link", "setting"}:
                assert body.lstrip().startswith(f"<{name}"), f"{filename}:{line} is not <{name}>"
            else:
                assert f'name="{name}"' in body, f"{filename}:{line} is not {name}: {body.strip()}"

    def test_addr_map_regions_tile_the_word_space_and_match_the_doc(
        self, addr_map: dict[str, Any]
    ) -> None:
        regions = addr_map["regions"]
        covered = [w for r in regions for w in range(r["addr"][0], r["addr"][1])]
        assert covered == list(range(1656)), "region list is not a partition of the word space"
        assert addr_map["regions_tile_word_space"] is True
        text = DOC_PATH.read_text(encoding="utf-8")
        for region in regions:
            label = f"| {region['addr'][0]}–{region['addr'][1] - 1} |"
            assert label in text, f"§8 does not mention {region['name']} ({label})"
            assert region["policy"] in text, region["policy"]
        # the block slot policies the doc summarises in prose
        block = addr_map["output_block"]
        assert {s["offset"]: s["write_policy"] for s in block["slots"] if s["offset"] < 14} == {
            0: "preserve",
            1: "preserve",
            2: "rewrite",
            3: "rewrite",
            4: "rewrite",
            5: "rewrite",
            6: "rewrite",
            7: "rewrite",
            8: "rewrite",
            9: "rewrite",
            10: "preserve",
            11: "preserve",
            12: "preserve",
            13: "preserve",
        }
