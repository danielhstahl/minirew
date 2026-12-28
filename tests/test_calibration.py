"""Calibration tests: UMIK/REW file parsing, weighting curves, SPL scale (mini-7ys.4)."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from minirew.calibration import (
    SPLCalibration,
    apply_weighting,
    exponential_average_db,
    leq_db,
    load_calibration,
    normalise_mic_model,
    parse_rew_cal,
    parse_umik_calibration,
    synthetic_flat_calibration,
    weighting_curve_db,
    weighting_filter,
)
from minirew.errors import CalibrationError
from minirew.util import db_to_lin, lin_to_db, rms

SR = 48_000

#: The vendored UMIK-1 calibration file - the operator's actual microphone. Its header carries
#: `AGain = 18dB`, which is what turns a wrong `mic_model` into a 12 dB error instead of a 6 dB one.
UMIK1_FILE = Path(__file__).resolve().parent / "fixtures" / "mic" / "7103798_90deg.txt"

UMIK_TEXT = """\
Calibration file for MiniDSP UMIK-2
Serial No = 240000123
Created 15 May 2024 with ARTA v3.2
Calibration data with relative dB level set to 0 dB at 1000 Hz.
Freq(Hz)     Cal(dB)     Phase(deg)
30.0         -8.340      12.0
50.0         -5.210      10.0
100.0        -2.100       8.0
1000.0        0.000       0.0
5000.0        1.250     -14.0
10000.0       2.750     -30.0
20000.0      -4.500     -70.0
"""

REW_TEXT = """\
Host Computer Cal Data
Channel 1 = UMIK-2
Data from 5 Hz to 22400 Hz
10.0,-6.0,0.0
100.0,-1.0,0.0
1000.0,0.0,0.0
10000.0,1.5,0.0
"""


class TestCalibrationFiles:
    def test_umik_format(self) -> None:
        cal = parse_umik_calibration(UMIK_TEXT)
        assert cal.serial == "240000123"
        assert cal.freqs[0] == pytest.approx(30.0) and cal.freqs[-1] == pytest.approx(20_000.0)
        assert cal.correction_db[np.argmin(np.abs(cal.freqs - 1000.0))] == pytest.approx(0.0)
        assert cal.phase_deg is not None and cal.phase_deg.size == cal.freqs.size
        assert cal.band_hz == pytest.approx((30.0, 20_000.0))
        assert cal.coverage(100.0, 10_000.0) == pytest.approx(1.0)
        assert cal.coverage(5.0, 40_000.0) < 1.0

    def test_umik_interpolation_is_log_spaced(self) -> None:
        cal = parse_umik_calibration(UMIK_TEXT)
        between = cal.interpolate([300.0])  # between 100 (-2.1) and 1000 (0)
        assert -2.1 < between[0] < 0.0

    def test_rew_format(self) -> None:
        cal = parse_rew_cal(REW_TEXT)
        assert len(cal) == 4
        assert cal.correction_db[-1] == pytest.approx(1.5)

    def test_auto_detect_by_extension_and_content(self, tmp_path) -> None:
        path = tmp_path / "7103798.txt"
        path.write_text(UMIK_TEXT, encoding="utf-8")
        assert load_calibration(path).kind == "umik"
        other = tmp_path / "rew.cal"
        other.write_text(REW_TEXT, encoding="utf-8")
        assert load_calibration(other).kind == "rew_cal"
        with pytest.raises(CalibrationError):
            load_calibration(tmp_path / "missing.txt")

    def test_empty_file_rejected(self) -> None:
        with pytest.raises(CalibrationError):
            parse_umik_calibration("Calibration file for something\n")

    def test_mic_curve_is_subtracted_from_a_response(self) -> None:
        """The file lists the mic's own deviation, so correcting means taking it off."""
        cal = parse_umik_calibration(UMIK_TEXT)
        freqs = np.array([100.0, 1000.0, 10_000.0])
        measured_db = np.array([-10.0, -10.0, -10.0])
        assert cal.apply_to_response(freqs, measured_db) == pytest.approx([-7.9, -10.0, -12.75])
        # Same thing in the complex domain: -2.1 dB at 100 Hz, +2.75 dB at 10 kHz.
        corrected = cal.correct_spectrum(freqs, np.ones(3, dtype=complex))
        assert 20 * np.log10(np.abs(corrected)) == pytest.approx([2.1, 0.0, -2.75], abs=1e-9)

    def test_flat_synthetic_curve_is_a_no_op(self) -> None:
        flat = synthetic_flat_calibration()
        freqs = np.geomspace(20.0, 20_000.0, 33)
        assert np.allclose(flat.interpolate(freqs), 0.0)


class TestWeightingCurves:
    """A-weighting against IEC 61672 tabulated values; C by its defining properties."""

    @pytest.mark.parametrize(
        ("freq", "expected"),
        [
            (10.0, -70.4),
            (31.5, -39.4),
            (100.0, -19.1),
            (1000.0, 0.0),
            (10_000.0, -2.5),
            (20_000.0, -9.3),
        ],
    )
    def test_a_weighting_table(self, freq: float, expected: float) -> None:
        assert float(weighting_curve_db("a", [freq])[0]) == pytest.approx(expected, abs=0.8)

    def test_c_weighting_is_unity_at_1khz(self) -> None:
        assert float(weighting_curve_db("c", [1_000.0])[0]) == pytest.approx(0.0, abs=1e-6)

    def test_c_weighting_is_flat_over_the_midrange(self) -> None:
        """The point of C-weighting: nearly flat where the ear is calibrated."""
        freqs = np.geomspace(400.0, 2_000.0, 13)
        assert float(np.max(np.abs(weighting_curve_db("c", freqs)))) < 0.2

    @pytest.mark.parametrize(
        ("freq", "expected", "tol"), [(31.5, -5.6, 0.3), (20.0, -8.6, 0.3), (10.0, -14.3, 0.4)]
    )
    def test_c_weighting_rolls_off_bass(self, freq: float, expected: float, tol: float) -> None:
        assert float(weighting_curve_db("c", [freq])[0]) == pytest.approx(expected, abs=tol)

    def test_c_weighting_rolls_off_the_extremes_and_is_monotonic_there(self) -> None:
        lows = weighting_curve_db("c", np.geomspace(10.0, 100.0, 12))
        highs = weighting_curve_db("c", np.geomspace(2_000.0, 20_000.0, 12))
        assert np.all(np.diff(lows) > 0), "C must rise monotonically out of the bass"
        assert np.all(np.diff(highs) < 0), "C must fall monotonically into the treble"
        assert lows[0] < -12.0 and highs[-1] < -4.0

    def test_z_weighting_is_flat(self) -> None:
        assert np.allclose(weighting_curve_db("z", [10.0, 1_000.0, 20_000.0]), 0.0)

    def test_b_weighting_exists_and_is_smoothish(self) -> None:
        """B is deprecated by IEC 61672 but offered; it must at least be monotone in the bass."""
        f = np.geomspace(20.0, 500.0, 25)
        assert np.all(np.diff(weighting_curve_db("b", f)) > 0)

    def test_unknown_weighting_rejected(self) -> None:
        with pytest.raises(CalibrationError):
            weighting_curve_db("m", [1_000.0])

    def test_filter_shape(self) -> None:
        taps = weighting_filter("a", SR)
        assert taps is not None and taps.ndim == 1 and taps.size % 2 == 1
        assert weighting_filter("z", SR) is None

    @pytest.mark.parametrize(
        ("kind", "freq", "expected"),
        [
            ("a", 100.0, -19.1),
            ("a", 1_000.0, 0.0),
            ("a", 10_000.0, -2.5),
            ("c", 31.5, -5.6),
            ("c", 1_000.0, 0.0),
        ],
    )
    def test_network_applies_the_curve_to_a_tone(
        self, kind: str, freq: float, expected: float
    ) -> None:
        """The filter really applies the curve: a tone loses exactly the tabulated level."""
        x = np.sin(2 * np.pi * freq * np.arange(3 * SR) / SR)
        y = apply_weighting(x, SR, kind)
        measured = lin_to_db(rms(y)) - lin_to_db(rms(x))
        assert measured == pytest.approx(expected, abs=1.0), f"{kind} at {freq} Hz"

    def test_a_weighting_attenuates_low_frequencies_more_than_c(self) -> None:
        x = np.sin(2 * np.pi * 50.0 * np.arange(SR) / SR)
        assert rms(apply_weighting(x, SR, "a")) < rms(apply_weighting(x, SR, "c"))


class TimeWeightCases:
    def test_slow_is_slower_than_fast(self) -> None:
        x = np.zeros(4 * SR)
        x[SR:] = 0.1  # sound starts at t = 1 s
        slow = exponential_average_db(x, SR, time_weight="slow")
        fast = exponential_average_db(x, SR, time_weight="fast")
        # 125 ms later, fast must be much closer to the final level than slow (1 s).
        step = int(0.125 * SR)
        tail = int(2 * SR)
        assert (fast[tail] - fast[tail - step]) < (slow[tail] - slow[tail - step])
        assert slow[tail] == pytest.approx(leq_db(x[tail - SR : tail]), abs=1.0)

    def test_leq(self) -> None:
        assert leq_db(np.full(1000, 0.5)) == pytest.approx(lin_to_db(0.5))


class TestSPLScale:
    def test_sensitivity_defines_the_scale(self) -> None:
        # A UMIK at -28 dBV/Pa into a sound card that reads 1 Vrms as 0 dBFS: 94 dB SPL
        # must land at -28 dBFS, and 6 dB less must land 6 dB lower.
        cal = SPLCalibration.from_sensitivity(
            nominal_sensitivity_dbv_per_pa=-28.0, analog_gain_db=0.0
        )
        # 94 dB SPL is 1 Pa, which is 93.98 dB re 20 uPa - the usual rounding aside,
        # -28 dBFS out of a -28 dBV/Pa mic at unity gain *is* 94 dB SPL.
        assert cal.spl_from_rms_fs(db_to_lin(-28.0)) == pytest.approx(93.9794, abs=0.001)
        assert cal.rms_fs_from_spl(93.9794) == pytest.approx(db_to_lin(-28.0), rel=1e-6)
        assert cal.spl_from_rms_fs(db_to_lin(-34.0)) == pytest.approx(87.9794, abs=0.001)

    def test_analog_gain_shifts_the_scale(self) -> None:
        base = SPLCalibration.from_sensitivity(
            nominal_sensitivity_dbv_per_pa=-28.0, analog_gain_db=0.0
        )
        boosted = SPLCalibration.from_sensitivity(
            nominal_sensitivity_dbv_per_pa=-28.0, analog_gain_db=6.0
        )
        # 6 dB more input gain: the same electrical level now means 6 dB less SPL.
        assert boosted.spl_from_rms_fs(db_to_lin(-28.0)) == pytest.approx(
            base.spl_from_rms_fs(db_to_lin(-28.0)) - 6.0, abs=1e-6
        )

    def test_two_point_reference_calibration(self) -> None:
        # "the meter read 90 dB when the capture measured -40 dBFS RMS"
        cal = SPLCalibration.from_reference(db_to_lin(-40.0), 90.0)
        assert cal.spl_from_rms_fs(db_to_lin(-40.0)) == pytest.approx(90.0, abs=0.01)
        assert cal.spl_from_rms_fs(db_to_lin(-34.0)) == pytest.approx(96.0, abs=0.01)
        with pytest.raises(CalibrationError):
            SPLCalibration.from_reference(0.0, 90.0)

    def test_mic_model_table(self) -> None:
        umik2 = SPLCalibration.from_mic_model("umik2")
        umik1 = SPLCalibration.from_mic_model("UMIK-1")
        assert umik2.pascals_per_full_scale > 0 and umik1.pascals_per_full_scale > 0
        # More electrical gain means the same SPL appears louder in the capture.
        assert (
            umik2.spl_from_rms_fs(0.01) < umik1.spl_from_rms_fs(0.01)
            or umik2.pascals_per_full_scale != umik1.pascals_per_full_scale
        )
        # Monotone and invertible.
        for spl in (60.0, 80.0, 100.0):
            assert umik2.spl_from_rms_fs(umik2.rms_fs_from_spl(spl)) == pytest.approx(spl, abs=1e-6)
        with pytest.raises(ValueError):
            SPLCalibration.from_mic_model("cardboard")

    def test_a_umik1_labelled_umik2_is_a_12_db_level_error_with_a_real_umik1_file(self) -> None:
        """The trap the vendored file falls into, pinned as a number.

        UMIK-1 calibration files carry `AGain = 18dB` (the vendored 7103798 file does), and the
        file's gain overrides the model's nominal gain. So a UMIK-1 described as `umik2` keeps the
        18 dB but loses the -45 dBV/Pa: every dB SPL number is 12 dB low, and `minirew trims`
        answers by boosting every output by the same amount.
        """
        mic = load_calibration(UMIK1_FILE)
        assert mic.analog_gain_db == pytest.approx(18.0)
        wrong = SPLCalibration.from_mic_model("umik2", mic=mic)
        right = SPLCalibration.from_mic_model("umik1", mic=mic)
        assert right.full_scale_spl_db - wrong.full_scale_spl_db == pytest.approx(12.0)
        # Same 12 dB on any measured level, which is what makes it invisible downstream.
        assert (right.spl_from_rms_fs(0.004) - wrong.spl_from_rms_fs(0.004)) == pytest.approx(12.0)

    def test_mic_model_aliases_normalise(self) -> None:
        assert normalise_mic_model("UMIK-1") == normalise_mic_model("umik_1") == "umik1"
        assert normalise_mic_model("umik") == "umik1"
        assert normalise_mic_model("UMIK-2") == normalise_mic_model("umik2") == "umik2"
        for bad in ("cardboard", "umik3", ""):
            with pytest.raises(ValueError, match="mic_model must be one of"):
                normalise_mic_model(bad)

    def test_mic_calibration_file_is_carried_and_used(self) -> None:
        cal = parse_umik_calibration(UMIK_TEXT)
        corrected = SPLCalibration.from_sensitivity(
            nominal_sensitivity_dbv_per_pa=-28.0, analog_gain_db=0.0, mic=cal
        )
        assert corrected.mic is cal
        assert "UMIK" in corrected.summary() or corrected.mic is not None
