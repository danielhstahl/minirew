"""SPL metering and gain-trim solving (mini-7ys.4 acceptance criteria)."""

from __future__ import annotations

import numpy as np
import pytest

from conftest import tone
from minirew.calibration import SPLCalibration, apply_weighting
from minirew.errors import MinirewError
from minirew.spl import (
    SPLMeter,
    SPLReading,
    TrimLimits,
    average_spl_readings,
    measure_spl,
    noise_floor_dbfs,
    solve_gain_trims,
)
from minirew.util import db_to_lin, energy_mean_db, lin_to_db, rms

SR = 48_000
CAL = SPLCalibration.from_sensitivity(nominal_sensitivity_dbv_per_pa=-28.0, analog_gain_db=0.0)


def pink(
    samplerate: int, seconds: float, *, seed: int = 3, level_dbfs: float = -25.0
) -> np.ndarray:
    from minirew.signals import make_noise

    return make_noise(seconds, samplerate, color="pink", rms_level_dbfs=level_dbfs, seed=seed)


class TestWeightingApplication:
    def test_weighting_is_applied_in_the_frequency_domain(self) -> None:
        """White noise through C-weighting loses the band-averaged curve, not a flat offset."""
        from minirew.fake import mean_weighting_db
        from minirew.signals import make_noise

        x = make_noise(4.0, SR, color="white", rms_level_dbfs=-25.0, seed=1)
        y = apply_weighting(x, SR, "c")
        expected = mean_weighting_db((20.0, 20_000.0), "c")
        assert lin_to_db(rms(y)) - lin_to_db(rms(x)) == pytest.approx(expected, abs=1.0)
        # ... and the same signal is barely touched by Z-weighting.
        assert lin_to_db(rms(apply_weighting(x, SR, "z"))) - lin_to_db(rms(x)) == pytest.approx(
            0.0, abs=0.1
        )

    def test_a_weighting_reduces_bass_heavy_signal_more_than_c(self) -> None:
        x = tone(40.0, 1.0, SR, level_dbfs=-20.0)
        assert rms(apply_weighting(x, SR, "a")) < rms(apply_weighting(x, SR, "c")) * 0.5

    def test_weighting_does_not_change_sample_count_or_add_dc(self) -> None:
        x = pink(SR, 0.5)
        y = apply_weighting(x, SR, "a")
        assert y.shape == x.shape
        assert abs(float(np.mean(y))) < 0.01

    def test_c_weighting_is_the_reference_for_an_spl_meter(self) -> None:
        """A 1 kHz tone is the one frequency where every network agrees."""
        x = tone(1_000.0, 1.0, SR, level_dbfs=-30.0)
        readings = [measure_spl(x, SR, CAL, weighting=w).spl_db for w in ("z", "c", "a")]
        assert readings[0] == pytest.approx(readings[1], abs=0.05)
        assert readings[0] == pytest.approx(readings[2], abs=0.05)


class TestTimeWeighting:
    def test_slow_and_fast_converge_on_a_steady_tone(self) -> None:
        x = tone(1_000.0, 6.0, SR, level_dbfs=-25.0)
        slow = SPLMeter(CAL, weighting="c", time_weight="slow").trace(x, SR)
        fast = SPLMeter(CAL, weighting="c", time_weight="fast").trace(x, SR)
        assert slow[-1] == pytest.approx(fast[-1], abs=0.5)
        assert slow.size == x.size

    def test_fast_settles_before_slow(self) -> None:
        x = np.zeros(3 * SR)
        x[SR:] = tone(1_000.0, 2.0, SR, level_dbfs=-25.0)
        slow = SPLMeter(CAL, time_weight="slow").trace(x, SR)
        fast = SPLMeter(CAL, time_weight="fast").trace(x, SR)
        at = SR + int(0.2 * SR)  # 200 ms into the tone
        assert fast[at] > slow[at]
        assert fast[at] > fast[SR + int(0.02 * SR)]


class TestAbsoluteLevel:
    def test_reading_matches_the_calibration_chain(self) -> None:
        """-28 dBFS RMS from a -28 dBV/Pa mic is 1 Pa, i.e. ~94 dB SPL."""
        x = tone(1_000.0, 2.0, SR, level_dbfs=-28.0)  # sine: RMS = peak/sqrt(2)
        reading = measure_spl(x, SR, CAL, weighting="z")
        assert reading.spl_db == pytest.approx(94.0 - 3.0103, abs=0.1)
        assert reading.leq_dbfs == pytest.approx(-31.0, abs=0.1)
        assert reading.peak_dbfs == pytest.approx(-28.0, abs=0.05)

    def test_level_tracks_amplitude(self) -> None:
        base = None
        for step in (0.0, 3.0, 6.0, -6.0):
            x = tone(500.0, 1.0, SR, level_dbfs=-30.0 + step)
            reading = measure_spl(x, SR, CAL, weighting="z")
            if base is None:
                base = reading.spl_db
            assert reading.spl_db == pytest.approx(base + step, abs=0.05)

    def test_noise_floor_and_reliability(self) -> None:
        x = tone(1_000.0, 1.0, SR, level_dbfs=-40.0)
        good = measure_spl(x, SR, CAL, weighting="c", noise_floor_dbfs=-90.0)
        bad = measure_spl(x, SR, CAL, weighting="c", noise_floor_dbfs=-42.0)
        assert good.snr_db == pytest.approx(good.leq_dbfs + 90.0, abs=1e-6)
        assert good.reliable and not bad.reliable

    def test_noise_floor_uses_the_quietest_block(self) -> None:
        """Crossover pre-ring in front of the sweep must not be counted as noise."""

        rng = np.random.default_rng(4)
        clean = rng.standard_normal(int(0.3 * SR)) * db_to_lin(-95.0)
        pre_ring = tone(3_000.0, 0.3, SR, level_dbfs=-45.0)
        assert noise_floor_dbfs(np.concatenate([clean, pre_ring]), SR) == pytest.approx(
            -95.0, abs=0.7
        )
        # -45 dBFS *peak* sine is -48 dBFS RMS, and it is louder everywhere.
        assert noise_floor_dbfs(pre_ring, SR) == pytest.approx(-48.0, abs=0.3)

    def test_the_floor_is_computed_with_the_reading_weighting(self) -> None:
        """A sub sweep read with C-weighting must be compared with a C-weighted floor."""
        from minirew.signals import make_noise

        sub = make_noise(2.0, SR, color="pink", rms_level_dbfs=-20.0, seed=3, band_hz=(20.0, 150.0))
        plain = noise_floor_dbfs(sub, SR)
        weighted = noise_floor_dbfs(sub, SR, weighting="c")
        assert weighted < plain - 1.0

    def test_meter_rejects_too_little_data(self) -> None:
        with pytest.raises(MinirewError):
            SPLMeter(CAL).measure(np.zeros(8), SR)


class TestAveraging:
    def test_energy_mean_of_two_equal_readings(self) -> None:
        readings = [
            SPLReading(spl_db=75.0, leq_dbfs=-30.0, peak_dbfs=-25.0, target_db=75.0),
            SPLReading(spl_db=75.0, leq_dbfs=-30.0, peak_dbfs=-25.0, target_db=75.0),
        ]
        assert average_spl_readings(readings).spl_db == pytest.approx(75.0, abs=1e-6)
        assert energy_mean_db([70.0, 76.0]) > 73.0

    def test_median_ignores_an_outlier_position(self) -> None:
        values = [75.0, 75.2, 74.8, 95.0]
        readings = [SPLReading(spl_db=v, leq_dbfs=v - 100.0, peak_dbfs=v - 95.0) for v in values]
        assert average_spl_readings(readings, method="median").spl_db == pytest.approx(
            np.median(values), abs=1e-6
        )
        assert average_spl_readings(readings, method="energy").spl_db > 80.0

    def test_empty_average_raises(self) -> None:
        with pytest.raises(MinirewError):
            average_spl_readings([])


def _readings(levels: dict[str, float], target: float = 75.0) -> list[SPLReading]:
    return [
        SPLReading(
            spl_db=value,
            leq_dbfs=value - 100.0,
            peak_dbfs=value - 95.0,
            channel=name,
            target_db=target,
        )
        for name, value in levels.items()
    ]


class TestTrimSolver:
    def test_trims_are_the_signed_level_error(self) -> None:
        plan = solve_gain_trims(
            _readings({"L": 74.0, "R": 76.0, "C": 75.0}), {"L": 75.0, "R": 75.0, "C": 75.0}
        )
        trims = plan.by_channel()
        assert trims["L"].trim_db == pytest.approx(1.0, abs=0.51)
        assert trims["R"].trim_db == pytest.approx(-1.0, abs=0.51)
        assert trims["C"].trim_db == pytest.approx(0.0, abs=0.51)
        assert all(abs(t.residual_db) <= 0.26 for t in plan.trims)

    def test_rounding_to_device_step(self) -> None:
        plan = solve_gain_trims(_readings({"L": 74.3}), {"L": 75.0}, limits=TrimLimits(step_db=0.5))
        assert plan.by_channel()["L"].trim_db * 2 == pytest.approx(
            round(plan.by_channel()["L"].trim_db * 2)
        )
        fine = solve_gain_trims(_readings({"L": 74.3}), {"L": 75.0}, limits=TrimLimits(step_db=0.1))
        assert fine.by_channel()["L"].trim_db == pytest.approx(0.7, abs=1e-6)

    def test_unreachable_request_is_flagged_not_silent(self) -> None:
        plan = solve_gain_trims(
            _readings({"L": 40.0, "R": 75.0}),
            {"L": 75.0, "R": 75.0},
            limits=TrimLimits(min_db=-12.0, max_db=6.0, step_db=0.5),
            center=False,
        )
        left = plan.by_channel()["L"]
        assert left.clipped and left.trim_db == pytest.approx(6.0)
        assert left.residual_db > 20.0 and "device max" in left.detail
        assert any("L" in warning for warning in plan.warnings)

    def test_groups_can_follow_a_reference_channel(self) -> None:
        """Trimming is relative: shifting the whole set keeps the acoustics and the residuals."""
        readings = _readings({"L": 74.0, "R": 74.4, "SubFront": 73.0})
        targets = {"L": 75.0, "R": 75.0, "SubFront": 75.0}
        plain = solve_gain_trims(readings, targets, limits=TrimLimits(step_db=0.1), center=False)
        assert plain.by_channel()["L"].trim_db == pytest.approx(1.0, abs=1e-6)
        shifted = solve_gain_trims(
            readings, targets, limits=TrimLimits(min_db=-6.0, max_db=1.0, step_db=0.1), center=True
        )
        assert shifted.global_offset_db < 0.0
        for channel in targets:
            delta = plain.by_channel()[channel].trim_db - shifted.by_channel()[channel].trim_db
            assert delta == pytest.approx(-shifted.global_offset_db, abs=1e-6)
            # A shared shift does not change how well each channel hits its target.
            assert shifted.by_channel()[channel].residual_db == pytest.approx(
                plain.by_channel()[channel].residual_db - shifted.global_offset_db, abs=1e-6
            )
        assert not any(t.clipped for t in shifted.trims)
        assert any("shifted" in w for w in shifted.warnings)

    def test_centring_fits_a_whole_set_into_a_limited_range(self) -> None:
        readings = _readings({"L": 65.0, "R": 65.2, "C": 64.8}, target=75.0)
        targets = {"L": 75.0, "R": 75.0, "C": 75.0}
        limits = TrimLimits(min_db=-6.0, max_db=6.0, step_db=0.1)
        assert any(
            t.clipped
            for t in solve_gain_trims(readings, targets, limits=limits, center=False).trims
        )
        centred = solve_gain_trims(readings, targets, limits=limits, center=True)
        assert not any(t.clipped for t in centred.trims)
        assert centred.global_offset_db < 0.0
        assert min(t.trim_db for t in centred.trims) >= limits.min_db - 1e-9
        assert max(t.trim_db for t in centred.trims) <= limits.max_db + 1e-9
        assert any("shifted" in w for w in centred.warnings)

    def test_targets_can_come_from_default_or_group(self) -> None:
        plan = solve_gain_trims(_readings({"L": 74.0}, target=78.0), {}, default_target_db=78.0)
        assert plan.by_channel()["L"].target_spl_db == pytest.approx(78.0)
        assert plan.by_channel()["L"].trim_db == pytest.approx(4.0, abs=0.05)
        with pytest.raises(MinirewError):
            solve_gain_trims(_readings({"L": 74.0}, target=78.0), {})

    def test_plan_reports_and_json(self) -> None:
        plan = solve_gain_trims(_readings({"L": 74.0, "R": 76.0}), {"L": 75.0, "R": 75.0})
        text = plan.summary() + "\n" + plan.table()
        assert "L" in text and "R" in text
        data = plan.to_json_dict()
        assert {t["channel"] for t in data["trims"]} == {"L", "R"}
        assert data["limits"]["step_db"] > 0

    def test_repeat_readings_are_energy_averaged_and_unreliable_ones_warn(self) -> None:
        readings = _readings({"L": 74.0}) + _readings({"L": 76.0})
        plan = solve_gain_trims(readings, {"L": 75.0}, limits=TrimLimits(step_db=0.1))
        assert plan.by_channel()["L"].measured_spl_db == pytest.approx(
            energy_mean_db([74.0, 76.0]), abs=0.01
        )
        weak = _readings({"L": 74.0})
        weak[0] = SPLReading(
            spl_db=74.0, leq_dbfs=-40.0, peak_dbfs=-36.0, channel="L", noise_floor_dbfs=-42.0
        )
        assert any("noise floor" in w for w in solve_gain_trims(weak, {"L": 75.0}).warnings)


def test_predicted_spl_round_trip() -> None:
    """A flat 1 kHz response at the rig's play level reads back as the meter would."""
    from minirew.spl import predicted_spl_from_response

    freqs = np.geomspace(20.0, 20_000.0, 512)
    mag = np.full(freqs.size, -20.0)  # flat 0 dB gain at -20 dBFS play level
    spl = predicted_spl_from_response(
        mag, freqs, band_hz=(100.0, 20_000.0), play_level_dbfs=-20.0, calibration=CAL
    )
    assert 70.0 < spl < 110.0
    assert predicted_spl_from_response(
        mag - 6.0, freqs, band_hz=(100.0, 20_000.0), play_level_dbfs=-20.0, calibration=CAL
    ) == pytest.approx(spl - 6.0, abs=0.05)
