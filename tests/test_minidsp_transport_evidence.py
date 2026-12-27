"""The ADR 0004 evidence that can be recomputed is recomputed here (``mini-yyl.6``).

The transport decision rests on one claim about a *foreign* implementation: that minidsp-rs'
Flex HTx device definition and this repo's reverse-engineered Flex HT address map are the same map.
That is not something to take on faith from a ticket comment, and it is not something to re-verify by
eye next time somebody wonders - so both files are vendored (ours in ``tests/fixtures``, upstream's
in ``data/upstream``, provenance in that directory's README) and this module does the arithmetic.

It also pins the numbers the ADR quotes, so the document cannot drift from the data: an ADR that says
"490 at identical addresses" while the files say 489 is the same kind of rot
``tests/test_settings_budget.py`` exists to stop.

The rule the 200 elements line up under, restated for the reader who arrives here first: the Flex
HTx is the 16-wide member of the family and names an output's controls ``..._<n + 8>_...`` where the
Flex HT names the same word ``..._<n>_...``:  ``DGain_1_0`` ↔ ``DGain_9_0`` at word 826,
``COMP_1_0_ratio`` ↔ ``COMP_9_0_ratio`` at 829, ``Delay_1_0`` ↔ ``Delay_9_0`` at 833,
``Meter_Out_1`` ↔ ``Meter_Out_9`` at 816, ``PEQ_1_1`` ↔ ``PEQ_9_1`` at 838.
"""

from __future__ import annotations

import hashlib
import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import pytest

from minirew import device
from minirew.minidsp.inspection import inspect_file

REPO = Path(__file__).resolve().parents[1]
FLEX_HT_PRESET = REPO / "tests" / "fixtures" / "minidsp" / "Flex HTx-settings-2.xml"
UPSTREAM_DIR = REPO / "data" / "upstream"
UPSTREAM_MAP = REPO / "data" / "upstream" / "minidsp-rs-flexhtx-codegen-config.xml"
UPSTREAM_SOURCE = REPO / "data" / "upstream" / "minidsp-rs-source-mapping.rs"
UPSTREAM_README = REPO / "data" / "upstream" / "README.md"
FACTORY_EXPORT = REPO / "data" / "upstream" / "factory-config.xml"
ADR = REPO / "docs" / "adr" / "0004-minidsp-transport.md"
ADR_TEXT = ADR.read_text(encoding="utf-8")
ADDR_MAP = REPO / "data" / "minidsp_addr_map.json"

#: The families whose per-channel element carries the *output* index, and so shifts by 8 between
#: the two products.  Anything not matched by this pattern has to match name-for-name.
INDEXED = re.compile(r"^(?P<family>[A-Za-z]+(?:_[A-Za-z]+)?)_(?P<index>\d+)_(?P<tail>.+)$")
SINGLE_INDEX = re.compile(r"^(?P<family>Meter_Out|Meter_Comp)_(?P<index>\d+)$")
DSPVERSION = re.compile(r"<dspversion>(\d+)</dspversion>")
SETTING_VERSION = re.compile(r'<setting version="([\d.]+)"')


def dspversion(path: Path) -> tuple[str, str]:
    """``(<setting version>, <dspversion>)`` of a settings export - the two stamps, as strings."""
    text = path.read_text(encoding="utf-8")
    return SETTING_VERSION.search(text)[1], DSPVERSION.search(text)[1]


def named_elements(path: Path) -> dict[str, int]:
    """``{element name: word address}`` for every ``<item>`` and ``<filter>`` of a settings file."""
    found: dict[str, int] = {}
    for element in ET.parse(path).getroot():
        if element.tag in {"item", "filter"} and element.get("addr") is not None:
            name = element.get("name")
            assert name is not None and element.get("addr") is not None, path
            assert name not in found, f"{name} appears twice in {path}"
            found[name] = int(element.get("addr"))
    return found


def htx_name(name: str) -> str | None:
    """What upstream's HTx map calls the word our Flex HT map calls ``name``.

    Either the same name (for the eight-wide halves both products number 1..8 - bass management,
    the output matrix, the input meters), or the same name with the output index written ``n + 8``.
    """
    indexed = INDEXED.match(name)
    if indexed is not None:
        index = int(indexed.group("index"))
        if index > 8:  # the Flex HT only has eight outputs; nothing to shift
            return None
        return (
            f"{indexed.group('family')}_{index + device.OUTPUT_INDEX_OFFSET}_"
            f"{indexed.group('tail')}"
        )
    single = SINGLE_INDEX.match(name)
    if single is not None and int(single.group("index")) <= 8:
        return f"{single.group('family')}_{int(single.group('index')) + device.OUTPUT_INDEX_OFFSET}"
    return None


def _unshift(name: str) -> str:
    """Our map's name for upstream's ``name``: the HTx index minus the +8, when it has one."""
    indexed = INDEXED.match(name)
    if indexed is not None and int(indexed.group("index")) > 8:
        return (
            f"{indexed.group('family')}_{int(indexed.group('index')) - device.OUTPUT_INDEX_OFFSET}_"
            f"{indexed.group('tail')}"
        )
    single = SINGLE_INDEX.match(name)
    if single is not None and int(single.group("index")) > 8:
        return f"{single.group('family')}_{int(single.group('index')) - device.OUTPUT_INDEX_OFFSET}"
    return name


@pytest.fixture(scope="module")
def ours() -> dict[str, int]:
    return named_elements(FLEX_HT_PRESET)


@pytest.fixture(scope="module")
def upstream() -> dict[str, int]:
    return named_elements(UPSTREAM_MAP)


class TestTheTwoMapsAreOneMap:
    def test_both_files_are_what_they_claim_to_be(self) -> None:
        assert "<dspversion>113</dspversion>" in FLEX_HT_PRESET.read_text(encoding="utf-8")
        upstream_text = UPSTREAM_MAP.read_text(encoding="utf-8")
        assert "<dspversion>115</dspversion>" in upstream_text, "that is the HTx's version"
        assert re.search(r'<setting version="[\d.]+" defn="2\.0"', upstream_text)

    def test_every_element_of_the_flex_ht_preset_is_accounted_for(
        self, ours: dict[str, int], upstream: dict[str, int]
    ) -> None:
        exact = sorted(name for name, addr in ours.items() if upstream.get(name) == addr)
        shifted = sorted(
            name
            for name, addr in ours.items()
            if upstream.get(name) != addr and upstream.get(htx_name(name) or "") == addr
        )
        unexplained = sorted(
            name
            for name, addr in ours.items()
            if upstream.get(name) != addr and upstream.get(htx_name(name) or "") != addr
        )
        assert unexplained == [], f"elements that match neither rule: {unexplained[:10]}"
        assert len(exact) == 490, "the ADR quotes this number"
        assert len(shifted) == 200, "the ADR quotes this number"
        assert len(exact) + len(shifted) == len(ours) == 690

    def test_the_addresses_the_adr_quotes_are_the_addresses_in_the_files(
        self, ours: dict[str, int], upstream: dict[str, int]
    ) -> None:
        """ADR 0004 E6 quotes five pairs by word address; here they are, from the files.

        This exists because the first draft of the ADR had them wrong (136/784/816, from memory
        instead of from the map) - which is exactly the kind of thing a decision document then
        carries for years after nobody remembers to re-check it.
        """
        quoted = {
            "DGain_1_0": ("DGain_9_0", 826),
            "COMP_1_0_ratio": ("COMP_9_0_ratio", 829),
            "Delay_1_0": ("Delay_9_0", 833),
            "Meter_Out_1": ("Meter_Out_9", 816),
            "PEQ_1_1": ("PEQ_9_1", 838),
        }
        for our_name, (their_name, word) in quoted.items():
            assert ours[our_name] == word, our_name
            assert upstream[their_name] == word, their_name

    def test_the_shift_only_ever_applies_to_the_eight_output_side_families(
        self, ours: dict[str, int], upstream: dict[str, int]
    ) -> None:
        shifted = {name for name, addr in ours.items() if upstream.get(name) != addr}
        families = {re.sub(r"\d+", "#", name) for name in shifted}
        assert families == {
            "BPF_#_#",
            "COMP_#_#_atime",
            "COMP_#_#_gain",
            "COMP_#_#_knee",
            "COMP_#_#_ratio",
            "COMP_#_#_rtime",
            "COMP_#_#_status",
            "COMP_#_#_threshold",
            "DGain_#_#",
            "DGain_#_#_status",
            "Delay_#_#",
            "Meter_Comp_#",
            "Meter_Out_#",
            "PEQ_#_#",
            "polarity_out_#_#",
        }, "a new family shifting is a new fact about the device, not a test to widen"

    def test_the_shared_half_is_the_bass_management_and_the_mixer(
        self, ours: dict[str, int], upstream: dict[str, int]
    ) -> None:
        """The parts the writer relies on most are the parts named identically, at the same words."""
        for prefix in ("BM_DGain_", "BM_Mixer_", "Out_Mixer_", "Meter_D_In_", "BM_BPF_"):
            names = [name for name in ours if name.startswith(prefix)]
            assert names, prefix
            assert all(upstream.get(name) == ours[name] for name in names), prefix

    def test_upstream_has_one_region_the_flex_ht_preset_does_not(
        self, ours: dict[str, int], upstream: dict[str, int]
    ) -> None:
        """The input PEQ bank, which starts where our preset's whole word space ends (E7)."""
        word_space = json.loads(ADDR_MAP.read_text(encoding="utf-8"))["word_space"]
        assert word_space["first_addr"] == 0 and word_space["words"] == 1_656
        input_peqs = {
            name: addr
            for name, addr in upstream.items()
            if name.startswith("PEQ_") and addr >= word_space["words"]
        }
        assert len(input_peqs) == 80, "eight input banks of ten slots, and nothing else outside"
        assert min(input_peqs.values()) == word_space["words"]
        assert max(input_peqs.values()) == 2_051, "PEQ_8_10 starts here; its slot ends at 2055"
        assert not any(addr < word_space["words"] for addr in input_peqs.values())

    def test_the_upstream_map_holds_nothing_else_that_our_preset_lacks(
        self, ours: dict[str, int], upstream: dict[str, int]
    ) -> None:
        """Read backwards: every HTx name is a name we have, or the same thing minus the +8."""
        extra = [name for name in upstream if name not in ours]
        assert extra, "upstream's map is wider than ours - that is the point"
        unexplained = [name for name in extra if _unshift(name) not in ours]
        assert unexplained == []

    def test_the_one_name_that_means_two_things_is_the_peq_prefix(
        self, ours: dict[str, int], upstream: dict[str, int]
    ) -> None:
        """The hazard, named: ``PEQ_<n>_<m>`` is the *input* bank upstream and the *output* bank us.

        Upstream's HTx map carries both, so the collision is visible in one file: ``PEQ_1_1`` is
        word 1656 (input 1) and ``PEQ_9_1`` is word 838 (output 1).  Our preset has one PEQ bank,
        at 838..1636, and no region at or above 1656 at all - which is why ``minirew.device`` builds
        payloads from the preset it wrote and never from a name pattern, and why the input side is
        off limits (ADR 0004 Decision 4).
        """
        assert ours["PEQ_1_1"] == 838
        assert upstream["PEQ_9_1"] == 838
        assert upstream["PEQ_1_1"] == 1_656
        assert min(ours.values()) == 0 and max(ours.values()) < 1_656


class TestTheVendoringIsHonest:
    def test_every_vendored_file_matches_its_recorded_hash(self) -> None:
        """One section per file, one sha256 per section: a stale copy is a failing test."""
        recorded = re.findall(
            r"^## `([^`]+)`.*?sha256.*?`([0-9a-f]{64})`",
            UPSTREAM_README.read_text(encoding="utf-8"),
            flags=re.S | re.M,
        )
        assert recorded, "data/upstream/README.md must record the sha256 of each file"
        names = dict(recorded)
        for path in sorted(UPSTREAM_DIR.glob("*")):
            if path.suffix in {".xml", ".rs"}:
                assert path.name in names, f"{path.name} is vendored but not recorded"
                assert names[path.name] == hashlib.sha256(path.read_bytes()).hexdigest(), path
        assert names[UPSTREAM_MAP.name] == hashlib.sha256(UPSTREAM_MAP.read_bytes()).hexdigest(), (
            "the two files ADR 0004 rests on are named here as well as covered above"
        )
        assert (
            names[UPSTREAM_SOURCE.name] == hashlib.sha256(UPSTREAM_SOURCE.read_bytes()).hexdigest()
        )

    def test_the_provenance_names_the_project_commit_and_licence(self) -> None:
        text = UPSTREAM_README.read_text(encoding="utf-8")
        for needle in (
            "mrene/minidsp-rs",
            "Apache-2.0",
            "8e987f9d16c580482eda1b52692b3238c18d7ab8",
        ):
            assert text.count(needle) >= 2, f"{needle} should be credited for every vendored file"


def _upstream_source_table(
    text: str,
) -> tuple[
    dict[int, tuple[tuple[str, int], ...]],
    dict[tuple[int, int], tuple[tuple[str, int], ...]],
    dict[int, tuple[tuple[str, int], ...]],
]:
    """Parse ``Source::mapping`` into ``(by_hw_id, by_hw_id_and_dsp_version, by_other_condition)``.

    Three buckets because upstream's match arms have three shapes: a plain ``hw_id`` (or a
    ``1 | 4 | 5`` group), a ``10 if device_info.dsp_version == 100`` refinement, and a
    ``40 if device_info.product_name == "DD Room EQ"`` refinement - the last keyed on a string
    minirew does not have, so it is counted and left untranscribed.

    Deliberately a parser of the real thing rather than a copy of the numbers: the point is that
    upstream's file is the source of the table ``minirew.device`` ships, and that the match arms -
    the multi-id arm ``1 | 4 | 5``, the ``10 if device_info.dsp_version == 100 || ...`` arm and the
    ``_ =>`` fallback - survive the transcription.
    """
    body = text.split("pub fn mapping", 1)[1].split("pub fn from_id", 1)[0]
    flat = " ".join(body.split())
    parts = flat.split("=>")
    by_hw_id: dict[int, tuple[tuple[str, int], ...]] = {}
    by_pair: dict[tuple[int, int], tuple[tuple[str, int], ...]] = {}
    conditioned: dict[int, tuple[tuple[str, int], ...]] = {}
    for left, right in zip(parts[:-1], parts[1:], strict=False):
        arm = left.split("]")[-1]
        condition, _, tail = arm.partition(" if ")
        hw_ids = [int(number) for number in re.findall(r"\d+", condition)]
        entries = tuple(
            (name.strip(), int(number.strip()))
            for name, number in re.findall(r"(\w+)\s*,\s*(\d+)", right.split("]")[0])
        )
        if not hw_ids or not entries:
            continue  # the `_ => [(NotInstalled, 0)]` arm, and the fn's own signature
        versions = re.findall(r"dsp_version\s*==\s*(\d+)", tail)
        if versions:
            for dsp_version in versions:
                by_pair[(hw_ids[0], int(dsp_version))] = entries
        elif tail.strip():
            conditioned[hw_ids[0]] = entries
        else:
            for hw_id in hw_ids:
                by_hw_id[hw_id] = entries
    return by_hw_id, by_pair, conditioned


class TestTheSourceTableIsUpstreams:
    """The input-source half of ADR 0004 Decision 4, recomputed from upstream's file.

    This is what ``mini-pep.7``'s source control stands on: the Flex HTx (``hw_id`` 32) has five
    sources, the Flex HT (``hw_id`` 31) has *no row at all*, and everything unmapped is
    ``NotInstalled``.  If upstream ever adds a ``31`` row, the test that says "a Flex HT cannot
    change source" starts failing here first - which is the moment the UI's source control should
    stop being locked.
    """

    def test_the_transcription_matches_the_file(self) -> None:
        by_hw_id, by_pair, conditioned = _upstream_source_table(
            UPSTREAM_SOURCE.read_text(encoding="utf-8")
        )
        assert by_hw_id, "could not parse Source::mapping out of the vendored file"
        for hw_id, entries in device.SOURCE_TABLES.items():
            assert by_hw_id.get(hw_id, ()) == entries, f"hw_id {hw_id}"
        for pair, entries in device.SOURCE_TABLE_EXCEPTIONS.items():
            assert by_pair.get(pair, ()) == entries, pair
        # and the rows minirew leaves out are exactly the ones it says it leaves out
        assert set(by_hw_id) == set(device.SOURCE_TABLES), (
            "the whole table is transcribed: a row minirew chose to drop would have to be"
            " explained here, not merely absent"
        )
        assert set(device.SOURCE_TABLE_EXCEPTIONS) == set(by_pair)
        assert conditioned == {}, (
            "an arm keyed on a product_name string appeared upstream; minirew cannot match one"
            " and its transcription must say what it does with it"
        )

    def test_the_upstream_rows_are_still_parsed(self) -> None:
        """A parse that silently stopped finding rows would make the loop above vacuous."""
        by_hw_id, by_pair, conditioned = _upstream_source_table(
            UPSTREAM_SOURCE.read_text(encoding="utf-8")
        )
        assert len(by_hw_id) == 11 and len(by_pair) == 2 and conditioned == {}, (
            list(by_hw_id),
            list(by_pair),
            list(conditioned),
        )
        assert by_hw_id[14] == (
            ("Toslink", 0),
            ("Spdif", 1),
            ("Aesebu", 2),
            ("Rca", 3),
            ("Xlr", 4),
            ("Usb", 5),
            ("Lan", 6),
        )
        assert by_hw_id[1] == (("Spdif", 0), ("Toslink", 1), ("Aesebu", 2))  # the `1 | 4 | 5` arm
        assert by_hw_id[18] == by_hw_id[17]  # and the `17 | 18` arm

    def test_the_flex_htx_row_is_the_five_sources_upstream_lists(self) -> None:
        assert device.source_names(device.DeviceIdentity(32, 115)) == (
            "Analog",
            "Toslink",
            "Spdif",
            "Usb",
            "Hdmi",
        )

    def test_the_flex_ht_has_no_row_and_says_why(self) -> None:
        flex_ht = device.DeviceIdentity(31, 113)
        assert device.source_table(flex_ht) == ()
        access = device.source_access(flex_ht)
        assert access.changeable is False and access.readable is False
        for needle in ("no source table", "NotInstalled", "#698"):
            assert needle in access.reason

    def test_the_unmapped_fallback_is_notinstalled(self) -> None:
        """The arm that makes a Flex HT report ``NotInstalled``: ``_ => &[(NotInstalled, 0)]``."""
        assert "NotInstalled, 0" in UPSTREAM_SOURCE.read_text(encoding="utf-8")
        assert device.source_access(device.DeviceIdentity(99, 99)).selectable == ()

    def test_forcing_the_definition_does_not_conjure_a_table(self) -> None:
        """``--force-kind flexhtx`` changes the *definition*, not the probed ``hw_id``."""
        verdict, _ = device.classify(device.DeviceIdentity(31, 113), "FlexHtx")
        assert verdict == device.VERDICT_FLEX_HT_FORCED
        assert device.source_names(device.DeviceIdentity(31, 113)) == ()

    def test_the_names_are_the_ones_serde_writes(self) -> None:
        """The enum variants, which is what the daemon's OpenAPI enum and its JSON both use."""
        text = UPSTREAM_SOURCE.read_text(encoding="utf-8")
        enum = text.split("pub enum Source {", 1)[1].split("}", 1)[0]
        variants = tuple(line.strip(",").strip() for line in enum.splitlines() if line.strip())
        assert variants == device.SOURCE_NAMES
        for _, entries in device.SOURCE_TABLES.items():
            for name, _ in entries:
                assert name in variants, name
        assert device.SOURCE_NOT_INSTALLED in variants


class TestTheAdrQuotesThisData:
    """The document and the arithmetic cannot disagree, because the document is checked here."""

    def test_the_adr_exists_and_names_the_ticket(self) -> None:
        assert "mini-yyl.6" in ADR_TEXT
        assert "0002-minidsp-transport.md" in ADR_TEXT, "the naming note explains the number"

    def test_the_adr_quotes_the_map_comparison_numbers(self) -> None:
        for needle in ("490", "200", "690"):
            assert needle in ADR_TEXT, f"ADR 0004 no longer states the {needle}"
        assert "PEQ_9_1" in ADR_TEXT and "838" in ADR_TEXT

    def test_the_adr_carries_the_identity_pairs_and_the_limits(self) -> None:
        assert "31 / 113" in ADR_TEXT and "32 / 115" in ADR_TEXT
        assert "--force-kind flexhtx" in ADR_TEXT
        for limit in ("source", "input PEQ", "meter"):
            assert limit in ADR_TEXT

    def test_the_adr_has_the_permission_and_upgrade_sections(self) -> None:
        for heading in ("Decision 5", "Decision 6", "udev", "plugdev", "WRITES_ENABLED"):
            assert heading in ADR_TEXT, heading

    def test_the_adr_carries_the_three_options_and_the_gate(self) -> None:
        for needle in (
            "minidsp-rs daemon",
            "USB HID",
            "XML-only",
            "The gate",
            "volatile",
        ):
            assert needle in ADR_TEXT, needle

    def test_the_identity_constants_are_the_adrs(self) -> None:
        assert (device.FLEX_HT_HW_ID, device.FLEX_HT_DSP_VERSION) == (31, 113)
        assert (device.FLEX_HTX_HW_ID, device.FLEX_HTX_DSP_VERSION) == (32, 115)
        assert (device.FLEX_HTX_HW_ID, device.FLEX_HTX_DSP_VERSION_LEGACY) == (32, 113)
        assert device.OUTPUT_INDEX_OFFSET == 8

    def test_the_write_gate_is_shut(self) -> None:
        assert device.WRITES_ENABLED is False
        assert "0004-minidsp-transport.md" in device.WRITE_GATE_REASON


class TestWhichBoxTheRigIs:
    """The rig's identity is a probe reading, and code, ADR and docs have to agree on it.

    This repo called its own box a Flex HT for as long as the identity came from a file stamp:
    every fixture says ``<dspversion>113</dspversion>``, and issue #698's Flex HT was ``31 / 113``,
    so the two were taken to be the same product. ``minirew device probe`` answers it directly -
    **hw_id 32, dsp_version 115**, firmware MCU 1.91 / DSP 1.14, console 1.2.5 - and the files that
    made the old reading plausible are still vendored here, so which is which gets pinned:
    ``113`` and ``115`` are the *same product* two settings generations apart, and the pair that is
    a different product is ``31``, which no file in this repo came from.
    """

    def test_the_rig_is_the_flex_htx_pair_the_probe_reports(self) -> None:
        assert (device.FLEX_HTX_HW_ID, device.FLEX_HTX_DSP_VERSION) == (32, 115)
        verdict, notes = device.classify(device.DeviceIdentity(32, 115))
        assert verdict == device.VERDICT_FLEX_HTX
        assert notes == (
            "upstream's device matrix matches this box: minidspd needs no --force-kind for it",
        )

    def test_both_settings_generations_of_this_box_are_htx(self) -> None:
        assert device.FLEX_HTX_DSP_VERSIONS == (115, 113)
        assert device.FLEX_HT_DSP_VERSION == device.FLEX_HTX_DSP_VERSION_LEGACY == 113, (
            "the whole mix-up rested on 113 being shared by two products - if that stops being "
            "true, the amendment's explanation of it stops making sense"
        )
        verdict, notes = device.classify(device.DeviceIdentity(32, 113))
        assert verdict == device.VERDICT_FLEX_HTX_LEGACY
        assert any("5c5d91be" in note for note in notes), "say why it is the legacy case"

    def test_the_vendored_files_are_the_two_generations_of_one_box(self) -> None:
        assert dspversion(FACTORY_EXPORT) == ("1.2.5", "115"), (
            "the rig, as console 1.2.5 exports it"
        )
        assert dspversion(FLEX_HT_PRESET) == ("1.1.17", "113"), "the same box, as it was in 2024"
        assert dspversion(UPSTREAM_MAP) == ("1.2.3", "115"), (
            "upstream's own map is the newer generation too, which is why the factory export lines "
            "up with it element for element and the 2024 fixture is the one out of date"
        )
        assert str(device.FLEX_HTX_DSP_VERSION) == dspversion(FACTORY_EXPORT)[1]
        assert str(device.FLEX_HTX_DSP_VERSION_LEGACY) == dspversion(FLEX_HT_PRESET)[1]

    def test_the_adr_and_the_cli_doc_carry_the_probe_identity(self) -> None:
        assert "hw_id 32 / dsp_version 115" in ADR_TEXT, "ADR 0004's amendment has gone missing"
        for verdict in (
            device.VERDICT_FLEX_HTX,
            device.VERDICT_FLEX_HTX_LEGACY,
            device.VERDICT_FLEX_HT_NEEDS_FORCE,
            device.VERDICT_OTHER,
        ):
            assert verdict in ADR_TEXT, f"ADR 0004's Decision 4 table lost the {verdict} row"
        cli = (REPO / "docs" / "cli.md").read_text(encoding="utf-8")
        for verdict in (
            device.VERDICT_FLEX_HTX,
            device.VERDICT_FLEX_HTX_LEGACY,
            device.VERDICT_FLEX_HT_FORCED,
            device.VERDICT_FLEX_HT_NEEDS_FORCE,
            device.VERDICT_OTHER,
        ):
            assert verdict in cli, f"docs/cli.md does not document the {verdict} verdict"

    def test_the_fixture_readme_no_longer_calls_the_rig_a_flex_ht(self) -> None:
        text = (REPO / "tests" / "fixtures" / "README.md").read_text(encoding="utf-8")
        assert "**Flex HTx**" in text and "hw_id 32, dsp_version 115" in text

    def test_the_generated_map_names_the_box_it_came_from(self) -> None:
        """`minirew xml inspect` prints this string, so it had better name the right product."""
        assert json.loads(ADDR_MAP.read_text(encoding="utf-8"))["device"]["model"] == (
            "miniDSP 2x4x9 Flex HTx"
        )
        assert inspect_file(FLEX_HT_PRESET).to_mapping()["device"]["model"] == (
            "miniDSP 2x4x9 Flex HTx"
        )

    def test_the_factory_export_agrees_with_upstreams_map_element_for_element(self) -> None:
        """The three arithmetic claims `data/upstream/README.md` makes about the two new files.

        They are the device-side witness ADR 0004 did not have: the factory export of the rig agrees
        with upstream's own symbol table on every one of its 770 names *and* addresses, contains all
        690 elements of the 2024 preset under the same 490 / shifted-200 split, and its 80 extra
        names are exactly the input PEQ bank - the region a `flexhtx`-forced writer must never touch
        (Decision 4's second limit).
        """
        factory = named_elements(FACTORY_EXPORT)
        upstream = named_elements(UPSTREAM_MAP)
        ours = named_elements(FLEX_HT_PRESET)
        assert len(factory) == len(upstream) == 770 and len(ours) == 690
        assert {n: a for n, a in factory.items() if upstream.get(n) != a} == {}
        exact = {n: a for n, a in ours.items() if factory.get(n) == a}
        shifted = {
            n: a
            for n, a in ours.items()
            if factory.get(n) != a and factory.get(htx_name(n) or "") == a
        }
        assert (len(exact), len(shifted)) == (490, 200)
        extra = sorted(set(factory) - set(ours))
        assert len(extra) == 200, "the 9..16 half of the output families"
        assert sum(1 for n in extra if n.startswith("PEQ_")) == 80, extra[:5]
        # ...and the trap: PEQ_1_1 means output 1's first slot in the old file and input 1's in the
        # new one, while output 1's slot moved name (PEQ_9_1) and kept its word.
        assert factory["PEQ_1_1"] == 1656 and ours["PEQ_1_1"] == 838
        assert factory["PEQ_9_1"] == ours["PEQ_1_1"], "the output bank moved name, not address"


def test_the_addr_map_and_the_fixture_agree_on_the_word_space() -> None:
    """The map JSON this repo generates is about the same file the comparison uses."""
    manifest: dict[str, Any] = json.loads(ADDR_MAP.read_text(encoding="utf-8"))
    assert manifest["device"]["dspversion"] == "113"
    assert manifest["device"]["settings_defn"] == "2.0"
    assert manifest["word_space"]["elements"] == 690
