"""The epic `mini-yyl` deliverable, in one place: read three presets, model them, write one back.

The deliverable this whole epic exists for is one sentence: *parse the three reference Flex HT
desktop-app XMLs, model them in memory, and write a new one whose PEQ/delay/gain/bass-management
content the desktop app and (ideally) minidsp-rs accept* - testable with no hardware, because the
reference files are the golden data.

Each child ticket proves its own half (see ``docs/minidsp-xml.md`` §11-§16 for the per-module
evidence).  This module proves the sentence, clause by clause, so that a regression in the *seam*
between the parts - not in any one part - has somewhere to fail:

* :class:`TestReadTheThreeReferences` - all three references parse, the model holds the whole
  device (690 elements / 1656 words), and each file serialises back byte for byte.
* :class:`TestBiquadExactAcrossTheCorpus` - all 342 ``<filter>`` slots of the corpus, in one pass:
  330 rebuild bit-for-bit from their own metadata, and the 12 that cannot are the ``adv`` imports
  that travel as words instead (docs §6.3).
* :class:`TestWriteOneBack` - template + plan -> a preset whose PEQ list, trims, delays and LR4
  bass management are the ones the plan asked for, that validates clean, and that re-reads to
  itself.
* :class:`TestWhatTheDesktopAppWouldAccept` - the written file is the desktop app's own byte rules,
  and every word it holds (and every word a push would touch) is a word minidsp-rs' own Flex HTx
  device definition has at the same address.
* :class:`TestTheAcceptanceMapIsHonest` - the map in docs §17 that points at all of this: every
  citation resolves, every ticket and codec test module is named, and the counts it quotes are
  recomputed here rather than remembered.

The last class is the only one with no sibling: a doc that rots away from the tests it cites is the
failure mode this repo already treats as a bug (``tests/test_settings_budget.py``,
``tests/test_minidsp_transport_evidence.py::TestTheAdrQuotesThisData``).
"""

from __future__ import annotations

import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from minirew import device
from minirew.errors import BiquadDesignError
from minirew.minidsp import biquads as bq
from minirew.minidsp import config_write as cw
from minirew.minidsp.config_io import (
    ELEMENT_COUNT,
    FAMILIES,
    WORD_COUNT,
    DeviceConfig,
    Family,
    find_family,
    ms_to_samples,
    parse,
)
from minirew.minidsp.inspection import diff_files, validate_config, validate_file

REPO = Path(__file__).resolve().parents[1]
FIXTURE_DIR = REPO / "tests" / "fixtures" / "minidsp"
GOLDEN_DIR = REPO / "tests" / "golden" / "minidsp"
TEMPLATE = FIXTURE_DIR / "Flex HTx-settings-2.xml"
PLAN_PATH = GOLDEN_DIR / "plan.toml"
GOLDEN = GOLDEN_DIR / "flex-htx-from-plan.xml"
DOC = REPO / "docs" / "minidsp-xml.md"

sys.path.append(str(REPO / "tests"))  # append, never insert: must not shadow tests/conftest.py
# The +8 output-index rule between our Flex HT map and upstream's Flex HTx map, imported from the
# module that owns it (ADR 0004's evidence) rather than restated here: one rule, one place.
import test_minidsp_transport_evidence as upstream_map  # noqa: E402

#: docs §0's three aliases, in the order the document lists them.
REFERENCES: dict[str, str] = {
    "A": "Flex HTx-settings-2.xml",
    "B": "Flex HTx-settings-2-extradbbumpright.xml",
    "C": "channel_and_bm.xml",
}

#: The stamp the committed golden was written with (same constant, same file, same bytes).
STAMP = datetime(2024, 6, 15, 9, 0, tzinfo=UTC)

#: The corpus census docs §17 quotes, recomputed in :class:`TestTheAcceptanceMapIsHonest`.
CORPUS_FILTER_SLOTS = 3 * 114
IMPORTED_SLOTS = 12
UPSTREAM_IDENTICAL_NAMES = 490
UPSTREAM_SHIFTED_NAMES = 200

#: The epic's own tickets, and the codec test modules §17 has to account for.
EPIC_TICKETS = ("mini-yyl.1", "mini-yyl.2", "mini-yyl.3", "mini-yyl.4", "mini-yyl.5", "mini-yyl.6")
CODEC_TEST_MODULES = (
    "tests/test_minidsp_xml_schema.py",
    "tests/test_minidsp_config_io.py",
    "tests/test_minidsp_biquads.py",
    "tests/test_minidsp_config_write.py",
    "tests/test_minidsp_xml_cli.py",
    "tests/test_minidsp_xml_acceptance.py",
    "tests/test_minidsp_transport_evidence.py",
    "tests/test_device_payload.py",
    "tests/test_device_transport.py",
    "tests/validation/test_pipeline_flex_xml.py",
)

#: A citation in §17: ``path``, then any number of ``::Class`` / ``::test_name`` steps.
RE_CITATION = re.compile(
    r"`(?:(?P<path>[\w./\-]+\.(?:py|json|toml|xml|md)))?(?P<steps>(?:::\w+)+)?`"
)
RE_BARE_PATH = re.compile(r"`(?P<path>(?:tests|scripts|data|docs)/[\w./\-]+)`")
RE_TEST_ID = re.compile(r"\b(def|class)\s+(\w+)")
#: One top-level ``<item>``/``<filter>`` declaration of a written file, two-space indented (§9).
RE_ELEMENT = re.compile(r'^  <(item|filter) name="([^"]+)" addr="(\d+)"', re.MULTILINE)


@pytest.fixture(scope="module")
def configs() -> dict[str, DeviceConfig]:
    """The three reference presets, parsed once."""
    return {alias: parse(FIXTURE_DIR / name) for alias, name in REFERENCES.items()}


@pytest.fixture(scope="module")
def template() -> DeviceConfig:
    return parse(TEMPLATE)


@pytest.fixture(scope="module")
def plan() -> cw.WritePlan:
    return cw.load_plan(PLAN_PATH)


@pytest.fixture(scope="module")
def written(tmp_path_factory: pytest.TempPathFactory) -> cw.WriteReport:
    """The deliverable: a fresh preset written from the reference template and the plan."""
    out = tmp_path_factory.mktemp("acceptance") / "from-plan.xml"
    return cw.write_plan(TEMPLATE, PLAN_PATH, out, when=STAMP)


def signed_zero(words: tuple[float, ...]) -> tuple[float, ...]:
    """Coefficient words with every negative zero written as a positive one (docs §3)."""
    return tuple(0.0 + word for word in words)


def corpus_slots(configs: dict[str, DeviceConfig]) -> list[tuple[str, Any]]:
    """``[(alias, slot)]`` for every ``<filter>`` element of the corpus, in file order."""
    return [(alias, slot) for alias in REFERENCES for slot in configs[alias].filter_slots()]


# =================================================================================
# clause: parse the three references, and model them in memory
# =================================================================================


class TestReadTheThreeReferences:
    def test_the_three_references_are_the_evidence_the_document_names(self) -> None:
        on_disk = {path.name for path in FIXTURE_DIR.glob("*.xml")}
        assert on_disk == set(REFERENCES.values()), "docs §0 and the fixtures disagree"

    def test_every_reference_models_the_whole_device(self, configs: dict) -> None:
        for alias, config in configs.items():
            assert config.element_count == ELEMENT_COUNT, alias
            assert config.word_count == WORD_COUNT, alias
            assert config.dspversion == "113", alias
            assert config.sample_rate_hz == 48_000, alias
            assert len(config.channels) == 8, alias
            assert len(config.filter_slots()) == 114, alias
            for channel in config.channels:
                assert channel.output_label, alias
                assert len(channel.peq) == 10, f"{alias} output {channel.number}"
                assert all(len(slot.sections) == 1 for slot in channel.peq), alias
                # a crossover slot is four sections: two written, two identity padding (§6.1)
                assert all(len(s.sections) == 4 for s in channel.crossover.ordered), alias
                assert all(len(s.sections) == 4 for s in channel.bm_crossovers.ordered), alias

    def test_every_reference_serialises_back_byte_for_byte(self, configs: dict) -> None:
        """Nothing is modelled loosely enough to lose: the round trip is the proof."""
        for alias, config in configs.items():
            assert config.serialize() == (FIXTURE_DIR / REFERENCES[alias]).read_bytes(), alias

    def test_the_model_sees_the_one_db_difference_between_a_and_b(self, configs: dict) -> None:
        """Preset B is A plus 1 dB on the right satellite - and nothing else real."""
        report = diff_files(FIXTURE_DIR / REFERENCES["A"], FIXTURE_DIR / REFERENCES["B"])
        assert [row.name for row in report.real_rows] == ["DGain_2_0"]
        assert report.encoding_rows, "the three signed-zero padding words are still there (§3)"


# =================================================================================
# clause: biquad-exact
# =================================================================================


class TestBiquadExactAcrossTheCorpus:
    def test_every_filter_of_the_corpus_is_designed_or_declared_import(self, configs: dict) -> None:
        """One pass over all 342 slots: 330 rebuild bit-for-bit, 12 refuse and say why."""
        slots = corpus_slots(configs)
        assert len(slots) == CORPUS_FILTER_SLOTS
        rebuilt = imported = 0
        for alias, slot in slots:
            if slot.filter_type == "adv":
                imported += 1
                with pytest.raises(BiquadDesignError, match="imported coefficients"):
                    bq.design(slot.filter_type, slot.freq_hz, slot.q, slot.boost_db, slot=slot.name)
                continue
            design = bq.design(
                slot.filter_type, slot.freq_hz, slot.q, slot.boost_db, slot=slot.name
            )
            assert signed_zero(design.quantized_coefficients) == signed_zero(slot.coefficients), (
                f"{alias} {slot.name}: designed {design.hex_text} != file hex"
            )
            rebuilt += 1
        assert (rebuilt, imported) == (CORPUS_FILTER_SLOTS - IMPORTED_SLOTS, IMPORTED_SLOTS)

    def test_the_imported_slots_survive_as_their_own_words(self, configs: dict) -> None:
        """The ``adv`` slots the codec cannot design are still written back exactly (§6.3)."""
        for alias, slot in corpus_slots(configs):
            if slot.filter_type != "adv":
                continue
            assert bq.coeffs_to_hex(slot.coefficients) == configs[alias].entry(slot.name).hex_text

    def test_a_written_peaking_slot_is_the_design_to_the_bit(self, plan: cw.WritePlan) -> None:
        """The codec's own words for a plan's ``(freq, Q, gain)`` triple are self-consistent."""
        designed = 0
        for channel in plan.channels:
            for filt in channel.peq or ():
                if filt.bypass:
                    continue
                design = bq.design(filt.filter_type, filt.freq_hz, filt.q, filt.gain_db)
                assert bq.hex_to_coeffs(design.hex_text) == design.quantized_coefficients
                assert bq.dec_coeffs(design.dec_text) == design.coefficients
                designed += 1
        assert designed == 7, "the fixture plan designs seven filters; all seven are checked"


# =================================================================================
# clause: write a new one, with the plan's PEQ/delay/gain/bass-management content
# =================================================================================


class TestWriteOneBack:
    def test_the_written_file_is_the_committed_golden(self, written: cw.WriteReport) -> None:
        assert written.data == GOLDEN.read_bytes(), "the golden and the writer disagree"

    def test_the_written_file_has_the_templates_shape(
        self, written: cw.WriteReport, template: DeviceConfig
    ) -> None:
        """A rewrite is a rewrite of one preset: same names, same words, same addresses."""
        assert written.config.element_count == ELEMENT_COUNT
        assert [slot.name for slot in written.config.filter_slots()] == [
            slot.name for slot in template.filter_slots()
        ]
        assert {name: entry.addr for name, entry in written.config.raw.items()} == {
            name: entry.addr for name, entry in template.raw.items()
        }

    def test_the_peq_the_plan_asked_for_is_the_peq_in_the_file(
        self, written: cw.WriteReport, plan: cw.WritePlan
    ) -> None:
        for channel in plan.channels:
            if channel.peq is None:
                continue
            live = written.config.channel(channel.output).active_peq
            asked = [filt for filt in channel.peq if not filt.bypass]
            assert [(s.freq_hz, s.q, s.boost_db) for s in live] == [
                (f.freq_hz, f.q, f.gain_db) for f in asked
            ], f"output {channel.output}"
            for slot, filt in zip(live, asked, strict=True):
                want = bq.design(filt.filter_type, filt.freq_hz, filt.q, filt.gain_db)
                assert signed_zero(slot.coefficients) == signed_zero(want.quantized_coefficients), (
                    f"output {channel.output} slot {slot.name}"
                )

    def test_the_trims_and_delays_the_plan_asked_for_are_the_ones_written(
        self, written: cw.WriteReport, plan: cw.WritePlan
    ) -> None:
        for channel in plan.channels:
            model = written.config.channel(channel.output)
            if channel.gain_db is not None:
                assert model.gain_db == pytest.approx(channel.gain_db, abs=1e-6), channel.output
            if channel.delay_ms is not None:
                assert model.delay_samples == ms_to_samples(channel.delay_ms), channel.output
                assert model.delay_ms == pytest.approx(channel.delay_ms, abs=0.011), channel.output

    def test_the_bass_management_the_plan_asked_for_is_in_the_signal_path(
        self, written: cw.WriteReport, plan: cw.WritePlan
    ) -> None:
        managed = 0
        for channel in plan.channels:
            model = written.config.channel(channel.output)
            if channel.bm_gain_db is not None:
                assert model.bm_gain_db == pytest.approx(channel.bm_gain_db, abs=1e-6)
            for cross in channel.crossovers or ():
                pair = model.crossover if cross.family == "BM_BPF" else model.crossovers
                slot = pair.slot(cross.slot)
                if cross.filter_type is None:
                    assert not slot.applied, f"output {channel.output} slot {cross.slot}"
                    continue
                managed += 1
                assert slot.applied, f"output {channel.output} slot {cross.slot}"
                assert slot.filter_type == cross.filter_type, cross
                assert slot.freq_hz == pytest.approx(float(cross.freq_hz)), cross
        assert managed >= 14, "the fixture plan LR4-pairs seven outputs; all seven are checked"

    def test_the_written_file_validates_clean(self, written: cw.WriteReport) -> None:
        assert written.path is not None
        report = validate_file(written.path)
        assert [f.message for f in report.errors] == []
        assert report.ok and report.exit_code() == 0
        # the library face gives the same verdict as the file face
        assert validate_config(written.config).ok

    def test_reparsing_the_written_file_loses_nothing(self, written: cw.WriteReport) -> None:
        assert written.path is not None
        again = parse(written.path)
        assert again.serialize() == written.data
        assert again.channel(1).gain_db == pytest.approx(0.4)

    def test_only_the_families_the_contract_allows_to_rewrite_moved(
        self, written: cw.WriteReport
    ) -> None:
        rewrite: set[str] = {f.pattern for f in FAMILIES if f.write_policy == "rewrite"}
        moved: set[str] = set()
        for change in written.changes:
            family: Family | None = find_family(change.element)
            assert family is not None, f"{change.element} is not in the documented map at all"
            moved.add(family[0].pattern)
        assert moved <= rewrite, sorted(moved - rewrite)
        assert moved, "a plan that changes nothing is not an acceptance test"


# =================================================================================
# clause: the desktop app, and (ideally) minidsp-rs, accept it
# =================================================================================


class TestWhatTheDesktopAppWouldAccept:
    def test_the_file_follows_the_writers_byte_rules(self, written: cw.WriteReport) -> None:
        """docs §9's writer rules, on the file a plan produced rather than one we hand-wrote."""
        text = written.data.decode()
        assert written.data.isascii() and b"\r" not in written.data
        assert not written.data.endswith(b"\n")
        lines = text.splitlines()
        unindented = [line for line in lines if not line.startswith("  ")]
        assert unindented == [
            '<?xml version="1.0"?>',
            f'<setting version="{written.config.settings_version}"'
            f' defn="{written.config.settings_defn}">',
            "</setting>",
        ], "only the prologue and the closing tag are un-indented, everything else by two spaces"
        elements = RE_ELEMENT.findall(text)
        assert len(elements) == ELEMENT_COUNT
        assert sum(1 for tag, *_ in elements if tag == "item") == 576
        assert sum(1 for tag, *_ in elements if tag == "filter") == 114
        for kind in ("item", "filter"):
            addrs = [int(addr) for tag, _, addr in elements if tag == kind]
            assert addrs == sorted(addrs), f"<{kind}>s must be written in ascending addr (§9)"
        assert "<link/>" in text and text.count("<link/>") == 1

    def test_every_element_of_the_written_preset_is_a_word_upstream_has(
        self, written: cw.WriteReport
    ) -> None:
        """The "minidsp-rs accepts it" clause, on our file rather than the vendored one."""
        upstream = upstream_map.named_elements(upstream_map.UPSTREAM_MAP)
        ours = {name: entry.addr for name, entry in written.config.raw.items()}
        assert len(ours) == ELEMENT_COUNT
        identical = shifted = 0
        for name, addr in ours.items():
            if name in upstream and upstream[name] == addr:
                identical += 1
                continue
            alt = upstream_map.htx_name(name)
            assert alt is not None and alt in upstream and upstream[alt] == addr, (
                f"{name} @ {addr} is not a word the Flex HTx definition has"
            )
            shifted += 1
        assert (identical, shifted) == (UPSTREAM_IDENTICAL_NAMES, UPSTREAM_SHIFTED_NAMES)

    def test_every_word_the_plan_touched_is_a_word_upstream_has(
        self, written: cw.WriteReport
    ) -> None:
        """A change the desktop app would load is also a change the daemon's map can name."""
        upstream = upstream_map.named_elements(upstream_map.UPSTREAM_MAP)
        touched = {change.element for change in written.changes}
        assert touched
        for name in touched:
            addr = written.config.entry(name).addr
            assert name in upstream or (
                (alt := upstream_map.htx_name(name)) is not None and alt in upstream
            ), f"{name} @ {addr} cannot be named by upstream's device definition"

    def test_the_payload_of_the_same_plan_touches_no_word_upstream_lacks(self) -> None:
        """Same template, same plan: every PEQ slot the wire would own is a word upstream has."""
        push = device.build_push(TEMPLATE, PLAN_PATH)
        upstream = upstream_map.named_elements(upstream_map.UPSTREAM_MAP)
        checked = 0
        for channel in push.channels:
            for slot in channel.peq:
                name = f"PEQ_{channel.output}_{slot['index'] + 1}"
                mapped = name if name in upstream else upstream_map.htx_name(name)
                assert mapped in upstream, f"{name} is not upstream's word"
                checked += 1
        assert checked == 10 * sum(1 for c in push.channels if c.peq), "one block per PEQ output"


# =================================================================================
# the map: docs §17 says where all of this is proven, and it has to stay true
# =================================================================================


def section(text: str, number: int) -> str:
    """One numbered section of the document, from its heading to the next one."""
    start = text.index(f"\n## {number}. ")
    rest = text[start + 1 :]
    following = re.search(r"\n## \d+\. ", rest[1:])
    return rest[: 1 + following.start()] if following else rest


def citation_steps(path: Path) -> set[str]:
    """Every ``def`` and ``class`` name declared in a cited file."""
    return {match.group(2) for match in RE_TEST_ID.finditer(path.read_text(encoding="utf-8"))}


class TestTheAcceptanceMapIsHonest:
    def test_the_acceptance_map_exists(self) -> None:
        text = DOC.read_text(encoding="utf-8")
        body = section(text, 17)
        for clause in ("biquad-exact", "minidsp-rs", "PEQ", "delay", "gain", "bass management"):
            assert clause in body, f"§17 no longer mentions {clause!r}"

    def test_every_citation_in_the_map_resolves(self) -> None:
        body = section(DOC.read_text(encoding="utf-8"), 17)
        cited_paths = {match.group("path") for match in RE_BARE_PATH.finditer(body)}
        resolved = 0
        current: str | None = None
        for match in RE_CITATION.finditer(body):
            path = match.group("path") or current
            assert path is not None, (
                f"§17 has a bare '::' citation before any path: {match.group()}"
            )
            current = path
            cited_paths.add(path)
            steps = [step for step in (match.group("steps") or "").split("::") if step]
            if not steps:
                continue
            file = REPO / path
            assert file.is_file(), f"§17 cites {path}, which does not exist"
            declared = citation_steps(file)
            for step in steps:
                assert step in declared, f"§17 cites {path}::{step}, which the file does not define"
                resolved += 1
        assert resolved >= 12, f"only {resolved} '::' citations - did §17 lose its detail?"
        for path in sorted(cited_paths):
            assert (REPO / path).exists(), f"§17 points at {path}, which does not exist"

    def test_the_map_names_every_ticket_of_the_epic(self) -> None:
        body = section(DOC.read_text(encoding="utf-8"), 17)
        for ticket in EPIC_TICKETS:
            assert ticket in body, f"§17 does not account for {ticket}"

    def test_the_map_names_every_codec_test_module(self) -> None:
        body = section(DOC.read_text(encoding="utf-8"), 17)
        for module in CODEC_TEST_MODULES:
            assert module in body, f"§17 does not cite {module}"

    def test_the_counts_the_map_quotes_are_the_counts_in_the_files(self, configs: dict) -> None:
        body = section(DOC.read_text(encoding="utf-8"), 17)
        upstream = upstream_map.named_elements(upstream_map.UPSTREAM_MAP)
        ours = upstream_map.named_elements(FIXTURE_DIR / REFERENCES["A"])
        identical = sum(
            1 for name, addr in ours.items() if name in upstream and upstream[name] == addr
        )
        shifted = sum(
            1
            for name, addr in ours.items()
            if not (name in upstream and upstream[name] == addr)
            and (alt := upstream_map.htx_name(name)) is not None
            and alt in upstream
            and upstream[alt] == addr
        )
        slots = [slot for alias in REFERENCES for slot in configs[alias].filter_slots()]
        imported = sum(1 for slot in slots if slot.filter_type == "adv")
        for count in (
            ELEMENT_COUNT,
            WORD_COUNT,
            len(slots),
            len(slots) - imported,
            imported,
            identical,
            shifted,
        ):
            assert re.search(rf"(?<!\d){count}(?!\d)", body), (
                f"§17 no longer states {count}: fix the prose or fix the code, not this test"
            )
