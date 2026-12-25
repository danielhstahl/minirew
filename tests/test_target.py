"""Target curves: the Harman load, the shaping knobs, the per-class bands (mini-lu3.1).

The reference for every numeric claim here is the vendored MSO target curve
``tests/fixtures/target/harman_target_curve.txt`` - the file a real user optimised a real
5.2 rig against, described in the fixture README as *"the Harman curve (which boosts bass
by 6db)"*.  Tests quote its own endpoints rather than numbers invented here, and one test
pins the parametric default against the file itself: the default :class:`Shaping` has no
business claiming to be "Harman with +6 dB of bass lift" unless it draws that curve.
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from minirew.config import AppConfig
from minirew.config import TargetCurve as ConfigTargetCurve
from minirew.errors import TargetCurveError
from minirew.target import (
    COLUMN_DOC,
    DEFAULT_CROSSOVER_HZ,
    HARMAN_BASS_LIFT,
    LFE_OFFSET_DB,
    ChannelClass,
    ReferenceOffset,
    Shaping,
    TargetAssignment,
    TargetCurve,
    TargetSet,
    bass_shelf_db,
    curve_preset,
    flat_target,
    harman_target,
    load_target_curve,
    offset_by_reference_level,
    parse_target_curve,
    presence_bell_db,
    wideband_tilt_db,
)

REPO = Path(__file__).resolve().parents[1]
HARMAN_FILE = REPO / "tests" / "fixtures" / "target" / "harman_target_curve.txt"

#: The house shaping under test: the +6 dB bass lift the user's notes describe.
HARMAN_SHAPING = HARMAN_BASS_LIFT

#: The grid a measurement would hand the library (log, 20 Hz - 20 kHz).
GRID = np.geomspace(20.0, 20_000.0, 400)


@pytest.fixture(scope="module")
def harman() -> TargetCurve:
    return load_target_curve(HARMAN_FILE)


@pytest.fixture(scope="module")
def harman_full(full: TargetCurve) -> TargetCurve:
    """The same file widened to the measurement band (flat above 400 Hz)."""
    return full


@pytest.fixture(scope="module")
def full() -> TargetCurve:
    """The user's curve widened to the measurement band (see ``harman_full``)."""
    return load_target_curve(HARMAN_FILE, extend_to_hz=(20.0, 20_000.0))


@pytest.fixture(scope="module")
def targets(full: TargetCurve) -> TargetSet:
    return TargetSet(curve=full)


def write(tmp_path: Path, text: str, name: str = "curve.txt") -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


# =================================================================================
# 1. loading the user's Harman curve
# =================================================================================


class TestLoadHarmanCurve:
    def test_it_is_the_curve_the_fixtures_describe(self, harman: TargetCurve) -> None:
        """Endpoints from the ticket: ~+5.99 dB at 20 Hz, back to ~0 dB at the top."""
        assert harman.gain_at(20.0) == pytest.approx(5.99147, abs=1e-4)
        assert harman.gain_at(20_000.0) == pytest.approx(0.0, abs=0.05)
        assert harman.band_hz == pytest.approx((20.0, 400.0))
        assert len(harman) == 401
        assert harman.name == "harman_target_curve"
        assert harman.source == str(HARMAN_FILE)

    def test_its_shape_is_a_smooth_bass_shelf(self, harman: TargetCurve) -> None:
        assert harman.meta["monotonic_down"] is True
        assert harman.gain_at(40.0) > harman.gain_at(80.0) > harman.gain_at(160.0)
        # flat, not a slope, above the band the file covers
        assert harman.gain_at(500.0) == pytest.approx(harman.gain_at(400.0), abs=1e-9)

    def test_it_records_the_columns_it_read(self, harman: TargetCurve) -> None:
        assert harman.meta["columns"] == ["freq", "mag", "phase"]
        assert harman.meta["header"] == "Freq(Hz) Magnitude(dB) Phase(degrees)"
        assert harman.meta["rows"] == 401

    def test_the_phase_column_is_read_and_ignored(self, harman: TargetCurve) -> None:
        """Magnitude-only optimisation: the phase column must not become data."""
        assert harman.phase_deg is None
        assert harman.meta["phase_column"] == "ignored"
        kept = load_target_curve(HARMAN_FILE, keep_phase=True)
        assert kept.phase_deg is not None
        assert len(kept.phase_deg) == len(kept)
        assert kept.phase_deg[0] == pytest.approx(-5.55119)
        assert kept.meta["phase_column"] == "kept"
        # keeping it changes nothing about the magnitudes
        assert np.array_equal(kept.magnitude_db, harman.magnitude_db)

    def test_widening_the_band_holds_the_top_end_flat(self, harman_full: TargetCurve) -> None:
        assert harman_full.band_hz == pytest.approx((20.0, 20_000.0))
        assert harman_full.gain_at(20_000.0) == pytest.approx(0.03063, abs=1e-4)
        # ...and it never drops below where the file ended
        assert harman_full.magnitude_db.min() == pytest.approx(0.03063, abs=1e-4)

    def test_the_text_side_of_the_loader_reports_where(self) -> None:
        """`parse_target_curve` is what a caller with the text (not the file) uses."""
        curve = parse_target_curve(
            "# Freq(Hz) Magnitude(dB)\n20 6.0\n1000 0.0\n", name="inline", where="mso export"
        )
        assert curve.name == "inline"
        assert curve.gain_at(20.0) == pytest.approx(6.0)
        with pytest.raises(TargetCurveError, match="mso export"):
            parse_target_curve("# Freq(Hz) Loudness(dB)\n20 6.0\n1000 0.0\n", where="mso export")

    def test_a_two_column_file_is_a_valid_curve(self, tmp_path: Path) -> None:
        path = write(tmp_path, "# Freq(Hz) Magnitude(dB)\n20 6.0\n1000 0.0\n20000 -3.0\n")
        curve = load_target_curve(path)
        assert curve.gain_at(1_000.0) == pytest.approx(0.0)
        assert curve.meta["columns"] == ["freq", "mag"]
        assert curve.meta["phase_column"] == "absent"

    def test_commas_and_a_bom_and_a_title_comment_all_survive(self, tmp_path: Path) -> None:
        text = "\ufeff# REW export, do not edit\n20,6.0,10\n1000,0.0,0\n20000,-3.0,-30\n"
        curve = load_target_curve(write(tmp_path, text))
        assert curve.gain_at(1_000.0) == pytest.approx(0.0)

    def test_a_short_title_comment_is_not_mistaken_for_columns(self, tmp_path: Path) -> None:
        """Two words, two columns - but neither word names a column, so it is a title."""
        curve = load_target_curve(write(tmp_path, "# Harman curve\n20 6.0\n1000 0.0\n"))
        assert curve.gain_at(20.0) == pytest.approx(6.0)
        assert curve.meta["header"] == ""

    def test_a_file_with_no_header_is_still_freq_then_magnitude(self, tmp_path: Path) -> None:
        curve = load_target_curve(write(tmp_path, "20 6.0\n1000 0.0\n"))
        assert curve.gain_at(20.0) == pytest.approx(6.0)
        assert curve.meta["header"] == ""

    def test_a_shaping_can_be_bolted_on_at_load_time(self, tmp_path: Path) -> None:
        path = write(tmp_path, "# Freq(Hz) Magnitude(dB)\n20 0.0\n1000 0.0\n2000 0.0\n")
        curve = load_target_curve(path, shaping=Shaping(tilt_db_per_octave=3.0))
        assert curve.gain_at(2_000.0) == pytest.approx(3.0, abs=1e-9)
        assert curve.gain_at(1_000.0) == pytest.approx(0.0, abs=1e-9)
        assert curve.shaping.tilt_db_per_octave == pytest.approx(3.0)

    def test_missing_file_says_where_and_what_it_expected(self, tmp_path: Path) -> None:
        missing = tmp_path / "nothing.txt"
        with pytest.raises(TargetCurveError, match="not found") as exc:
            load_target_curve(missing)
        assert str(missing) in str(exc.value)
        assert "Freq(Hz)" in str(exc.value)

    def test_unreadable_columns_are_refused_with_the_documented_ones(self, tmp_path: Path) -> None:
        path = write(tmp_path, "# Time(s) Magnitude(dB) Phase(deg)\n0.01 6.0 -5.0\n0.5 0.0 0.0\n")
        with pytest.raises(TargetCurveError) as exc:
            load_target_curve(path)
        message = str(exc.value)
        assert "'Time(s)'" in message
        assert "not a documented column name" in message
        # the message quotes the contract, so the fix is obvious without reading a doc
        assert COLUMN_DOC in message
        assert f"{path.name}:1:" in message


class TestRefusedCurveFiles:
    def test_swapped_columns(self, tmp_path: Path) -> None:
        path = write(tmp_path, "# Magnitude(dB) Freq(Hz)\n6.0 20.0\n0.0 1000.0\n")
        with pytest.raises(TargetCurveError, match="first column must be the frequency"):
            load_target_curve(path)

    def test_missing_magnitude_column(self, tmp_path: Path) -> None:
        path = write(tmp_path, "# Freq(Hz) Phase(degrees)\n20.0 -5.0\n1000.0 0.0\n")
        with pytest.raises(TargetCurveError, match="no magnitude column"):
            load_target_curve(path)

    def test_a_repeated_column_name(self, tmp_path: Path) -> None:
        path = write(tmp_path, "# Freq(Hz) Freq(Hz)\n20.0 21.0\n1000.0 1001.0\n")
        with pytest.raises(TargetCurveError, match="named twice"):
            load_target_curve(path)

    def test_too_many_columns(self, tmp_path: Path) -> None:
        path = write(tmp_path, "20 6.0 -5.0 1.0\n1000 0.0 0.0 1.0\n")
        with pytest.raises(TargetCurveError, match="rows have 4 columns"):
            load_target_curve(path)

    def test_one_column_is_not_a_curve(self, tmp_path: Path) -> None:
        with pytest.raises(TargetCurveError, match="rows have 1 columns"):
            load_target_curve(write(tmp_path, "20\n1000\n"))

    def test_a_row_that_is_not_numbers(self, tmp_path: Path) -> None:
        path = write(tmp_path, "20 6.0\n1000 flat\n")
        with pytest.raises(TargetCurveError, match="not a number"):
            load_target_curve(path)

    def test_ragged_rows(self, tmp_path: Path) -> None:
        path = write(tmp_path, "20 6.0 1.0\n1000 0.0\n")
        with pytest.raises(TargetCurveError, match="expected 3"):
            load_target_curve(path)

    def test_header_only_file(self, tmp_path: Path) -> None:
        with pytest.raises(TargetCurveError, match="no frequency/magnitude rows"):
            load_target_curve(write(tmp_path, "# Freq(Hz) Magnitude(dB) Phase(degrees)\n"))

    def test_duplicate_frequency(self, tmp_path: Path) -> None:
        path = write(tmp_path, "20 6.0\n20 5.0\n1000 0.0\n")
        with pytest.raises(TargetCurveError, match="20 Hz appears twice"):
            load_target_curve(path)

    def test_non_positive_frequency(self, tmp_path: Path) -> None:
        path = write(tmp_path, "0 6.0\n1000 0.0\n")
        with pytest.raises(TargetCurveError, match="not a frequency"):
            load_target_curve(path)

    def test_a_frequency_column_that_is_not_hertz(self, tmp_path: Path) -> None:
        path = write(tmp_path, "20 6.0\n125663.7 0.0\n")  # 1000 rad/s dressed up as Hz
        with pytest.raises(TargetCurveError, match="not a frequency in hertz"):
            load_target_curve(path)

    def test_a_single_point_is_not_a_curve(self, tmp_path: Path) -> None:
        with pytest.raises(TargetCurveError, match="at least two points"):
            load_target_curve(write(tmp_path, "1000 0.0\n"))

    def test_shaping_on_a_refused_file_is_still_refused(self, tmp_path: Path) -> None:
        path = write(tmp_path, "# nonsense\n20\n")
        with pytest.raises(TargetCurveError):
            load_target_curve(path, shaping=HARMAN_SHAPING)


# =================================================================================
# 2. the parametric knobs
# =================================================================================


class TestShapingTerms:
    def test_neutral_shaping_moves_nothing(self) -> None:
        assert Shaping().is_neutral
        assert np.all(Shaping().apply(GRID) == 0.0)
        assert Shaping.harman_bass_lift().describe().startswith("bass +6 dB")
        assert Shaping.neutral().describe() == "neutral"

    def test_bass_shelf_level_corner_and_skirt(self) -> None:
        shelf = bass_shelf_db([20.0, 105.0, 420.0], 6.0, 105.0, 24.0)
        assert shelf[0] == pytest.approx(6.0, abs=0.02)  # flat, an octave and a half down
        assert shelf[1] == pytest.approx(3.0, abs=1e-9)  # half the level at the corner
        assert shelf[2] < 0.06  # gone two octaves up
        # a shallower skirt is a wider shelf: same level, more of it
        assert (
            bass_shelf_db([300.0], 6.0, 105.0, 12.0)[0]
            > bass_shelf_db([300.0], 6.0, 105.0, 24.0)[0]
        )

    def test_presence_bell_centre_and_width(self) -> None:
        bell = presence_bell_db([3_000.0], 4.0, 3_000.0, 2.0)[0]
        assert bell == pytest.approx(4.0)
        # a 2-octave bump is at half its level one octave either side of the centre
        edges = presence_bell_db([6_000.0, 1_500.0], 4.0, 3_000.0, 2.0)
        assert np.allclose(edges, 2.0, atol=1e-9)

    def test_wideband_tilt_pivots_on_its_reference(self) -> None:
        assert wideband_tilt_db([1_000.0], -3.0)[0] == pytest.approx(0.0)
        assert wideband_tilt_db([2_000.0], -3.0)[0] == pytest.approx(-3.0)
        assert wideband_tilt_db([500.0], -3.0)[0] == pytest.approx(3.0)


class TestShapingIsMonotone:
    """Each knob moves the curve the way its name says, everywhere it acts."""

    def test_bass_level_only_lifts_the_bass(self) -> None:
        gains = [0.0, 3.0, 6.0, 9.0]
        curves = [Shaping(bass_gain_db=g).apply(GRID) for g in gains]
        assert np.all(np.diff(np.array(curves), axis=0) >= -1e-12)
        below = GRID < 60.0
        assert np.all(np.diff(np.array(curves), axis=0)[:, below] > 0.5)
        # ...and leaves the treble alone: under a thousandth of a dB above 2 kHz
        assert np.all(np.abs(curves[-1][GRID > 2_000]) < 1e-3)

    def test_a_wider_corner_reaches_higher(self) -> None:
        curves = [Shaping(bass_gain_db=6.0, bass_corner_hz=c).apply(GRID) for c in (63, 105, 250)]
        assert np.all(np.diff(np.array(curves), axis=0) > 0)

    def test_a_steeper_skirt_widens_the_flat_part(self) -> None:
        low = GRID < 105.0
        high = GRID > 105.0
        curves = [
            Shaping(bass_gain_db=6.0, bass_slope_db_per_octave=s).apply(GRID) for s in (6, 12, 24)
        ]
        stack = np.array(curves)
        assert np.all(np.diff(stack[:, low], axis=0) > 0)
        assert np.all(np.diff(stack[:, high], axis=0) < 0)

    def test_presence_level_only_lifts_the_presence_band(self) -> None:
        curves = [Shaping(presence_gain_db=g).apply(GRID) for g in (0.0, 1.0, 2.0)]
        stack = np.array(curves)
        assert np.all(np.diff(stack, axis=0) >= -1e-12)
        around = (GRID > 1_500) & (GRID < 6_000)
        assert np.all(np.diff(stack[:, around], axis=0) > 0.3)
        assert np.abs(stack[0][GRID > 15_000]).max() < 0.02

    def test_presence_centre_moves_the_bump_upward(self) -> None:
        narrow = Shaping(presence_gain_db=3.0, presence_hz=1_000.0, presence_width_oct=0.5)
        wide = Shaping(presence_gain_db=3.0, presence_hz=4_000.0, presence_width_oct=0.5)
        assert wide.apply([4_000.0])[0] > narrow.apply([4_000.0])[0]
        assert narrow.apply([1_000.0])[0] > wide.apply([1_000.0])[0]

    def test_tilt_lifts_treble_and_lowers_bass(self) -> None:
        tilts = [-3.0, 0.0, 3.0]
        curves = np.array([Shaping(tilt_db_per_octave=t).apply(GRID) for t in tilts])
        assert np.all(np.diff(curves, axis=0)[:, GRID > 1_000] > 0)
        assert np.all(np.diff(curves, axis=0)[:, GRID < 1_000] < 0)
        assert np.allclose(curves[:, np.isclose(GRID, 1_000.0)], 0.0, atol=1e-6)

    def test_a_shaped_curve_is_the_sum_of_its_terms(self) -> None:
        shape = HARMAN_SHAPING.with_(presence_gain_db=2.0, tilt_db_per_octave=-1.0)
        grid = np.array([500.0, 1_000.0, 2_000.0, 8_000.0])
        curve = curve_preset("flat", grid=grid, shaping=shape)
        assert np.allclose(curve.magnitude_db, shape.apply(grid))


class TestShapingValidation:
    @pytest.mark.parametrize(
        "kwargs",
        [
            {"bass_gain_db": 200.0},
            {"presence_gain_db": 80.0},
            {"tilt_db_per_octave": 40.0},
            {"bass_corner_hz": 0.0},
            {"bass_slope_db_per_octave": 1.0},
            {"bass_slope_db_per_octave": 500.0},
            {"presence_width_oct": 0.0},
            {"presence_width_oct": 0.01},
            {"presence_width_oct": 40.0},
            {"presence_hz": -1.0},
            {"bass_gain_db": float("nan")},
        ],
    )
    def test_silly_knobs_are_refused(self, kwargs: dict) -> None:
        with pytest.raises(TargetCurveError):
            Shaping(**kwargs)  # type: ignore[arg-type]

    def test_a_knob_must_be_a_number(self) -> None:
        with pytest.raises(TargetCurveError, match="not a number"):
            Shaping(bass_gain_db="loud")  # type: ignore[arg-type]

    def test_json_round_trip_and_unknown_keys(self) -> None:
        shape = HARMAN_SHAPING.with_(presence_gain_db=1.5)
        assert Shaping.from_json_dict(shape.to_json_dict()) == shape
        with pytest.raises(TargetCurveError, match="unknown shaping key"):
            Shaping.from_json_dict({"bass_gain_db": 1.0, "midrange_gain_db": 2.0})


# =================================================================================
# 3. the shipped curves
# =================================================================================


class TestPresetCurves:
    def test_the_house_default_is_the_six_db_bass_lift(self) -> None:
        """The shipped default is "+6 dB of bass", nothing else."""
        assert HARMAN_BASS_LIFT.bass_gain_db == pytest.approx(6.0)
        assert HARMAN_BASS_LIFT.presence_gain_db == 0.0
        assert HARMAN_BASS_LIFT.tilt_db_per_octave == 0.0
        assert Shaping.harman_bass_lift() == HARMAN_BASS_LIFT

    def test_the_parametric_default_reproduces_the_users_file(self, harman: TargetCurve) -> None:
        """+6 dB bass lift with this corner/slope *is* the vendored MSO curve."""
        grid = harman.freqs
        difference = harman.magnitude_db - HARMAN_SHAPING.apply(grid)
        assert float(np.max(np.abs(difference))) < 0.05
        assert harman_target().gain_at(20.0) == pytest.approx(6.0, abs=0.02)
        assert harman_target().gain_at(2_000.0) == pytest.approx(0.0, abs=0.01)

    def test_harman_target_describes_itself(self) -> None:
        curve = harman_target()
        assert curve.band_hz == pytest.approx((20.0, 20_000.0))
        assert curve.meta["preset"] == "harman"
        assert "bass +6 dB" in curve.summary()

    def test_variants_are_a_number_change(self) -> None:
        deeper = harman_target(shaping=HARMAN_SHAPING.with_(bass_gain_db=9.0))
        flat_top = harman_target(shaping=Shaping())
        # dB of shelf boost scales linearly: 9 dB of shelf is 1.5x 6 dB of shelf
        assert deeper.gain_at(30.0) == pytest.approx(1.5 * harman_target().gain_at(30.0), abs=1e-9)
        assert np.allclose(flat_top.magnitude_db, 0.0)

    def test_flat_target_and_preset_lookup(self) -> None:
        assert np.allclose(flat_target().magnitude_db, 0.0)
        assert np.allclose(flat_target(level_db=-6.0).magnitude_db, -6.0)
        assert curve_preset("flat").name == "flat"
        assert curve_preset("HARMAN").gain_at(20.0) > 5.0
        with pytest.raises(TargetCurveError, match="unknown target curve preset"):
            curve_preset("dance-floor")

    def test_a_curve_can_be_sampled_on_a_given_grid(self) -> None:
        curve = harman_target(grid=np.geomspace(10.0, 30_000.0, 40))
        assert curve.band_hz == pytest.approx((10.0, 30_000.0))


# =================================================================================
# 4. the curve as an object: grids, exports, storage
# =================================================================================


class TestTargetCurveObject:
    def test_it_gives_its_own_grid_back(self, harman: TargetCurve) -> None:
        assert np.allclose(harman.evaluate(harman.freqs), harman.magnitude_db)
        assert len(harman) == len(harman.freqs) == len(harman.magnitude_db)
        assert harman.range_db[1] == pytest.approx(5.99147, abs=1e-4)

    def test_out_of_band_queries_hold_the_end_values(self, harman: TargetCurve) -> None:
        assert harman.gain_at(5.0) == pytest.approx(harman.gain_at(20.0))
        assert harman.gain_at(30_000.0) == pytest.approx(harman.gain_at(400.0))
        assert harman.in_band([10.0, 20.0, 400.0, 1_000.0]).tolist() == [False, True, True, False]

    def test_on_grid_puts_the_target_on_the_measurement_grid(self, harman: TargetCurve) -> None:
        on_grid = harman.on_grid(GRID)
        assert np.array_equal(on_grid.freqs, GRID)
        assert np.allclose(on_grid.magnitude_db, harman.evaluate(GRID))
        assert on_grid.name == harman.name
        assert on_grid.meta["points"] == GRID.size

    def test_restricted_to_a_band_keeps_the_band_edges(self, harman_full: TargetCurve) -> None:
        band = harman_full.restricted_to((30.0, 250.0))
        assert band.band_hz == pytest.approx((30.0, 250.0))
        assert band.gain_at(30.0) == pytest.approx(harman_full.gain_at(30.0))
        assert band.gain_at(250.0) == pytest.approx(harman_full.gain_at(250.0))
        with pytest.raises(TargetCurveError, match="0 < low < high"):
            band.restricted_to((250.0, 30.0))

    def test_extended_to_leaves_an_already_wide_curve_alone(self, harman_full: TargetCurve) -> None:
        assert harman_full.extended_to(50.0, 10_000.0) is harman_full
        assert harman_full.extended_to(20.0, 40_000.0).band_hz[1] == pytest.approx(40_000.0)

    def test_smoothing_flattens_a_sawtooth(self) -> None:
        freqs = np.geomspace(20.0, 20_000.0, 241)
        saw = np.tile([3.0, -3.0], 121)[: freqs.size]
        curve = TargetCurve(freqs=freqs, magnitude_db=saw, name="saw")
        smooth = curve.smoothed("1/3")
        assert smooth.meta["smoothing"] == "1/3"
        assert np.abs(smooth.magnitude_db).max() < np.abs(saw).max()
        assert curve.smoothed(None).meta["smoothing"] is None

    def test_it_becomes_a_transfer_function_for_plotting(self, harman: TargetCurve) -> None:
        transfer = harman.to_transfer()
        assert transfer.meta["kind"] == "target"
        assert np.allclose(transfer.magnitude_db, harman.magnitude_db)
        assert transfer.phase_deg is None

    def test_error_db_is_measured_minus_target(self, harman: TargetCurve) -> None:
        measured = harman.evaluate(GRID) + 4.0
        assert np.allclose(harman.error_db(measured, GRID), 4.0)
        assert np.allclose(harman.error_db(harman.magnitude_db), 0.0)
        # outside the band there is nothing to fix, so the error is reported as zero
        masked = harman.error_db(measured, GRID, band_hz=(100.0, 1_000.0))
        assert np.allclose(masked[(GRID < 100.0) | (GRID > 1_000.0)], 0.0)
        assert np.allclose(masked[(GRID >= 100.0) & (GRID <= 1_000.0)], 4.0)

    def test_error_db_needs_a_vector_that_matches_the_grid(self, harman: TargetCurve) -> None:
        with pytest.raises(TargetCurveError, match="expected"):
            harman.error_db([1.0, 2.0], GRID)

    def test_json_round_trip_is_exact(self, harman: TargetCurve) -> None:
        data = harman.to_json_dict()
        assert data["schema"] and data["kind"] == "curve"
        restored = TargetCurve.from_json_dict(json.loads(json.dumps(data)))
        assert np.array_equal(restored.freqs, harman.freqs)
        assert np.array_equal(restored.magnitude_db, harman.magnitude_db)
        assert restored.shaping == harman.shaping
        assert restored.meta == harman.meta
        assert restored.fingerprint == harman.fingerprint

    def test_json_files_round_trip(self, harman: TargetCurve, tmp_path: Path) -> None:
        path = harman.write_json(tmp_path / "target.json")
        assert json.loads(path.read_text())["name"] == "harman_target_curve"
        assert TargetCurve.read_json(path).fingerprint == harman.fingerprint

    def test_stored_curves_are_checked_on_the_way_back_in(self, harman: TargetCurve) -> None:
        payload = harman.to_json_dict()
        with pytest.raises(TargetCurveError, match="another target schema"):
            TargetCurve.from_json_dict({**payload, "schema": "minirew.target.v99"})
        for key in ("freqs", "magnitude_db"):
            missing = {k: v for k, v in payload.items() if k != key}
            with pytest.raises(TargetCurveError, match=f"missing {key!r}"):
                TargetCurve.from_json_dict(missing)
        with pytest.raises(TargetCurveError, match="not all numeric"):
            TargetCurve.from_json_dict({**payload, "freqs": ["a", "b"]})
        with pytest.raises(TargetCurveError, match="JSON object"):
            TargetCurve.from_json_dict([])  # type: ignore[arg-type]

    def test_the_fingerprint_follows_the_curve(self, harman: TargetCurve) -> None:
        assert len(harman.fingerprint) == 16
        assert harman.fingerprint != harman_target().fingerprint
        tampered = TargetCurve(
            freqs=harman.freqs.copy(), magnitude_db=harman.magnitude_db + 0.001, name="tampered"
        )
        assert tampered.fingerprint != harman.fingerprint

    def test_it_prints_itself(self, harman: TargetCurve) -> None:
        assert "20-400 Hz" in harman.summary()
        rows = harman.table(every=100).splitlines()
        assert rows[0].startswith("Hz")
        assert len(rows) == 2 + len(harman.freqs[::100])

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"freqs": [20.0, 100.0], "magnitude_db": [1.0]},
            {"freqs": [20.0], "magnitude_db": [1.0]},
            {"freqs": [20.0, 20.0], "magnitude_db": [1.0, 2.0]},
            {"freqs": [-20.0, 100.0], "magnitude_db": [1.0, 2.0]},
            {"freqs": [20.0, 1e9], "magnitude_db": [1.0, 2.0]},
            {"freqs": [20.0, 100.0], "magnitude_db": [1.0, float("nan")]},
        ],
    )
    def test_a_curve_has_to_be_a_curve(self, kwargs: dict) -> None:
        with pytest.raises(TargetCurveError):
            TargetCurve(**kwargs)

    def test_an_unsorted_curve_is_sorted_for_you(self) -> None:
        curve = TargetCurve(freqs=[1_000.0, 20.0], magnitude_db=[0.0, 6.0])
        assert curve.band_hz == pytest.approx((20.0, 1_000.0))
        assert curve.gain_at(20.0) == pytest.approx(6.0)


# =================================================================================
# 5. offset by reference level: measured dB SPL minus target dB SPL
# =================================================================================


class TestOffsetByReferenceLevel:
    def test_a_flat_offset_is_recovered_exactly(self, harman_full: TargetCurve) -> None:
        measured = harman_full.evaluate(GRID) + 7.0
        offset = offset_by_reference_level(measured, GRID, target=harman_full)
        assert offset.offset_db == pytest.approx(7.0, abs=1e-9)
        assert offset.max_abs_residual_db < 1e-9
        assert len(offset) == GRID.size
        # normalized curve = measured minus the offset, i.e. sitting on the target
        assert np.allclose(offset.curve_db, harman_full.evaluate(GRID))

    def test_spl_against_a_relative_target_is_the_trim_it_needs(
        self, harman_full: TargetCurve
    ) -> None:
        """The REW meaning: measured 75 dB SPL where the target says +x is a 75 dB offset."""
        measured = 75.0 + harman_full.evaluate(GRID)
        offset = harman_full.offset_by_reference_level(measured, GRID)
        assert offset.offset_db == pytest.approx(75.0, abs=1e-9)
        assert "75.00" in offset.summary()

    def test_a_band_excludes_what_the_crossover_removes(self, harman_full: TargetCurve) -> None:
        measured = harman_full.evaluate(GRID) + 2.0
        measured = np.where(GRID < 80.0, measured - 30.0, measured)  # a sub-only room mode
        whole = offset_by_reference_level(measured, GRID, target=harman_full)
        band = offset_by_reference_level(
            measured, GRID, target=harman_full, band_hz=(100.0, 8_000.0)
        )
        assert band.offset_db == pytest.approx(2.0, abs=1e-9)
        assert whole.offset_db < band.offset_db
        assert np.allclose(band.residual_db[(GRID < 100.0) | (GRID > 8_000.0)], 0.0)

    def test_median_ignores_a_single_huge_mode(self, harman_full: TargetCurve) -> None:
        measured = harman_full.evaluate(GRID) + 1.0
        measured[50] -= 40.0
        mean = offset_by_reference_level(measured, GRID, target=harman_full)
        median = offset_by_reference_level(measured, GRID, target=harman_full, method="median")
        assert median.offset_db == pytest.approx(1.0, abs=1e-6)
        assert mean.offset_db < median.offset_db - 0.05
        assert mean.mean_abs_residual_db > 0.0

    def test_it_refuses_nonsense(self, harman_full: TargetCurve) -> None:
        measured = harman_full.evaluate(GRID)
        with pytest.raises(TargetCurveError, match="unknown method"):
            offset_by_reference_level(measured, GRID, target=harman_full, method="energy")
        with pytest.raises(TargetCurveError, match="no measurement samples"):
            offset_by_reference_level(measured, GRID, target=harman_full, band_hz=(1e6, 2e6))
        with pytest.raises(TargetCurveError, match="expected"):
            offset_by_reference_level([1.0], GRID, target=harman_full)
        with pytest.raises(TargetCurveError, match="0 < low < high"):
            offset_by_reference_level(measured, GRID, target=harman_full, band_hz=(90.0, 80.0))

    def test_stored_offsets_round_trip(self, harman_full: TargetCurve) -> None:
        offset = harman_full.offset_by_reference_level(
            harman_full.evaluate(GRID) + 3.5, GRID, band_hz=(25.0, 200.0)
        )
        restored = ReferenceOffset.from_json_dict(json.loads(json.dumps(offset.to_json_dict())))
        assert restored.offset_db == pytest.approx(offset.offset_db)
        assert restored.band_hz == offset.band_hz
        assert np.array_equal(restored.residual_db, offset.residual_db)
        with pytest.raises(TargetCurveError, match="same length"):
            ReferenceOffset(freqs=[1.0, 2.0], curve_db=[1.0], residual_db=[1.0, 2.0], offset_db=0.0)


# =================================================================================
# 6. per channel class
# =================================================================================


class TestChannelClass:
    @pytest.mark.parametrize(
        ("word", "expected"),
        [
            ("satellite", ChannelClass.SATELLITE),
            ("main", ChannelClass.SATELLITE),
            ("full", ChannelClass.SATELLITE),
            ("sub", ChannelClass.SUBWOOFER),
            ("subwoofer", ChannelClass.SUBWOOFER),
            (" LFE ", ChannelClass.SUBWOOFER),
            (ChannelClass.SUBWOOFER, ChannelClass.SUBWOOFER),
        ],
    )
    def test_the_vocabulary_of_a_rig_file_is_understood(
        self, word: str, expected: ChannelClass
    ) -> None:
        assert ChannelClass.parse(word) is expected

    def test_an_unknown_class_is_an_error(self) -> None:
        with pytest.raises(TargetCurveError, match="unknown channel class"):
            ChannelClass.parse("tweeter")

    def test_a_channel_without_a_name_is_an_error(self) -> None:
        with pytest.raises(TargetCurveError, match="no name"):
            TargetSet(curve=harman_target()).assignment({"role": "sub"})


class TestTargetSet:
    def test_the_crossover_splits_the_curve(self, full: TargetCurve) -> None:
        assert abs(DEFAULT_CROSSOVER_HZ - 100.0) < 1e-9  # the vendored rig's crossover
        targets = TargetSet(curve=full)
        assert targets.band_for("subwoofer") == pytest.approx((20.0, 100.0))
        assert targets.band_for("satellite") == pytest.approx((100.0, 20_000.0))

    def test_a_satellite_is_not_asked_for_the_bass_lift(self, full: TargetCurve) -> None:
        targets = TargetSet(curve=full)
        satellite = targets.curve_for(ChannelClass.SATELLITE)
        subwoofer = targets.curve_for(ChannelClass.SUBWOOFER)
        # nothing below the crossover: the lift is not the satellite's to play
        assert satellite.band_hz[0] == pytest.approx(DEFAULT_CROSSOVER_HZ)
        assert subwoofer.band_hz[1] == pytest.approx(DEFAULT_CROSSOVER_HZ)
        # ...and where the file levels off (400 Hz) the satellite aim is flat, while the
        # sub's whole band is still on the shelf
        above = satellite.freqs > 400.0
        assert np.abs(satellite.magnitude_db[above]).max() < 0.05
        assert satellite.magnitude_db.max() < subwoofer.magnitude_db.max()
        assert subwoofer.gain_at(20.0) == pytest.approx(5.99, abs=0.02)
        assert satellite.name.endswith("-satellite")
        assert satellite.meta["band_hz"] == [100.0, 20_000.0]

    def test_the_crossover_moves_the_bands(self, full: TargetCurve) -> None:
        targets = TargetSet(curve=full, crossover_hz=80.0)
        assert targets.band_for("subwoofer") == pytest.approx((20.0, 80.0))
        assert targets.curve_for("subwoofer").band_hz[1] == pytest.approx(80.0)

    def test_a_crossover_outside_the_curve_band_is_clamped(self, harman: TargetCurve) -> None:
        targets = TargetSet(curve=harman, crossover_hz=800.0)  # the file stops at 400 Hz
        assert targets.band_for("subwoofer") == pytest.approx((20.0, 400.0))
        assert targets.band_for("satellite") == pytest.approx((400.0, 400.0))

    def test_a_crossover_that_leaves_no_band_says_so(self, harman: TargetCurve) -> None:
        targets = TargetSet(curve=harman, crossover_hz=800.0)  # the file stops at 400 Hz
        with pytest.raises(TargetCurveError, match="no band to aim at"):
            targets.curve_for("satellite")

    def test_the_subs_carry_lfe_by_default(self, full: TargetCurve) -> None:
        targets = TargetSet(curve=full)
        assert targets.carries_lfe("SubFront", "sub") is True
        assert targets.carries_lfe("L", "satellite") is False
        named = TargetSet(curve=full, lfe_channels=("SubBack",))
        assert named.carries_lfe("SubBack", "sub") is True
        assert named.carries_lfe("SubFront", "sub") is False
        none = TargetSet(curve=full, lfe_channels=())
        assert none.carries_lfe("SubBack", "sub") is False

    def test_a_whole_layout_resolves_at_once(self, full: TargetCurve) -> None:
        layout = AppConfig().layout
        targets = TargetSet(curve=full)
        assignments = targets.assignments_for(layout.speakers)
        assert [a.channel for a in assignments] == [s.name for s in layout.speakers]
        assert [a.channel_class for a in assignments if a.carries_lfe] == [
            ChannelClass.SUBWOOFER,
            ChannelClass.SUBWOOFER,
        ]
        assert len(targets.table(layout.speakers).splitlines()) == 2 + 2 + len(assignments)

    def test_channels_can_be_dicts_rig_specs_or_plain_names(self, full: TargetCurve) -> None:
        from minirew.config import Speaker
        from minirew.rig import ChannelSpec

        targets = TargetSet(curve=full)
        by_dict = targets.assignment({"name": "SubX", "kind": "sub"})
        by_speaker = targets.assignment(Speaker(name="SubX", output=6, role="sub"))
        by_spec = targets.assignment(ChannelSpec(name="SubX", output=6, kind="sub"))
        by_name = targets.assignment("SubX")
        assert by_dict.channel_class is ChannelClass.SUBWOOFER
        assert by_speaker.channel_class is ChannelClass.SUBWOOFER
        assert by_spec.band_hz == by_dict.band_hz == by_speaker.band_hz
        assert by_name.channel_class is ChannelClass.SATELLITE
        assert targets.assignment("M", "sub").channel_class is ChannelClass.SUBWOOFER

    def test_a_single_channel_band_can_be_overridden(self, full: TargetCurve) -> None:
        targets = TargetSet(curve=full)
        assignment = targets.assignment("L", "satellite", band_hz=(60.0, 20_000.0))
        assert assignment.band_hz == pytest.approx((60.0, 20_000.0))
        assert assignment.curve.band_hz[0] == pytest.approx(60.0)

    def test_gridding_replaces_every_grid(self, full: TargetCurve) -> None:
        targets = TargetSet(curve=full).gridded(GRID)
        assert targets.curve.meta["points"] == GRID.size
        assert targets.curve_for("subwoofer").band_hz == pytest.approx((20.0, 100.0))

    def test_it_refuses_an_impossible_crossover(self, full: TargetCurve) -> None:
        with pytest.raises(TargetCurveError, match="crossover_hz"):
            TargetSet(curve=full, crossover_hz=0.0)
        with pytest.raises(TargetCurveError, match="lfe_band_hz"):
            TargetSet(curve=full, lfe_band_hz=(120.0, 20.0))

    def test_summary_says_what_it_will_aim_at(self, full: TargetCurve) -> None:
        text = TargetSet(curve=full).summary()
        assert "crossover 100 Hz" in text
        assert "LFE +10 dB on every sub" in text
        assert "LFE +10 dB on nothing" in TargetSet(curve=full, lfe_channels=()).summary()


class TestTargetAssignment:
    def test_lfe_content_is_ten_db_hotter_in_the_lfe_band_only(self, targets: TargetSet) -> None:
        sub = targets.assignment("SubFront", "sub")
        assert sub.carries_lfe
        assert sub.lfe_offset_db == pytest.approx(LFE_OFFSET_DB)
        probe = np.array([25.0, 60.0, 120.0, 121.0, 2_000.0])
        assert np.allclose(sub.lfe_level_db(probe)[:3], sub.evaluate(probe[:3]) + 10.0, atol=1e-9)
        assert np.allclose(sub.lfe_level_db(probe)[3:], sub.evaluate(probe[3:]), atol=1e-9)

    def test_a_channel_that_carries_no_lfe_says_so(self, targets: TargetSet) -> None:
        left = targets.assignment("L", "satellite")
        with pytest.raises(TargetCurveError, match="does not carry LFE"):
            left.lfe_level_db([40.0])

    def test_the_error_is_zero_outside_the_channels_band(self, targets: TargetSet) -> None:
        sub = targets.assignment("SubFront", "sub")
        measured = sub.evaluate(GRID) + 5.0
        error = sub.error_db(measured, GRID)
        assert np.allclose(error[GRID > 100.0], 0.0)
        assert np.allclose(error[(GRID >= 20.0) & (GRID <= 100.0)], 5.0)
        offset = sub.offset_by_reference_level(measured, GRID)
        assert offset.offset_db == pytest.approx(5.0, abs=1e-9)

    def test_an_assignment_can_be_resampled(self, targets: TargetSet) -> None:
        sub = targets.assignment("SubFront", "sub").on_grid(GRID)
        assert sub.curve.band_hz[0] == pytest.approx(20.0)
        assert sub.curve.meta["points"] == GRID.size

    def test_an_assignment_records_the_exact_target_it_used(self, targets: TargetSet) -> None:
        sub = targets.assignment("SubFront", "sub")
        payload = json.loads(json.dumps(sub.to_json_dict()))
        assert payload["kind"] == "assignment"
        assert payload["fingerprint"] == sub.fingerprint
        restored = TargetAssignment.from_json_dict(payload)
        assert restored == sub
        assert restored.fingerprint == sub.fingerprint
        assert "LFE +10 dB" in sub.summary()

    def test_a_tampered_assignment_is_refused(self, targets: TargetSet, tmp_path: Path) -> None:
        sub = targets.assignment("SubFront", "sub")
        payload = sub.to_json_dict()
        payload["curve"]["magnitude_db"] = [v + 6.0 for v in payload["curve"]["magnitude_db"]]
        path = tmp_path / "assignment.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        with pytest.raises(TargetCurveError, match="fingerprint"):
            TargetAssignment.from_json_dict(json.loads(path.read_text()))
        with pytest.raises(TargetCurveError, match="missing its 'curve'"):
            TargetAssignment.from_json_dict({"channel": "L"})
        with pytest.raises(TargetCurveError, match="which band"):
            TargetAssignment.from_json_dict({"channel": "L", "curve": sub.curve.to_json_dict()})

    def test_an_assignment_writes_a_file(self, targets: TargetSet, tmp_path: Path) -> None:
        sub = targets.assignment("SubFront", "sub")
        path = sub.write_json(tmp_path / "sub.json")
        assert TargetAssignment.from_json_dict(json.loads(path.read_text())) == sub

    def test_an_assignment_has_to_have_a_band(self, targets: TargetSet) -> None:
        with pytest.raises(TargetCurveError, match="band_hz"):
            TargetAssignment(
                channel="L",
                channel_class="satellite",
                curve=targets.curve,
                band_hz=(200.0, 100.0),
            )


class TestRunDirectoryStorage:
    """The acceptance promise: a session can record the exact target it optimized against."""

    def test_a_whole_set_survives_a_round_trip(self) -> None:
        targets = TargetSet(
            curve=load_target_curve(HARMAN_FILE, extend_to_hz=(20.0, 20_000.0)),
            crossover_hz=80.0,
            lfe_channels=("SubFront", "SubBack"),
            name="run-2026-12-25",
        )
        payload = json.loads(json.dumps(targets.to_json_dict()))
        assert payload["schema"]
        restored = TargetSet.from_json_dict(payload)
        assert restored.fingerprint == targets.fingerprint
        assert restored.lfe_channels == ("SubFront", "SubBack")
        assert restored.band_for("subwoofer") == pytest.approx((20.0, 80.0))

    def test_a_written_file_reopens_identically(self, tmp_path: Path) -> None:
        targets = TargetSet(curve=harman_target(), name="house")
        path = targets.write_json(tmp_path / "target-set.json")
        reopened = TargetSet.read_json(path)
        assert reopened.fingerprint == targets.fingerprint
        assert reopened.curve.fingerprint == targets.curve.fingerprint

    def test_stored_sets_are_validated(self) -> None:
        with pytest.raises(TargetCurveError, match="missing its 'curve'"):
            TargetSet.from_json_dict({"schema": "minirew.target.v1"})
        with pytest.raises(TargetCurveError, match="JSON object"):
            TargetSet.from_json_dict("nope")  # type: ignore[arg-type]
        with pytest.raises(TargetCurveError, match="another target schema"):
            TargetSet.from_json_dict(
                {"curve": {"freqs": [20, 100], "magnitude_db": [0, 0]}, "schema": "x"}
            )


# =================================================================================
# 7. the config file's [target] section
# =================================================================================


class TestConfigBridge:
    @pytest.mark.parametrize(
        "kwargs",
        [
            {"kind": "harman"},
            {"kind": "flat", "shelf_db": 6.0, "shelf_hz": 120.0},
            {"kind": "flat", "tilt_db_per_octave": -3.0},
            {"kind": "points", "points": [[100.0, 3.0], [1_000.0, 0.0]]},
        ],
    )
    def test_resolve_is_exactly_evaluate(self, kwargs: dict) -> None:
        config = ConfigTargetCurve(smoothing=None, **kwargs)
        curve = config.resolve()
        probe = np.geomspace(20.0, 20_000.0, 700)
        assert np.allclose(curve.evaluate(probe), config.evaluate(probe), atol=1e-9)
        assert curve.name == f"config:{config.kind}"

    def test_the_default_section_arrives_smoothed_and_wide(self) -> None:
        curve = AppConfig().target.resolve()
        assert curve.meta["smoothing"] == "1/6"
        assert curve.band_hz[1] == pytest.approx(20_000.0)

    def test_a_file_target_resolves_through_the_library(self, tmp_path: Path) -> None:
        path = write(tmp_path, "# Freq(Hz) Magnitude(dB)\n20 6.0\n400 0.0\n")
        config = ConfigTargetCurve(kind="file", path=str(path), smoothing=None)
        curve = config.resolve()
        assert curve.gain_at(20.0) == pytest.approx(6.0)
        assert curve.source == str(path)
        assert curve.band_hz[1] == pytest.approx(20_000.0)

    def test_the_users_mso_curve_is_a_config_one_liner(self) -> None:
        config = ConfigTargetCurve(
            kind="file", path=str(HARMAN_FILE), smoothing=None, max_frequency_hz=20_000.0
        )
        targets = config.target_set(AppConfig().layout)
        sub = targets.assignment("SubFront", "sub")
        assert sub.evaluate([20.0])[0] == pytest.approx(5.99, abs=0.02)
        assert sub.carries_lfe is True

    def test_the_crossover_comes_from_the_layout(self) -> None:
        config = AppConfig()
        targets = config.target.target_set(config.layout)
        # every satellite in the shipped layout is crossed at 100 Hz
        assert targets.crossover_hz == pytest.approx(100.0)
        assert targets.lfe_channels == ("SubFront", "SubBack")
        assert config.target.target_set(crossover_hz=60.0).crossover_hz == pytest.approx(60.0)
        assert config.target.target_set().crossover_hz == pytest.approx(DEFAULT_CROSSOVER_HZ)


class TestSmallGuards:
    """The corners that are cheap to prove and expensive to get wrong later."""

    def test_an_empty_grid_is_refused(self) -> None:
        with pytest.raises(TargetCurveError, match="empty frequency grid"):
            Shaping(bass_gain_db=6.0).apply([])
        with pytest.raises(TargetCurveError, match="empty frequency grid"):
            bass_shelf_db([], 6.0)

    def test_a_describe_mentions_every_term_it_applied(self) -> None:
        shape = Shaping(bass_gain_db=6.0, presence_gain_db=1.5, tilt_db_per_octave=-1.0)
        text = shape.describe()
        assert "bass +6 dB below 105 Hz (24 dB/oct)" in text
        assert "presence +1.5 dB at 3000 Hz (2 oct)" in text
        assert "tilt -1 dB/oct about 1000 Hz" in text

    def test_blank_lines_in_a_curve_file_are_ignored(self, tmp_path: Path) -> None:
        text = "\n# Freq(Hz) Magnitude(dB)\n\n20 6.0\n\n1000 0.0\n\n"
        assert load_target_curve(write(tmp_path, text)).gain_at(20.0) == pytest.approx(6.0)

    def test_nan_and_inf_are_not_numbers_a_curve_can_be_made_of(self, tmp_path: Path) -> None:
        with pytest.raises(TargetCurveError, match="non-finite"):
            load_target_curve(write(tmp_path, "20 nan\n1000 0.0\n"))
        with pytest.raises(TargetCurveError, match="non-finite"):
            load_target_curve(write(tmp_path, "20 inf\n1000 0.0\n"))

    def test_smoothing_is_available_at_load_time(self) -> None:
        curve = load_target_curve(HARMAN_FILE, smoothing="1/6")
        assert curve.meta["smoothing"] == "1/6"

    def test_a_kept_phase_column_survives_storage(self) -> None:
        curve = load_target_curve(HARMAN_FILE, keep_phase=True)
        restored = TargetCurve.from_json_dict(json.loads(json.dumps(curve.to_json_dict())))
        assert restored.phase_deg is not None
        assert np.allclose(restored.phase_deg, curve.phase_deg)
        with pytest.raises(TargetCurveError, match="phase has"):
            TargetCurve(freqs=[20.0, 100.0], magnitude_db=[0.0, 0.0], phase_deg=[1.0])

    def test_the_objects_only_compare_with_themselves(self, harman: TargetCurve) -> None:
        assert harman != "not a curve"
        assert harman != harman_target()
        assignment = TargetSet(curve=harman).assignment("L", "satellite")
        assert assignment != 7
        offset = harman.offset_by_reference_level(harman.evaluate(harman.freqs), harman.freqs)
        assert offset != "not an offset"
        assert offset == offset
        assert len(assignment) == len(assignment.curve)

    def test_a_reference_offset_needs_a_band_too(self) -> None:
        with pytest.raises(TargetCurveError, match="0 < low < high"):
            ReferenceOffset(
                freqs=[1.0], curve_db=[1.0], residual_db=[1.0], offset_db=0.0, band_hz=(10.0, 5.0)
            )

    def test_stored_offsets_and_assignments_are_checked_for_shape(self) -> None:
        with pytest.raises(TargetCurveError, match="JSON object"):
            ReferenceOffset.from_json_dict(3)  # type: ignore[arg-type]
        with pytest.raises(TargetCurveError, match="another target schema"):
            ReferenceOffset.from_json_dict({"schema": "minirew.target.v99"})
        with pytest.raises(TargetCurveError, match="JSON object"):
            TargetAssignment.from_json_dict("nope")  # type: ignore[arg-type]

    def test_an_assignment_needs_a_sane_lfe_band(self, full: TargetCurve) -> None:
        with pytest.raises(TargetCurveError, match="lfe_band_hz"):
            TargetAssignment(
                channel="Sub",
                channel_class="subwoofer",
                curve=full,
                band_hz=(20.0, 100.0),
                lfe_band_hz=(0.0, 100.0),
            )
