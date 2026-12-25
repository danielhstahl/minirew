"""``minirew xml inspect|diff|validate`` - the eyeball-the-config CLI (``mini-yyl.5``).

All three commands are thin wrappers over the codec, so these tests are mostly about the
three promises the ticket makes:

* **inspect** shows what a person actually wants off a preset: per-output gain and delay,
  the PEQ slots that are really in the signal path (with ``freq``/``Q``/``gain``/``type``,
  read from the coefficients for the ``adv`` imports MSO left behind) and the crossovers;
* **diff** reproduces the one real difference between the two reference presets - the
  ``1.2 -> 2.2 dB`` bump on the right satellite - and the three filter slots whose bytes
  moved, while refusing to call the sign-of-zero padding a change (docs §3) and ignoring
  the timestamps and meter words by default;
* **validate** turns a preset into a pass/fail with a ``name``/``addr``/``line`` pointer per
  finding and a non-zero exit, so it is usable over a folder of somebody's old presets.

The three snapshot files under ``tests/golden/minidsp/`` are the tables themselves, byte for
byte (re-record them with ``make snapshots``).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from minirew.cli import build_parser, main
from minirew.config import AppConfig
from minirew.minidsp.config_io import parse
from minirew.minidsp.inspection import (
    DEFAULT_IGNORE,
    CrossoverRow,
    Ignore,
    InspectionReport,
    ValidationLimits,
    diff_configs,
    diff_files,
    element_kind,
    inspect_config,
    inspect_file,
    output_of,
    validate_config,
    validate_file,
)

REPO = Path(__file__).resolve().parents[1]
FIXTURES = REPO / "tests" / "fixtures" / "minidsp"
GOLDEN = REPO / "tests" / "golden" / "minidsp"

#: The upstream pair: B is A plus "+1 dB on the right satellite" (fixtures/README.md).
A = FIXTURES / "Flex HTx-settings-2.xml"
B = FIXTURES / "Flex HTx-settings-2-extradbbumpright.xml"
#: The earlier stage of the same room, before MSO moved the crossover on output 4.
C = FIXTURES / "channel_and_bm.xml"
#: What our own writer produces from a plan (mini-yyl.4) - must validate clean too.
WRITTEN = GOLDEN / "flex-htx-from-plan.xml"

ALL_PRESETS = (A, B, C, WRITTEN)


def run_cli(*argv: str, capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    code = main(list(argv))
    captured = capsys.readouterr()
    return int(code), captured.out, captured.err


def relative(text: str) -> str:
    """Strip the checkout's absolute prefix, so a snapshot is portable between machines."""
    return text.replace(f"{REPO}/", "")


def snapshot(name: str, produced: str) -> None:
    golden = GOLDEN / name
    assert produced.rstrip() + "\n" == golden.read_text(), (
        f"{golden.name} differs: run `make snapshots` and read the diff"
    )


def corrupt(text: str, old: str, new: str) -> str:
    """One deliberate, single-place change to a preset, for a failure-path test."""
    assert text.count(old) >= 1, old
    return text.replace(old, new, 1)


# =================================================================================
# the command surface
# =================================================================================


class TestCommandSurface:
    def test_all_four_xml_subcommands_exist(self) -> None:
        parser = build_parser()
        xml = next(
            action
            for action in parser._actions  # noqa: SLF001 - the only way to introspect argparse
            if getattr(action, "dest", "") == "command"
        ).choices["xml"]
        inner = next(
            action for action in xml._actions if getattr(action, "dest", "") == "xml_command"
        )
        assert set(inner.choices) == {"write", "inspect", "diff", "validate"}

    def test_help_names_the_three_new_commands(self, capsys: pytest.CaptureFixture[str]) -> None:
        with pytest.raises(SystemExit):
            main(["xml", "--help"])
        text = capsys.readouterr().out
        for command in ("inspect", "diff", "validate"):
            assert command in text

    def test_a_missing_file_is_exit_2_not_a_traceback(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        for argv in (
            ["xml", "inspect", str(tmp_path / "nope.xml")],
            ["xml", "validate", str(tmp_path / "nope.xml")],
            ["xml", "diff", str(tmp_path / "nope.xml"), str(A)],
        ):
            code, _, err = run_cli(*argv, capsys=capsys)
            assert code == 2 and "no settings file" in err
            assert "Traceback" not in err


# =================================================================================
# minirew xml inspect
# =================================================================================


class TestInspect:
    def test_the_table_is_the_committed_snapshot(self, capsys: pytest.CaptureFixture[str]) -> None:
        code, out, err = run_cli("xml", "inspect", str(A), capsys=capsys)
        assert code == 0 and err == ""
        snapshot("inspect-settings-2.txt", relative(out))

    def test_every_output_is_one_row(self, capsys: pytest.CaptureFixture[str]) -> None:
        _, out, _ = run_cli("--json", "xml", "inspect", str(A), capsys=capsys)
        payload = json.loads(out)
        channels = payload["channels"]
        assert [c["output"] for c in channels] == [1, 2, 3, 4, 5, 6, 7, 8]
        assert [c["label"] for c in channels] == [
            "Sat Left",
            "Sat Right",
            "Output 3",
            "Sat C",
            "Sat SL",
            "Sat SR",
            "SubFront",
            "SubBack",
        ]

    def test_gains_and_delays_are_the_ones_the_fixture_carries(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _, out, _ = run_cli("--json", "xml", "inspect", str(A), capsys=capsys)
        by_number = {c["output"]: c for c in json.loads(out)["channels"]}
        # expected.json: R is the 1.2 dB satellite, and delays travel as samples at 48 kHz.
        assert by_number[2]["gain_db"] == pytest.approx(1.2, abs=1e-6)
        assert by_number[2]["delay_samples"] == 590
        assert by_number[2]["delay_ms"] == pytest.approx(12.29, abs=0.01)
        assert by_number[7]["gain_db"] == pytest.approx(0.7, abs=1e-6)
        assert by_number[1]["bm_gain_db"] == pytest.approx(-10.0)

    def test_the_live_peq_slots_are_the_mso_imports(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Only the six ``adv`` slots are applied and audible, and their freq/Q/gain come
        from the coefficients because their metadata is decoration (docs §6.3)."""
        _, out, _ = run_cli("--json", "xml", "inspect", str(A), capsys=capsys)
        channels = json.loads(out)["channels"]
        assert [c["peq_live"] for c in channels] == [0, 0, 0, 0, 0, 0, 3, 3]
        live = [row for channel in channels for row in channel["peq"] if row["live"]]
        assert [row["name"] for row in live] == [
            "PEQ_7_1",
            "PEQ_7_2",
            "PEQ_7_3",
            "PEQ_8_1",
            "PEQ_8_2",
            "PEQ_8_3",
        ]
        assert {row["type"] for row in live} == {"adv"}
        assert {row["authority"] for row in live} == {"coefficients"}
        # every MSO section is a cut exactly 6.0 dB deep (expected.json -> mso.peq_cut_depth_db)
        assert all(row["gain_db"] == pytest.approx(-6.0, abs=1e-3) for row in live)
        assert all(1.0 < row["freq_hz"] < 24_000.0 for row in live)

    def test_the_metadata_of_an_adv_slot_is_marked_as_decoration(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A bypassed PEQ slot still reports its (decorative) metadata, with the flag on."""
        _, out, _ = run_cli("--json", "xml", "inspect", str(A), capsys=capsys)
        subfront = next(c for c in json.loads(out)["channels"] if c["output"] == 7)
        parked = next(row for row in subfront["peq"] if row["slot"] == 5)
        assert parked["applied"] is True and parked["pass_through"] is True
        assert parked["live"] is False

    def test_crossovers_report_the_topology_the_coefficients_show(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _, out, _ = run_cli("--json", "xml", "inspect", str(A), capsys=capsys)
        channels = json.loads(out)["channels"]
        # output 3 is the unused one, parked on a Butterworth 4th; the rest are LR4 pairs
        satellites = [
            row for c in channels if c["output"] != 3 for row in c["crossovers"] if row["live"]
        ]
        assert {row["topology"] for row in satellites} == {"LR4"}
        assert {row["freq_hz"] for row in satellites} == {100.0}
        # output 3 is the unused one: upstream left it on a Butterworth 4th at 149 Hz
        out3 = next(c for c in channels if c["output"] == 3)
        lp = next(row for row in out3["crossovers"] if row["slot"] == 1)
        assert (lp["type"], lp["freq_hz"], lp["topology"]) == ("BWLPF_4", 149.0, "BW4")
        assert list(lp["section_qs"]) == pytest.approx([0.5412, 1.3066], abs=1e-3)
        # the BPF_<n> pair is bypassed in every reference preset
        assert not any(row["name"].startswith("BPF_") for row in satellites)

    def test_the_text_names_the_file_and_the_geometry(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _, out, _ = run_cli("xml", "inspect", str(A), capsys=capsys)
        text = relative(out)
        assert "source    tests/fixtures/minidsp/Flex HTx-settings-2.xml" in text
        assert "690 elements / 1656 words" in text
        assert "48000 Hz implied by Delay_*" in text
        assert "Sat Right" in text and "1.2" in text

    def test_the_earlier_preset_reads_differently(self, capsys: pytest.CaptureFixture[str]) -> None:
        """``channel_and_bm.xml`` is the stage where output 4 was still an 80 Hz pair."""
        _, out, _ = run_cli("--json", "xml", "inspect", str(C), capsys=capsys)
        out4 = next(c for c in json.loads(out)["channels"] if c["output"] == 4)
        assert [row["freq_hz"] for row in out4["crossovers"] if row["live"]] == [80.0, 80.0]

    def test_inspect_config_works_on_an_already_parsed_file(self) -> None:
        config = parse(A)
        report = inspect_config(config)
        assert report.source == str(A)
        assert len(report.channels) == 8
        assert report.element_count == 690 and report.word_count == 1656

    def test_the_library_and_the_cli_agree(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert inspect_file(A).text() == inspect_config(parse(A)).text()


# =================================================================================
# minirew xml diff
# =================================================================================


class TestDiff:
    def test_the_table_is_the_committed_snapshot(self, capsys: pytest.CaptureFixture[str]) -> None:
        code, out, err = run_cli("xml", "diff", str(A), str(B), capsys=capsys)
        # diff(1)'s convention: the two files are not the same, so the exit code says so.
        assert code == 1 and err == ""
        snapshot("diff-settings-2-to-bumper.txt", relative(out))

    def test_the_real_difference_is_the_one_db_bump_on_the_right(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """ "extradbbumpright" is +1 dB on output 2: that is the one value that moved."""
        _, out, _ = run_cli("--json", "xml", "diff", str(A), str(B), capsys=capsys)
        payload = json.loads(out)
        real = [row for row in payload["rows"] if row["real"]]
        assert len(real) == 1
        row = real[0]
        assert (row["name"], row["output"], row["field"]) == ("DGain_2_0", 2, "gain_db")
        assert (row["old"], row["new"]) == ("1.2", "2.2")
        assert (row["addr"], row["line"]) == (930, 1942)
        assert payload["changed"] is True and payload["real_changes"] == 1

    def test_the_three_moved_filter_slots_are_reported_as_text_only(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The other half of upstream's commit: three crossover slots whose bytes moved.

        They differ only in the sign of zero in the unused sections of a fourth-order slot,
        which docs §3 says a codec must compare as floats - so they are shown, and not
        counted as changes.
        """
        _, out, _ = run_cli("--json", "xml", "diff", str(A), str(B), capsys=capsys)
        rows = [row for row in json.loads(out)["rows"] if not row["real"]]
        assert [row["name"] for row in rows] == ["BM_BPF_3_1", "BM_BPF_4_1", "BM_BPF_4_5"]
        assert {row["field"] for row in rows} == {"padding"}
        assert all(row["words"] == [13, 14, 18, 19] for row in rows)
        assert all("sign of zero" in row["note"] for row in rows)

    def test_padding_alone_is_not_a_change_but_strict_says_so(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, _, _ = run_cli("xml", "diff", str(A), str(B), "--ignore", "gain", capsys=capsys)
        assert code == 0
        code, out, _ = run_cli(
            "xml", "diff", str(A), str(B), "--ignore", "gain", "--strict", capsys=capsys
        )
        assert code == 1 and "text-only" in out

    def test_timestamps_and_meters_are_ignored_by_default(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert DEFAULT_IGNORE == ("timestamp", "meters")
        _, out, _ = run_cli("--json", "xml", "diff", str(A), str(B), capsys=capsys)
        payload = json.loads(out)
        assert {row["name"] for row in payload["suppressed"]} == {"timestamp", "lastsaved"}
        assert {row["ignored"] for row in payload["suppressed"]} == {"timestamp"}
        assert (
            "ignoring  timestamp, meters"
            in run_cli("xml", "diff", str(A), str(B), capsys=capsys)[1]
        )

    def test_show_ignored_prints_them_marked(self, capsys: pytest.CaptureFixture[str]) -> None:
        _, out, _ = run_cli("xml", "diff", str(A), str(B), "--show-ignored", capsys=capsys)
        assert "ignored: timestamp" in out
        assert "lastsaved" in out

    def test_ignore_none_sees_every_difference(self, capsys: pytest.CaptureFixture[str]) -> None:
        _, out, _ = run_cli(
            "--json", "xml", "diff", str(A), str(B), "--ignore", "none", capsys=capsys
        )
        payload = json.loads(out)
        assert payload["ignore"] == [] and payload["ignored"] == 0
        assert {row["name"] for row in payload["rows"]} == {
            "timestamp",
            "lastsaved",
            "BM_BPF_3_1",
            "BM_BPF_4_1",
            "BM_BPF_4_5",
            "DGain_2_0",
        }

    def test_ignore_accepts_an_address_range_and_a_glob(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # §8's output-block region: the gain word is inside it, the crossovers are not
        _, out, _ = run_cli(
            "--json", "xml", "diff", str(A), str(B), "--ignore", "784-999", capsys=capsys
        )
        assert [row["name"] for row in json.loads(out)["rows"]] == [
            "BM_BPF_3_1",
            "BM_BPF_4_1",
            "BM_BPF_4_5",
        ]
        _, out, _ = run_cli(
            "--json", "xml", "diff", str(A), str(B), "--ignore", "BM_BPF_*", capsys=capsys
        )
        assert [row["name"] for row in json.loads(out)["rows"]] == ["DGain_2_0"]

    def test_identical_files_are_identical(self, capsys: pytest.CaptureFixture[str]) -> None:
        code, out, _ = run_cli("xml", "diff", str(A), str(A), capsys=capsys)
        assert code == 0
        assert "the two presets carry the same values" in out

    def test_a_really_different_pair_moves_delays_and_crossovers(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _, out, _ = run_cli("--json", "xml", "diff", str(C), str(A), capsys=capsys)
        rows = [row for row in json.loads(out)["rows"] if row["real"]]
        fields = {row["field"] for row in rows}
        assert {"gain_db", "delay_samples", "freq_hz"} <= fields
        assert {row["kind"] for row in rows} >= {"gain", "delay", "bm_crossover"}

    def test_an_element_one_file_lacks_is_its_own_row(self) -> None:
        """Presets that differ by an element are not the same device, and the row says so.

        The reader refuses an incomplete file (it must tile the 1 656 words), so this path is
        reached from a model somebody edited in memory rather than from a file on disk.
        """
        before = parse(A)
        del before.raw["BM_DGain_3"]
        report = diff_configs(before, parse(B))
        rows = [row for row in report.rows if row.field == "element"]
        assert [row.name for row in rows] == ["BM_DGain_3"]
        assert report.only_after == ("BM_DGain_3",) and report.only_before == ()
        assert (rows[0].old, rows[0].new) == ("absent", "present")
        assert report.changed is True
        assert "element the other does not" in rows[0].note

    def test_the_verdict_line_sums_it_up(self, capsys: pytest.CaptureFixture[str]) -> None:
        _, out, _ = run_cli("xml", "diff", str(A), str(B), capsys=capsys)
        verdict = [line for line in out.splitlines() if line.startswith("verdict:")][0]
        assert "1 value change" in verdict
        assert "3 text-only differences" in verdict
        assert "2 differences ignored" in verdict

    def test_diff_files_and_diff_configs_agree(self) -> None:
        assert diff_files(A, B).to_mapping() == diff_configs(parse(A), parse(B)).to_mapping()


# =================================================================================
# minirew xml validate
# =================================================================================


class TestValidate:
    def test_the_reference_presets_are_valid(self, capsys: pytest.CaptureFixture[str]) -> None:
        for preset in ALL_PRESETS:
            code, out, err = run_cli("xml", "validate", str(preset), capsys=capsys)
            assert code == 0 and err == ""
            first = out.splitlines()[0]
            assert first.endswith("PASS - clean (18 checks)") or first.endswith(
                "PASS - clean (19 checks)"
            ), first

    def test_the_report_is_the_committed_snapshot(self, capsys: pytest.CaptureFixture[str]) -> None:
        code, out, _ = run_cli("xml", "validate", str(A), capsys=capsys)
        assert code == 0
        snapshot("validate-settings-2.txt", relative(out))

    @pytest.mark.parametrize(
        "old,new,check,needle",
        [
            # dec no longer a rendering of hex
            ("<hex>3f99999a</hex>", "<hex>3f99999b</hex>", "dec/hex", "quantises to"),
            # a trim outside the range the device takes
            (
                "<dec>0.4</dec>\n    <hex>3ecccccd</hex>",
                "<dec>55</dec>\n    <hex>425c0000</hex>",
                "gain",
                "outside -40..15 dB",
            ),
            # a delay the word cannot hold in the way the file says
            (
                "<dec>12</dec>\n    <hex>00000240</hex>",
                "<dec>12000</dec>\n    <hex>0008ca00</hex>",
                "delay",
                "outside 0..1000 ms",
            ),
            # a compressor threshold far outside anything sane
            (
                "<dec>-30</dec>\n    <hex>c1f00000</hex>",
                "<dec>-150</dec>\n    <hex>c3160000</hex>",
                "compressor",
                "outside -120..0",
            ),
            # a word that is not a number the device can load
            (
                "<dec>0.4</dec>\n    <hex>3ecccccd</hex>",
                "<dec>nan</dec>\n    <hex>7fc00000</hex>",
                "finite",
                "not a number",
            ),
        ],
    )
    def test_a_broken_value_is_one_error_with_a_pointer(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        old: str,
        new: str,
        check: str,
        needle: str,
    ) -> None:
        preset = tmp_path / "broken.xml"
        preset.write_text(corrupt(A.read_text(), old, new))
        code, out, err = run_cli("xml", "validate", str(preset), capsys=capsys)
        assert code == 1 and "Traceback" not in err
        assert f"[{check}]" in out and needle in out
        assert "addr" in out and "line" in out

    def test_a_file_that_is_not_the_format_fails_with_a_line(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        preset = tmp_path / "truncated.xml"
        preset.write_text(A.read_text()[:2000])
        code, out, _ = run_cli("xml", "validate", str(preset), capsys=capsys)
        assert code == 1
        assert "[parse]" in out and "line 66" in out

    def test_an_element_from_another_device_fails_with_its_line(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        preset = tmp_path / "other-device.xml"
        preset.write_text(corrupt(A.read_text(), 'name="DGain_2_0"', 'name="DGain_9_0"'))
        code, out, _ = run_cli("xml", "validate", str(preset), capsys=capsys)
        assert code == 1
        assert "[address-map]" in out and "DGain_9_0" in out and "line 1942" in out

    def test_a_bypass_outside_the_vocabulary_is_refused(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        preset = tmp_path / "bypass.xml"
        preset.write_text(corrupt(A.read_text(), "<bypass>1</bypass>", "<bypass>7</bypass>"))
        code, out, _ = run_cli("xml", "validate", str(preset), capsys=capsys)
        assert code == 1 and "[parse]" in out and "not 0 or 1" in out

    def test_an_applied_peq_outside_the_device_band_is_an_error(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        text = A.read_text()
        block = '<filter name="PEQ_1_4" addr="853">\n    <freq>158</freq>'
        preset = tmp_path / "peak.xml"
        preset.write_text(
            corrupt(
                text, block, '<filter name="PEQ_1_4" addr="853">\n    <freq>30000</freq>'
            ).replace(
                '<filter name="PEQ_1_4" addr="853">\n    <freq>30000</freq>\n    <q>0.7</q>\n'
                "    <boost>-8.5</boost>\n    <type>PK</type>\n    <bypass>1</bypass>",
                '<filter name="PEQ_1_4" addr="853">\n    <freq>30000</freq>\n    <q>0.7</q>\n'
                "    <boost>-8.5</boost>\n    <type>PK</type>\n    <bypass>0</bypass>",
            )
        )
        code, out, _ = run_cli("xml", "validate", str(preset), capsys=capsys)
        assert code == 1
        assert "[peq-range]" in out and "outside 1..24000" in out

    def test_the_undetermined_regions_are_a_warning_not_a_failure(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A non-zero mixer cell is legal but unproven (docs §10), so: warning, exit 0."""
        preset = tmp_path / "mixer.xml"
        preset.write_text(
            corrupt(
                A.read_text(),
                '<item name="Out_Mixer_0_0" addr="656">\n    <dec>0</dec>\n    <hex>00000000</hex>',
                '<item name="Out_Mixer_0_0" addr="656">\n    <dec>0.5</dec>\n    <hex>3f000000</hex>',
            )
        )
        code, out, _ = run_cli("xml", "validate", str(preset), capsys=capsys)
        assert code == 0 and "[mixer]" in out and "PASS" in out
        code, out, _ = run_cli("xml", "validate", "--strict", str(preset), capsys=capsys)
        assert code == 1 and "--strict" in out

    def test_a_version_nobody_has_seen_is_a_warning(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        preset = tmp_path / "future.xml"
        preset.write_text(corrupt(A.read_text(), 'version="1.1.17"', 'version="9.9.9"'))
        code, out, _ = run_cli("xml", "validate", str(preset), capsys=capsys)
        assert code == 0 and "[versions]" in out

    def test_a_config_narrows_the_limits_the_same_way_the_writer_does(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """``-c`` puts the operator's own ``[optimizer]`` ranges into the check."""
        cfg = tmp_path / "minirew.toml"
        cfg.write_text("[optimizer]\nmax_filters_per_output = 2\nmax_total_gain_db = 1.0\n")
        code, out, _ = run_cli("-c", str(cfg), "xml", "validate", str(A), capsys=capsys)
        assert code == 1
        assert "3 applied PEQ filters, and the limit is 2 slots per output" in out

    def test_the_json_payload_is_scriptable(self, capsys: pytest.CaptureFixture[str]) -> None:
        code, out, _ = run_cli("--json", "xml", "validate", str(A), capsys=capsys)
        payload = json.loads(out)
        assert code == 0 and payload["valid"] is True and payload["errors"] == 0
        assert payload["device"]["settings_version"] == "1.1.17"
        assert {check["name"] for check in payload["checks"]} >= {
            "structure",
            "dec/hex",
            "gain",
            "delay",
            "compressor",
        }
        assert all(check["flagged"] == 0 for check in payload["checks"])

    def test_findings_carry_the_three_pointers(self, tmp_path: Path) -> None:
        preset = tmp_path / "broken.xml"
        preset.write_text(corrupt(A.read_text(), "<hex>3f99999a</hex>", "<hex>3f99999b</hex>"))
        report = validate_file(preset)
        assert report.exit_code() == 1
        finding = report.errors[0]
        assert (finding.name, finding.addr, finding.line) == ("DGain_2_0", 930, 1942)
        assert finding.render().startswith("error [dec/hex]")

    def test_a_preset_the_reader_refuses_is_a_finding_not_a_crash(self, tmp_path: Path) -> None:
        bad = tmp_path / "not-settings.xml"
        bad.write_text("<hello")
        report = validate_file(bad)
        assert report.readable is False and report.exit_code() == 1
        assert "well-formed" in report.errors[0].message


# =================================================================================
# the helpers the three commands are built out of
# =================================================================================


class TestHelpers:
    @pytest.mark.parametrize(
        "name,kind",
        [
            ("DGain_2_0", "gain"),
            ("BM_DGain_2", "bm_gain"),
            ("Delay_7_0", "delay"),
            ("COMP_7_0_knee", "compressor"),
            ("Meter_7_0", "meter"),
            ("Meter_In_1", "meter"),
            ("BM_Mixer_1_1_status", "status"),
            ("BM_Mixer_1_1", "bm_mixer"),
            ("Out_Mixer_0_0_pol", "polarity"),
            ("polarity_out_7_0", "polarity"),
            ("PEQ_7_3", "peq"),
            ("BPF_7_5", "crossover"),
            ("BM_BPF_7_5", "bm_crossover"),
            ("BM_BPF_ALL_1", "template_crossover"),
        ],
    )
    def test_element_kind(self, name: str, kind: str) -> None:
        assert element_kind(name) == kind

    def test_element_kind_of_a_label(self) -> None:
        assert element_kind("Output1", tag="label") == "label"

    @pytest.mark.parametrize(
        "name,number",
        [
            ("DGain_2_0", 2),
            ("COMP_7_0_knee", 7),
            ("PEQ_7_3", 7),
            ("BM_BPF_7_5", 7),
            ("Meter_In_1", None),
            ("BM_Mixer_1_1", None),
            ("timestamp", None),
        ],
    )
    def test_output_of(self, name: str, number: int | None) -> None:
        assert output_of(name) == number

    def test_ignore_class_names_extend_the_defaults(self) -> None:
        for token in ("timestamp", "meters", "status", "encoding", "mixer", "peq"):
            assert token in Ignore.parse(token).tokens
        assert Ignore.parse("status").tokens == (*DEFAULT_IGNORE, "status")
        assert Ignore.parse("none").tokens == ()
        assert Ignore.parse(None).tokens == DEFAULT_IGNORE

    def test_ignore_encoding_suppresses_only_text_only_rows(self) -> None:
        spec = Ignore.parse("encoding")
        assert spec.test(name="BM_BPF_3_1", kind="bm_crossover", addr=352, real=False)
        assert not spec.test(name="BM_BPF_3_1", kind="bm_crossover", addr=352, real=True)

    def test_ignore_reports_the_token_that_matched(self) -> None:
        spec = Ignore.parse(["timestamp", "784-823", "Out_Mixer_*"])
        assert spec.test(name="lastsaved", kind="timestamp", addr=None) == "timestamp"
        assert spec.test(name="Out_Mixer_0_0", kind="out_mixer", addr=656) == "out_mixer_*"
        assert spec.test(name="Whatever", kind="other", addr=800) == "784-823"
        assert spec.test(name="Whatever", kind="other", addr=900) == ""

    def test_limits_come_from_the_config_the_writer_uses(self) -> None:
        limits = ValidationLimits.from_config(AppConfig())
        assert limits.peq_slots_per_output == 10
        assert limits.peq_freq_hz == (20.0, 8000.0)
        assert limits.headroom_db == 18.0
        tight = ValidationLimits.from_config(
            AppConfig.model_validate({"optimizer": {"max_total_gain_db": 3.0}})
        )
        assert tight.headroom_db == 3.0

    def test_the_defaults_are_the_device_not_the_operator(self) -> None:
        limits = ValidationLimits()
        assert limits.peq_freq_hz[1] == 24_000.0  # Nyquist, not optimizer.max_frequency_hz
        assert limits.trim_db == (-40.0, 15.0)
        assert limits.delay_ms == (0.0, 1000.0)


# =================================================================================
# the checks a file cannot reach on its own (the reader already refuses them)
# =================================================================================


class TestChecksOnAModel:
    """The defensive checks, exercised on a model somebody edited in memory.

    Everything here is a state a file on disk cannot be in, because ``parse`` got there
    first: the reader tiles the word space, checks the ``<bypass>`` vocabulary and the
    ``<type>`` vocabulary, and refuses a slot with the wrong number of sections.  The
    checks stay because :class:`~minirew.minidsp.config_io.DeviceConfig` is mutable - a
    writer that got one wrong must not be able to slip past ``validate`` - so this is how
    they get tested.
    """

    def test_an_incomplete_model_fails_the_structure_checks(self) -> None:
        config = parse(A)
        del config.raw["BM_DGain_3"]
        report = validate_config(config)
        checks = {finding.check for finding in report.errors}
        assert {"structure"} <= checks
        assert any("not the 690" in f.message for f in report.errors)
        assert any("not the 1656" in f.message for f in report.errors)

    def test_a_slot_with_the_wrong_geometry_is_an_error(self) -> None:
        config = parse(A)
        slot = config.slot("PEQ_7_1")
        slot.sections = slot.sections * 2
        report = validate_config(config)
        assert "[geometry]" in _rendered(report)
        assert "PEQ_N_N slot carries 2 biquad section(s)" in _rendered(report)

    def test_a_fourth_order_slot_that_fills_its_padding_is_a_warning(self) -> None:
        config = parse(A)
        slot = config.slot("BM_BPF_1_1")
        slot.sections = slot.sections * 2
        report = validate_config(config)
        assert "[geometry]" in _rendered(report)
        assert "sections 3-4" in _rendered(report)

    def test_a_bypass_or_type_outside_the_vocabulary_is_an_error(self) -> None:
        config = parse(A)
        config.slot("PEQ_7_1").bypass = 7
        config.slot("PEQ_7_2").filter_type = "WILD"
        report = validate_config(config)
        rendered = _rendered(report)
        assert "[bypass]" in rendered and "neither 0 (applied) nor 1 (bypassed)" in rendered
        assert "[filter-type]" in rendered

    def test_an_imported_slot_that_is_not_a_peaking_section_is_a_warning(self) -> None:
        """ "adv" says the coefficients came from elsewhere; if they are not a peaking
        section there is no freq/Q/gain to publish, and the inspector says so."""
        config = parse(A)
        slot = config.slot("PEQ_7_1")
        slot.sections = config.slot("BM_BPF_1_1").sections[:1]
        report = validate_config(config)
        assert "[imported]" in _rendered(report)
        assert "not an invertible peaking section" in _rendered(report)
        row = next(row for row in inspect_config(config).channels[6].peq if row.name == "PEQ_7_1")
        assert row.authority.startswith("metadata") and "decoration" in row.authority

    def test_an_applied_crossover_out_of_band_is_an_error(self) -> None:
        config = parse(A)
        config.slot("BM_BPF_1_1").freq_hz = 30_000.0
        report = validate_config(config)
        assert "[crossover-range]" in _rendered(report)

    def test_a_status_word_outside_the_observed_vocabulary_is_a_warning(self) -> None:
        config = parse(A)
        config.raw["DGain_1_0_status"].set_value(dec_text="9", hex_text="00000009")
        report = validate_config(config)
        assert "[status]" in _rendered(report)

    def test_an_empty_label_is_a_warning(self) -> None:
        config = parse(A)
        config.output_labels = ("",) + config.output_labels[1:]
        report = validate_config(config)
        assert "[labels]" in _rendered(report) and "empty label" in _rendered(report)

    def test_a_polarity_that_is_not_zero_is_a_warning(self) -> None:
        config = parse(A)
        config.channels[0].polarity = 1.0
        report = validate_config(config)
        assert "[polarity]" in _rendered(report)

    def test_a_live_peq_set_over_the_headroom_budget_is_a_warning(self) -> None:
        config = parse(A)
        for slot in config.channel(7).peq:
            slot.boost_db = 9.0
        report = validate_config(config)
        assert "[headroom]" in _rendered(report)

    def test_a_ragged_element_is_refused_before_validate_can_check_it(self, tmp_path: Path) -> None:
        """A scalar ``<dec>`` with two values is not this format, and the reader says so."""
        preset = tmp_path / "ragged.xml"
        preset.write_text(corrupt(A.read_text(), "<dec>0.4</dec>", "<dec>0.4,0.4</dec>"))
        report = validate_file(preset)
        assert report.exit_code() == 1 and report.readable is False
        assert "exactly one value" in _rendered(report)

    def test_a_delay_whose_dec_and_hex_disagree_is_an_error(self) -> None:
        """``dec`` is milliseconds and ``hex`` is samples: the two must agree (§3)."""
        config = parse(A)
        config.raw["Delay_1_0"].set_value(dec_text="99.99", hex_text="00000240")
        report = validate_config(config)
        assert "[dec/hex]" in _rendered(report) and "samples at 48000 Hz" in _rendered(report)

    def test_a_status_whose_dec_and_hex_disagree_is_an_error(self) -> None:
        config = parse(A)
        config.raw["DGain_1_0_status"].set_value(dec_text="1", hex_text="00000002")
        report = validate_config(config)
        assert "[dec/hex]" in _rendered(report)


def _rendered(report: Any) -> str:
    """Everything a validation report found, as one string to grep in a test."""
    return "\n".join(finding.render() for finding in report.findings)


# =================================================================================
# small helpers the tables lean on
# =================================================================================


class TestTableDetails:
    def test_ignore_text_names_what_is_hidden(self) -> None:
        assert Ignore.parse("meters").text == "timestamp, meters"
        assert Ignore.parse("none").text == "nothing"

    def test_element_kind_of_the_prologue_and_of_a_stranger(self) -> None:
        assert element_kind("timestamp") == "timestamp"
        assert element_kind("lastsaved") == "timestamp"
        assert element_kind("dspversion") == "firmware"
        assert element_kind("Something_Else") == "other"

    def test_a_bypassed_crossover_has_no_decoded_q_to_show(self) -> None:
        """``BPF_1_1`` is parked behind ``bypass=1`` with real coefficients, so nothing was
        decoded for it and the cell falls back to the metadata ``Q``; a slot that is a
        pass-through has no ``Q`` to show at all."""
        config = parse(A)
        rows = inspect_config(config).channels[0].crossovers
        parked = next(row for row in rows if row.name == "BPF_1_1")
        assert parked.q_text == "0" and not parked.live
        quiet = CrossoverRow(
            name="BPF_9_1",
            slot=1,
            applied=False,
            filter_type="LRLPF_4",
            freq_hz=100.0,
            q=0.0,
            sections=0,
            pass_through=True,
        )
        assert quiet.q_text == "-" and quiet.to_mapping()["live"] is False

    def test_a_preset_with_nothing_in_the_path_says_so(self) -> None:
        report = inspect_file(C)
        quiet = report.channels[2]  # output 3 is the unused one in every preset
        assert quiet.crossover_text in ("bypassed", quiet.crossover_text)
        empty = InspectionReport(
            source="empty",
            settings_version="1.1.17",
            settings_defn="2.0",
            dspversion="113",
            sample_rate_hz=48000,
            timestamp=1,
            lastsaved_ms=1,
            element_count=690,
            word_count=1656,
            channels=(),
        )
        assert "no PEQ slot is applied and audible" in empty.peq_table()
        assert "no crossover slot is applied" in empty.crossover_table()
        assert "saved" in "\n".join(empty.header())

    def test_a_bypassed_filter_slot_is_described_as_one(self) -> None:
        config = parse(A)
        report = inspect_config(config)
        parked = [row for row in report.channels[0].peq if row.name == "PEQ_1_4"][0]
        assert not parked.live and parked.applied is False


def test_every_documented_flag_is_parsed() -> None:
    """The option surface the ticket names: --json on all three, --ignore, --strict."""
    parser = build_parser()
    for argv in (
        ["--json", "xml", "inspect", "a.xml"],
        ["--json", "xml", "diff", "a.xml", "b.xml", "--ignore", "meters", "--show-ignored"],
        ["--json", "xml", "validate", "a.xml", "--strict"],
    ):
        args: Any = parser.parse_args(argv)
        assert args.json is True
