"""Reading and writing REW's measurement exports (``mini-lu3.9``).

``src/minirew/parsers/importers.py`` is the codec that lets the optimizer work on data the
user already has: the text file REW writes from *Export... -> Measurement data*.  The tests
here are the contract for every part of that sentence:

* the header block is parsed *and* preserved - the version, the smoothing, the timing note and
  every ``Key: value`` line, with the unrecognised ones kept rather than dropped;
* the numbers map onto a real :class:`~minirew.transfer.TransferFunction`, phase and all, and
  a magnitude-only export maps onto one without phase;
* the codec is tolerant of the things people do to these files by hand (comment spacers, a
  BOM, ``\\r\\n``, a stray prose line) and refuses the things that would silently corrupt a
  fit (a repeated frequency);
* **the round trip is byte-exact** for the vendored REW exports in ``tests/fixtures/rew`` -
  which is the acceptance criterion, and the property that makes "give it back to REW to plot"
  true rather than aspirational;
* a folder of them imports as one session: names mapped onto rig channels and seats, junk
  files skipped with a reason, and nothing imported at all treated as an error.

The vendored files are real measurements of a real room (see
``tests/fixtures/README.md``), so the numbers asserted here are somebody's, not generated.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from minirew.errors import MinirewError
from minirew.parsers.importers import (
    CHANNEL_MAP_FILE,
    REW_DECIMALS,
    REW_EXPORT_MAGIC,
    ImportedMeasurement,
    ImportedTiming,
    RewHeader,
    channel_from_name,
    format_rew_export,
    import_rew_dir,
    is_rew_export,
    parse_rew_export,
    position_from_name,
    read_rew_export,
    write_rew_export,
)
from minirew.rig import Rig, reference_rig
from minirew.transfer import TransferFunction

REPO = Path(__file__).resolve().parents[1]
REW_FIXTURES = REPO / "tests" / "fixtures" / "rew"
MANIFEST_PATH = REPO / "tests" / "fixtures" / "expected.json"

#: The six vendored exports, in the order the manifest lists them.
VENDOR_FILES = tuple(sorted(REW_FIXTURES.glob("*.txt")))


@pytest.fixture(scope="module")
def rig() -> Rig:
    return reference_rig()


@pytest.fixture(scope="module")
def vendor_expect() -> dict[str, dict]:
    """``{filename: expect}`` from the fixture manifest (channel, seat, MSO seat weight)."""
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    return {
        Path(entry["path"]).name: entry["expect"]
        for entry in manifest["fixtures"]
        if entry["kind"] == "rew_measurement"
    }


# =====================================================================================
# the header block
# =====================================================================================


class TestHeader:
    def test_the_magic_line_is_the_only_thing_that_makes_a_file_a_rew_export(self) -> None:
        assert is_rew_export(f"{REW_EXPORT_MAGIC} V5.31.1\n* Measurement: x\n")
        assert not is_rew_export("REW Filter Settings File\nFilter number, Freq Hz, Gain dB, Q\n")
        assert not is_rew_export("freq_hz,magnitude_db,phase_deg,group_delay_ms\n10,20,30\n")
        # found anywhere in the first lines, not only the first one
        assert is_rew_export("prologue\n" + f"{REW_EXPORT_MAGIC} V5.20\n")

    def test_every_field_the_optimizer_uses_comes_out_of_the_block(self) -> None:
        text = (VENDOR_FILES[0]).read_text(encoding="utf-8")
        header = RewHeader.parse(text.splitlines())
        assert header.version == "V5.31.1"
        assert header.name == "SL MLP-SubFront Jun 13"
        assert header.sweep_format.startswith("256k Log Swept Sine")
        assert header.dated.startswith("Jun 13, 2024")
        assert header.smoothing == "None"
        assert header.smoothing_bands is None
        assert header.frequency_step_hz == pytest.approx(0.36621094)
        assert header.start_frequency_hz == pytest.approx(9.887695)
        assert header.target_level_db == pytest.approx(75.0)
        assert header.delay_ms == pytest.approx(-1.9966)
        assert header.columns == ("Freq(Hz)", "SPL(dB)", "Phase(degrees)")
        # a key the code has no field for is still kept
        assert header.fields["C-weighting compensation"] == "Off"

    def test_an_already_smoothed_export_says_so_in_the_band_it_used(self) -> None:
        header = RewHeader.parse(
            ["* Measurement data measured by REW V5.31.1", "* Smoothing: 1/6 Octave"]
        )
        assert header.smoothing == "1/6 Octave"
        assert header.smoothing_bands == 6

    def test_a_header_this_code_does_not_know_survives_verbatim(self) -> None:
        lines = [
            "* Measurement data measured by REW V9.99.9",
            "* FT Window Length: 4 cycles/octave, 64k samples",
            "  * a line with odd indentation",
        ]
        header = RewHeader.parse(lines)
        assert header.version == "V9.99.9"
        assert header.lines == tuple(lines), "the verbatim block is what a round trip writes"

    def test_summary_says_what_was_read(self) -> None:
        header = RewHeader.parse(
            [
                "* Measurement data measured by REW V5.31.1",
                "* Measurement: Sub",
                "* Smoothing: None",
                "* Target level: 75.0 dB",
                "* Note: ; Delay -1.0 ms (x)",
                "* Freq(Hz) SPL(dB) Phase(degrees)",
            ]
        )
        assert header.summary() == (
            "REW V5.31.1, name 'Sub', smoothing None, delay -1.0000 ms, target 75 dB, 3 columns"
        )


# =====================================================================================
# one export: rows in, transfer function out
# =====================================================================================


class TestParse:
    def test_a_vendored_export_becomes_a_transfer_function_with_its_provenance(self) -> None:
        export = read_rew_export(VENDOR_FILES[0], channels=["SubFront", "SL"])
        tf = export.transfer
        assert isinstance(tf, TransferFunction)
        assert len(tf) == 384
        assert tf.freqs[0] == pytest.approx(9.887695)
        assert tf.freqs[-1] == pytest.approx(150.146484)
        assert np.all(np.diff(tf.freqs) > 0)
        assert tf.phase_deg is not None and tf.phase_deg.size == tf.freqs.size
        # SPL, verbatim: the export's own absolute level, not re-referenced
        assert 60.0 < float(np.mean(tf.magnitude_db)) < 90.0
        assert tf.meta["origin"] == "rew"
        assert tf.meta["rew_version"] == "V5.31.1"
        assert tf.meta["rew_name"] == "SL MLP-SubFront Jun 13"
        assert tf.meta["rew_delay_ms"] == pytest.approx(-1.9966)
        assert tf.meta["frequency_step_hz"] == pytest.approx(0.36621094)

    def test_the_channel_and_the_seat_come_from_the_measurement_name(self, rig: Rig) -> None:
        for path in VENDOR_FILES:
            export = read_rew_export(path, channels=[c.name for c in rig.enabled_channels])
            assert export.channel and export.position
            assert export.name == export.header.name
            assert export.delay_ms == export.header.delay_ms

    def test_a_magnitude_only_export_has_no_phase_and_still_reads(self) -> None:
        text = (
            "* Measurement data measured by REW V5.20.0\n"
            "* Measurement: Sub Only\n"
            "* Freq(Hz) SPL(dB)\n"
            "10 60.0\n20 62.5\n30 61.0\n40 60.5\n"
        )
        export = parse_rew_export(text, source="t")
        assert export.transfer.phase_deg is None
        assert not export.has_phase
        assert list(export.transfer.magnitude_db) == [60.0, 62.5, 61.0, 60.5]
        assert "Freq(Hz) SPL(dB)" in export.export_text()

    def test_the_tolerance_the_ticket_asks_for(self) -> None:
        text = (
            "\ufeff" + "* Measurement data measured by REW V5.31.1\r\n"
            "* REW Settings:\r\n"
            "*  Target level: 75.0 dB\r\n"
            "*\r\n"
            "* a prose line that is not numbers\r\n"
            "* Freq(Hz) SPL(dB) Phase(degrees)\r\n"
            "10,60.0,10.0\r\n"
            "20 61.0 -20.0\r\n"
            "30\r\n"
            "40,62.0,-30.0\r\n"
            "\r\n"
        )
        export = parse_rew_export(text, source="messy")
        assert list(export.transfer.freqs) == [10.0, 20.0, 40.0]
        assert list(export.transfer.phase_deg) == [10.0, -20.0, -30.0]
        assert export.header.newline == "\r\n", "a Windows file must write back as one"
        assert export.header.target_level_db == pytest.approx(75.0)

    def test_rows_arriving_out_of_order_are_sorted_and_paired(self) -> None:
        text = (
            f"{REW_EXPORT_MAGIC} V5.31.1\n"
            "* Freq(Hz) SPL(dB) Phase(degrees)\n"
            "30 61.0 -30.0\n10 60.0 -10.0\n20 62.0 -20.0\n"
        )
        export = parse_rew_export(text, source="shuffled")
        assert list(export.transfer.freqs) == [10.0, 20.0, 30.0]
        assert list(export.transfer.magnitude_db) == [60.0, 62.0, 61.0]
        assert list(export.transfer.phase_deg) == [-10.0, -20.0, -30.0]

    def test_a_repeated_frequency_is_refused_because_the_fitter_cannot_use_it(self) -> None:
        text = f"{REW_EXPORT_MAGIC} V5.31.1\n10 60.0 -10.0\n10 61.0 -11.0\n20 62.0 -20.0\n"
        with pytest.raises(MinirewError, match="repeated frequency"):
            parse_rew_export(text, source="twice.txt")

    def test_a_file_with_no_rows_is_refused_by_name(self) -> None:
        with pytest.raises(MinirewError, match="no frequency/magnitude rows"):
            parse_rew_export("* Measurement data measured by REW V5.31.1\n* Smoothing: None\n")

    def test_a_phase_column_on_some_rows_only_is_dropped_rather_than_interpolated(self) -> None:
        text = f"{REW_EXPORT_MAGIC} V5.31.1\n10 60.0 -10.0\n20 61.0\n30 62.0 -30.0\n"
        assert parse_rew_export(text, source="partial").transfer.phase_deg is None

    def test_smoothing_on_the_way_in_is_not_silently_smoothed_again(self) -> None:
        export = parse_rew_export(
            f"{REW_EXPORT_MAGIC} V5.31.1\n* Smoothing: 1/12 Octave\n10 60.0\n20 61.0\n30 62.0\n",
            source="smoothed",
        )
        assert export.header.smoothing_bands == 12

    def test_the_curve_offers_the_smoothing_a_plan_fits_on(self) -> None:
        export = read_rew_export(VENDOR_FILES[0], channels=["SubFront"])
        smoothed = export.smoothed("1/6")
        assert len(smoothed) == len(export.transfer)
        assert float(np.ptp(smoothed.magnitude_db)) < float(np.ptp(export.transfer.magnitude_db))


# =====================================================================================
# the timing note: the one impulse-shaped number an export carries
# =====================================================================================


class TestTimingNote:
    """The `Note: ; Delay` line, and the sign the merge has to apply it with.

    REW writes the delay *to apply* to line the sweep up with its acoustic reference, so a sub
    that arrived 1.9966 ms early is written ``Delay -1.9966 ms``; ``shifted()`` in the merge
    *removes* an arrival at +t.  Getting this backwards is not a sign nitpick: it aligns the
    seats wrong on purpose, and the coherence numbers below are what was measured on the
    vendored exports to decide it (``ImportedTiming``'s docstring quotes them).
    """

    @staticmethod
    def _front_sub_seats() -> list:
        return [
            read_rew_export(path, channel="SubFront", positions=("mlp", "left", "right"))
            for path in sorted(REW_FIXTURES.glob("SL *.txt"))
        ]

    def _mean_coherence(self, sign: float, align: str) -> float:
        from minirew.merge import merge_measurements

        exports = self._front_sub_seats()
        measurements = [
            SimpleNamespace(
                channel="SubFront",
                position=export.position,
                transfer=export.transfer,
                ir=None if align == "none" else ImportedTiming(sign * export.delay_ms / 1000.0),
                spl=None,
            )
            for export in exports
        ]
        merged = merge_measurements(measurements, method="complex", align=align)
        return float(merged.mean_coherence)

    def test_every_rew_note_in_this_room_is_negative_because_rew_writes_applied_delays(
        self,
    ) -> None:
        delays = [export.delay_ms for export in self._front_sub_seats()]
        assert delays == pytest.approx([-1.9966, -1.3449, -3.3482])
        assert all(delay < 0 for delay in delays)

    def test_the_shipped_sign_beats_no_alignment_which_beats_the_other_sign(self) -> None:
        """-1 (what ships) > none > +1 (the note applied as written), measured on the room."""
        shipped = self._mean_coherence(-1.0, "arrival")
        unaligned = self._mean_coherence(0.0, "none")
        backwards = self._mean_coherence(+1.0, "arrival")
        assert shipped == pytest.approx(0.934, abs=0.01)
        assert unaligned == pytest.approx(0.868, abs=0.01)
        assert backwards == pytest.approx(0.714, abs=0.01)
        assert shipped > unaligned > backwards

    def test_rew_s_applied_delay_becomes_the_opposite_arrival_time(self) -> None:
        """REW writes ``-1.9966 ms`` *to apply*; the merge wants the arrival it corrects."""
        export = read_rew_export(VENDOR_FILES[0], channel="SubFront")
        assert export.measurement.ir is not None
        assert export.measurement.ir.arrival_time_s == pytest.approx(1.9966e-3)
        assert export.measurement.spl is None, "an export carries no level reading"
        assert export.measurement.job_id == "SubFront@mlp"


# =====================================================================================
# the way back: the round trip is byte-exact
# =====================================================================================


class TestRoundTrip:
    @pytest.mark.parametrize("path", VENDOR_FILES, ids=lambda path: path.name)
    def test_a_vendored_export_round_trips_byte_for_byte(self, path: Path) -> None:
        """The acceptance criterion: import -> internal -> export leaves the file unchanged."""
        raw = path.read_bytes()
        export = parse_rew_export(raw.decode("utf-8"), source=str(path), path=path)
        assert export.export_text().encode("utf-8") == raw, "the round trip must be byte-exact"
        assert export.decimals == (6, 3, 4), "REW writes 6/3/4 decimals and must write them back"

    @pytest.mark.parametrize("path", VENDOR_FILES, ids=lambda path: path.name)
    def test_writing_a_file_back_lands_the_same_bytes(self, path: Path, tmp_path: Path) -> None:
        export = read_rew_export(path, channels=["SubFront", "SubBack"])
        written = export.write(tmp_path / path.name)
        assert written.read_bytes() == path.read_bytes()

    def test_a_second_round_trip_changes_nothing_either(self) -> None:
        first = read_rew_export(VENDOR_FILES[0], channels=["SubFront"]).export_text()
        second = parse_rew_export(first, source="again").export_text()
        assert first == second

    def test_a_crlf_file_comes_back_as_crlf(self, tmp_path: Path) -> None:
        original = read_rew_export(VENDOR_FILES[0], channels=["SubFront"])
        text = original.export_text().replace("\n", "\r\n")
        path = tmp_path / "crlf.txt"
        path.write_bytes(text.encode("utf-8"))
        again = read_rew_export(path, channels=["SubFront"])
        assert again.export_text().replace("\r\n", "\n") == original.export_text()
        assert again.header.newline == "\r\n"

    def test_a_curve_with_no_phase_writes_two_columns_and_no_phase_title(self) -> None:
        curve = TransferFunction(
            freqs=np.array([10.0, 20.0, 40.0]), magnitude_db=np.array([1.5, -2.25, 0.0])
        )
        text = format_rew_export(curve, name="Synthetic", smoothing=None)
        assert "* Measurement data measured by REW V5.31.1" in text
        assert "* Measurement: Synthetic" in text
        assert "* Smoothing: None" in text
        assert text.splitlines()[-4:] == [
            "* Freq(Hz) SPL(dB)",
            "10.000000 1.500",
            "20.000000 -2.250",
            "40.000000 0.000",
        ]
        assert "Phase" not in text

    def test_a_three_column_curve_writes_rew_own_widths(self) -> None:
        curve = TransferFunction(
            freqs=np.array([10.0, 20.0]),
            magnitude_db=np.array([1.5, -2.25]),
            phase_deg=np.array([10.25, -20.5]),
        )
        assert format_rew_export(curve, name="Synthetic").splitlines()[-2:] == [
            "10.000000 1.500 10.2500",
            "20.000000 -2.250 -20.5000",
        ]
        assert len(REW_DECIMALS) == 3

    def test_a_header_announcing_a_phase_column_is_corrected_when_there_is_none(self) -> None:
        original = read_rew_export(VENDOR_FILES[0], channels=["SubFront"])
        stripped = TransferFunction(
            freqs=original.transfer.freqs, magnitude_db=original.transfer.magnitude_db
        )
        text = format_rew_export(stripped, header=original.header)
        assert text.splitlines()[len(original.header.lines) - 1] == "* Freq(Hz) SPL(dB)"

    def test_a_written_file_reads_back_as_the_same_curve(self, tmp_path: Path) -> None:
        curve = TransferFunction(
            freqs=np.array([20.0, 25.0, 31.6]),
            magnitude_db=np.array([-1.0, 2.0, 0.5]),
            phase_deg=np.array([5.0, -80.0, 170.0]),
        )
        path = write_rew_export(tmp_path / "out.txt", curve, name="Round trip")
        again = parse_rew_export(path.read_text(encoding="utf-8"), source=str(path))
        assert again.name == "Round trip"
        np.testing.assert_allclose(again.transfer.freqs, curve.freqs)
        np.testing.assert_allclose(again.transfer.magnitude_db, curve.magnitude_db, atol=1e-3)
        np.testing.assert_allclose(again.transfer.phase_deg, curve.phase_deg, atol=1e-4)

    def test_an_empty_curve_is_refused_rather_than_written_as_a_header(self) -> None:
        with pytest.raises(MinirewError, match="empty"):
            format_rew_export(TransferFunction(freqs=np.array([]), magnitude_db=np.array([])))

    def test_a_synth_header_reports_the_its_own_fields(self) -> None:
        header = RewHeader.synth(name="x", smoothing="1/6", target_level_db=75.0, with_phase=False)
        assert header.smoothing == "1/6"
        assert header.fields["Target level"] == "75.0 dB"
        assert header.columns == ("Freq(Hz)", "SPL(dB)")


# =====================================================================================
# names: which output, which seat
# =====================================================================================


class TestNaming:
    def test_the_mso_naming_reads_as_the_sub_and_the_seat(self, rig: Rig) -> None:
        names = [channel.name for channel in rig.enabled_channels]
        positions = [position.name for position in rig.positions]
        assert channel_from_name("SL MLP-SubFront Jun 13", names) == "SubFront"
        assert channel_from_name("SR PosLeft-SubBack Jun 13", names) == "SubBack"
        assert position_from_name("SL MLP-SubFront Jun 13", positions) == "mlp"
        assert position_from_name("SL PosLeft-SubFront Jun 13", positions) == "left"
        assert position_from_name("SR PosRight-SubBack Jun 13", positions) == "right"

    def test_the_longest_channel_mention_wins_because_it_is_the_specific_one(self) -> None:
        # "SL" is the routing the sub was driven from; "SubFront" is what was measured.
        assert channel_from_name("SL SubFront", ["SL", "SubFront"]) == "SubFront"
        assert channel_from_name("L MLP", ["L", "SubFront"]) == "L"

    def test_an_explicit_map_beats_the_inference(self) -> None:
        assert channel_from_name("Something Odd", ["L"], channel_map={"C": "*Odd*"}) == "C"
        assert channel_from_name("x.txt", ["L"], channel_map={"C": ["nope", "x"]}) == "C"

    def test_an_unknown_name_falls_back_to_its_first_token_and_never_to_a_date(self) -> None:
        assert channel_from_name("Front Left Jun 13", ["L", "R"]) == "Front"
        assert channel_from_name("Jun 13", ["L"]) is None

    def test_a_seat_without_a_rig_match_is_still_a_usable_name(self) -> None:
        # The fallback is deliberately dumb: the first token that is not a date, prefix-less
        # and lower-cased.  A folder whose names mean something only to its author wants a
        # rew-map.json, not a cleverer guess.
        assert position_from_name("Sub Sofa 12") == "sub"
        assert position_from_name("Jun 13") == "mlp"

    def test_a_path_is_read_as_its_stem(self) -> None:
        assert (
            channel_from_name("/tmp/SL MLP-SubFront Jun 13.txt", ["SL", "SubFront"]) == "SubFront"
        )


# =====================================================================================
# a folder of them
# =====================================================================================


class TestImportDir:
    def test_the_vendored_folder_is_two_subs_at_three_seats(self, rig: Rig) -> None:
        imported = import_rew_dir(REW_FIXTURES, rig=rig)
        assert len(imported) == 6
        assert imported.channel_names == ("SubFront", "SubBack")
        assert set(imported.seats) == {"mlp", "left", "right"}
        assert not imported.skipped
        assert sorted(imported.files()) == sorted(VENDOR_FILES)
        grouped = imported.by_channel()
        assert {name: len(items) for name, items in grouped.items()} == {
            "SubFront": 3,
            "SubBack": 3,
        }
        assert "6 REW export(s)" in imported.summary()

    def test_the_manifest_records_what_each_file_must_map_to(
        self, rig: Rig, vendor_expect: dict[str, dict]
    ) -> None:
        """The channel/seat inference is pinned by the manifest, not by this test's opinions."""
        assert len(vendor_expect) == len(VENDOR_FILES)
        names = [channel.name for channel in rig.enabled_channels]
        seats = [position.name for position in rig.positions]
        for path in VENDOR_FILES:
            export = read_rew_export(path, channels=names, positions=seats)
            expect = vendor_expect[path.name]
            assert export.channel == expect["channel"], path.name
            assert export.position == expect["position"], path.name
            assert expect["mso_seat_weight"] in (1.0, 0.5)

    def test_without_a_rig_to_rule_out_the_output_name_is_not_read_as_a_seat(self) -> None:
        """``SL MLP-SubFront`` names the routing and the sub; the seat is what is left over."""
        assert position_from_name("SL MLP-SubFront Jun 13", channel="SubFront") == "mlp"
        assert position_from_name("SR PosLeft-SubBack Jun 13", channel="SubBack") == "left"
        assert (
            position_from_name("SR PosLeft-SubBack Jun 13", ["left"], channel="SubBack") == "left"
        )

    def test_the_import_hands_the_merge_engine_measurements_not_files(self, rig: Rig) -> None:
        imported = import_rew_dir(REW_FIXTURES, rig=rig)
        first = imported.measurements()[0]
        assert isinstance(first, ImportedMeasurement)
        assert first.spl is None, "an exported response carries no SPL reading"
        assert first.transfer.phase_deg is not None
        assert first.ir is not None and first.ir.arrival_time_s > 0

    def test_a_folder_also_holding_other_rew_files_imports_what_it_can(
        self, rig: Rig, tmp_path: Path
    ) -> None:
        shutil_copy(VENDOR_FILES[0], tmp_path)
        (tmp_path / "L.rew.txt").write_text(
            "REW Filter Settings File\nFilter number, Freq Hz, Gain dB, Q\n1, 30.0, -3.0, 2.0\n",
            encoding="utf-8",
        )
        (tmp_path / "notes.txt").write_text("remeasure the left corner\n", encoding="utf-8")
        imported = import_rew_dir(tmp_path, rig=rig)
        assert len(imported) == 1
        assert {item["path"] for item in imported.skipped} == {"L.rew.txt", "notes.txt"}
        assert "skipped" in imported.summary()

    def test_a_sidecar_map_names_what_the_inference_could_not(
        self, rig: Rig, tmp_path: Path
    ) -> None:
        (tmp_path / "mystery.txt").write_text(
            f"{REW_EXPORT_MAGIC} V5.31.1\n10 60.0 -10.0\n20 61.0 -20.0\n30 62.0 -30.0\n",
            encoding="utf-8",
        )
        (tmp_path / CHANNEL_MAP_FILE).write_text(json.dumps({"L": "*mystery*"}), encoding="utf-8")
        imported = import_rew_dir(tmp_path, rig=rig)
        assert [export.channel for export in imported] == ["L"]
        assert "channel map" in imported.summary()

    def test_a_sidecar_that_is_not_json_is_a_refusal(self, tmp_path: Path) -> None:
        (tmp_path / CHANNEL_MAP_FILE).write_text("SubFront: SL*", encoding="utf-8")
        with pytest.raises(MinirewError, match="not readable JSON"):
            import_rew_dir(tmp_path, channels=["L"])

    def test_a_channel_can_be_narrowed_to_a_subset(self, rig: Rig) -> None:
        imported = import_rew_dir(REW_FIXTURES, rig=rig, channels=["SubBack"])
        assert imported.channel_names == ("SubBack",)

    def test_a_non_recursive_import_skips_a_subfolder(self, rig: Rig, tmp_path: Path) -> None:
        shutil_copy(VENDOR_FILES[0], tmp_path / "seat-mlp")
        assert len(import_rew_dir(tmp_path, rig=rig)) == 1
        with pytest.raises(MinirewError, match="no REW export"):
            import_rew_dir(tmp_path, rig=rig, recursive=False)

    def test_a_folder_with_nothing_importable_refuses_rather_than_planning_nothing(
        self, rig: Rig, tmp_path: Path
    ) -> None:
        (tmp_path / "README.md").write_text("see upstream\n", encoding="utf-8")
        with pytest.raises(MinirewError, match="no REW export"):
            import_rew_dir(tmp_path, rig=rig)
        with pytest.raises(MinirewError, match="no REW folder"):
            import_rew_dir(tmp_path / "nowhere", rig=rig)

    def test_someone_has_to_say_what_the_names_mean(self, tmp_path: Path) -> None:
        shutil_copy(VENDOR_FILES[0], tmp_path)
        with pytest.raises(MinirewError, match="needs a rig or a channel list"):
            import_rew_dir(tmp_path)

    def test_a_pattern_narrows_what_is_read(self, rig: Rig) -> None:
        imported = import_rew_dir(REW_FIXTURES, rig=rig, pattern="*SubBack*.txt")
        assert imported.channel_names == ("SubBack",)
        assert len(imported) == 3


def shutil_copy(source: Path, destination: Path) -> Path:
    """Copy one fixture into (possibly fresh) scratch space."""
    import shutil

    target = destination / source.name
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)
    return target
