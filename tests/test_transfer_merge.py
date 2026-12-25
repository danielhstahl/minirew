"""Transfer-function, smoothing and merge tests (mini-7ys.5)."""

from __future__ import annotations

import numpy as np
import pytest

from minirew.errors import MinirewError
from minirew.merge import (
    MERGE_METHODS,
    align_for_merge,
    average_responses,
    coherence,
    magnitude_spread_db,
    merge_measurements,
    merge_report,
)
from minirew.transfer import (
    TransferFunction,
    band_edges,
    band_levels,
    group_delay_from_phase,
    ir_to_transfer,
    merge_curves,
    minimum_phase_deg,
    normalize_smoothing,
    plot_payload,
    read_response_txt,
    smooth_fractional_octave,
    wrap_phase,
)
from minirew.util import energy_mean_db


def curve(
    kind: str = "flat", n: int = 2_004, fmin: float = 20.0, fmax: float = 20_000.0
) -> TransferFunction:
    freqs = np.geomspace(fmin, fmax, n)
    if kind == "flat":
        mag = np.zeros(n)
    elif kind == "tilt":
        mag = 6.0 * np.log2(freqs / fmin) / np.log2(fmax / fmin)
    elif kind == "null":
        mag = -30.0 * np.exp(-0.5 * ((np.log(freqs / 1_000.0)) / 0.08) ** 2)
    else:  # wavy
        mag = 3.0 * np.sin(2 * np.pi * np.log10(freqs) * 3.0)
    return TransferFunction(freqs=freqs, magnitude_db=mag, phase_deg=np.zeros(n), samplerate=48_000)


def shifted_db(value: float, n: int = 512) -> TransferFunction:
    base = curve("flat", n=n)
    return TransferFunction(freqs=base.freqs, magnitude_db=np.full(n, value), samplerate=48_000)


def weighted_energy_db(values: list[float], weights: list[float]) -> float:
    arr, w = np.asarray(values), np.asarray(weights)
    return float(10.0 * np.log10(np.sum(w * 10.0 ** (arr / 10.0)) / np.sum(w)))


class TestSmoothing:
    @pytest.mark.parametrize(
        "value,expected", [("1/3", 3), ("1/12", 12), (6, 6), ("6", 6), ("none", None), (None, None)]
    )
    def test_normalize_smoothing(self, value: object, expected: int | None) -> None:
        assert normalize_smoothing(value) == expected  # type: ignore[arg-type]

    def test_normalise_rejects_nonsense(self) -> None:
        with pytest.raises((ValueError, MinirewError)):
            normalize_smoothing("banana")

    def test_smoothing_is_energy_preserving_and_smoother(self) -> None:
        tf = curve("wavy")
        smooth = smooth_fractional_octave(tf.freqs, tf.magnitude_db, 3)
        assert smooth.size == tf.magnitude_db.size
        assert np.std(smooth) < np.std(tf.magnitude_db)
        assert (
            np.allclose(energy_mean_db(smooth), energy_mean_db(tf.magnitude_db), rtol=1e-9)
            or abs(energy_mean_db(smooth) - energy_mean_db(tf.magnitude_db)) < 0.2
        )

    @pytest.mark.parametrize("fraction", [3, 6, 12, 24])
    def test_octave_band_widths(self, fraction: int) -> None:
        centres = np.geomspace(20.0, 20_000.0, 400)
        low, high = band_edges(centres, fraction)
        assert np.all(np.log2(high / low) == pytest.approx(1.0 / fraction, rel=1e-9))
        assert low.size == centres.size and np.all(low < centres) and np.all(high > centres)

    @pytest.mark.parametrize("coarse,fine", [(3, 6), (6, 12), (12, 24)])
    def test_finer_smoothing_keeps_more_ripple(self, coarse: int, fine: int) -> None:
        """1/24 is a *narrower* band than 1/3, so it removes less of the wiggle."""
        tf = curve("wavy")
        assert np.std(tf.smoothed(fine).magnitude_db) > np.std(tf.smoothed(coarse).magnitude_db)
        assert np.std(tf.smoothed(coarse).magnitude_db) < np.std(tf.magnitude_db)

    def test_sharp_null_is_filled_in_by_coarse_smoothing(self) -> None:
        tf = curve("null")
        assert tf.smoothed(24).magnitude_db.min() < tf.smoothed(3).magnitude_db.min() < -5.0

    def test_smoothing_at_the_ends_does_not_explode(self) -> None:
        tf = curve("tilt")
        smoothed = tf.smoothed(3)
        assert np.all(np.isfinite(smoothed.magnitude_db))
        assert smoothed.magnitude_db[0] == pytest.approx(tf.magnitude_db[0], abs=1.5)
        assert smoothed.magnitude_db[-1] == pytest.approx(tf.magnitude_db[-1], abs=1.5)

    def test_smoothing_is_a_no_op_for_none(self) -> None:
        tf = curve("wavy")
        assert np.allclose(tf.smoothed(None).magnitude_db, tf.magnitude_db)


class TestTransferFunction:
    def test_ir_to_transfer_grid_and_shape(self) -> None:
        h = np.zeros(4_800)
        h[10] = 1.0
        tf = ir_to_transfer(h, 48_000)
        assert len(tf) == 4_800
        assert tf.freqs[0] > 0.0 and tf.freqs[-1] == pytest.approx(24_000.0)
        assert np.all(np.diff(tf.freqs) > 0)
        assert np.allclose(tf.magnitude_db, 0.0, atol=1e-9)
        assert tf.group_delay_ms is not None and np.all(np.isfinite(tf.group_delay_ms))

    def test_band_levels_report_spl_regions(self) -> None:
        tf = curve("tilt")
        bands = [("bass", 20.0, 250.0), ("mid", 250.0, 4_000.0), ("treble", 4_000.0, 20_000.0)]
        levels = band_levels(tf, bands, smoothing="1/3")
        assert [row["band"] for row in levels] == ["bass", "mid", "treble"]
        assert levels[0]["mean_db"] < levels[2]["mean_db"]
        assert tf.in_band_mean_db(20.0, 250.0) == pytest.approx(levels[0]["mean_db"], abs=0.01)

    def test_crop_and_resample(self) -> None:
        tf = curve("flat")
        cut = tf.cropped(100.0, 8_000.0)
        assert cut.freqs[0] >= 100.0 and cut.freqs[-1] <= 8_000.0
        grid = np.geomspace(25.0, 16_000.0, 512)
        assert tf.magnitude_at(grid).shape == grid.shape
        assert tf.resampled(points_per_octave=12).freqs.size < len(tf)

    def test_group_delay_from_a_linear_phase_is_constant(self) -> None:
        freqs = np.linspace(10.0, 20_000.0, 2_000)
        delay_ms = 4.0
        phase = -360.0 * freqs * (delay_ms / 1000.0)
        gd = group_delay_from_phase(freqs, wrap_phase(phase))
        assert float(np.nanmedian(gd)) == pytest.approx(delay_ms, abs=0.05)

    def test_minimum_phase_matches_a_minimum_phase_ir(self) -> None:
        h = np.zeros(2_048)
        h[0], h[1], h[2] = 1.0, 0.5, 0.25  # minimum phase by construction
        tf = ir_to_transfer(h, 48_000, group_delay=False)
        predicted = minimum_phase_deg(tf.freqs, tf.magnitude_db)
        actual = tf.phase_deg
        assert actual is not None
        band = (tf.freqs > 50.0) & (tf.freqs < 18_000.0)
        assert float(np.mean(np.abs(wrap_phase(actual[band] - predicted[band])))) < 5.0
        assert np.mean(np.abs(wrap_phase(tf.with_minimum_phase().phase_deg - predicted))) < 5.0

    def test_plot_payload_is_json_friendly(self) -> None:
        payload = plot_payload(curve("wavy").smoothed(3), target=curve("flat"), smoothing="1/3")
        assert set(payload) >= {"freqs", "magnitude_db", "smoothing"}
        assert len(payload["freqs"]) == len(payload["magnitude_db"])

    def test_rew_txt_round_trip(self, tmp_path) -> None:
        tf = curve("tilt")
        path = tf.write_rew_txt(tmp_path / "response.txt")
        loaded = read_response_txt(path)
        assert loaded.freqs.size == tf.freqs.size
        assert np.allclose(loaded.magnitude_db, tf.magnitude_db, atol=1e-3)

    def test_transfer_validation(self) -> None:
        with pytest.raises(MinirewError):
            TransferFunction(freqs=np.array([2.0, 1.0]), magnitude_db=np.zeros(2))
        with pytest.raises(MinirewError):
            TransferFunction(freqs=np.array([1.0, 2.0]), magnitude_db=np.zeros(3))

    def test_merge_curves_splices_two_bands(self) -> None:
        """A near-field sub curve and a main-speaker curve, stitched by frequency."""
        low = TransferFunction(
            freqs=np.geomspace(20.0, 300.0, 200), magnitude_db=np.zeros(200), samplerate=48_000
        )
        high = TransferFunction(
            freqs=np.geomspace(250.0, 20_000.0, 400),
            magnitude_db=np.full(400, 12.0),
            samplerate=48_000,
        )
        spliced = merge_curves([(low, 0.0), (high, 0.0)])
        assert spliced.magnitude_at(np.array([30.0]))[0] == pytest.approx(0.0, abs=0.2)
        assert spliced.magnitude_at(np.array([15_000.0]))[0] == pytest.approx(12.0, abs=0.2)
        # In the crossover it is somewhere in between, and the curve is continuous.
        assert 1.0 < spliced.magnitude_at(np.array([270.0]))[0] < 11.0
        assert np.all(np.diff(spliced.freqs) > 0)

    def test_merge_curves_offsets_are_db_levels(self) -> None:
        flat = curve("flat")
        assert merge_curves([(flat, 6.0)]).magnitude_db.mean() == pytest.approx(6.0, abs=1e-9)
        with pytest.raises(MinirewError):
            merge_curves([])


class TestMerge:
    def test_alignment_shifts_phase_by_the_delay(self) -> None:
        tf = curve("flat", n=512)
        aligned = align_for_merge([tf], mode="arrival", delays_s=[0.001])
        expected = -360.0 * tf.freqs * 0.001
        assert np.allclose(wrap_phase(aligned[0].phase_deg - expected), 0.0, atol=2.0)
        # "none" leaves the phase alone - that is the point of it.
        assert np.allclose(align_for_merge([tf], mode="none")[0].phase_deg, tf.phase_deg)
        with pytest.raises(MinirewError):
            align_for_merge([tf], mode="arrival")

    def test_complex_average_of_identical_responses_is_the_same(self) -> None:
        tf = curve("wavy")
        merged = average_responses([tf, tf, tf], method="complex", freqs=tf.freqs)
        assert np.allclose(merged.magnitude_db, tf.magnitude_db, atol=1e-6)

    def test_complex_average_shows_cancellation(self) -> None:
        tf = curve("flat")
        opposite = TransferFunction(
            freqs=tf.freqs, magnitude_db=tf.magnitude_db.copy(), phase_deg=np.full(len(tf), 180.0)
        )
        merged = average_responses([tf, opposite], method="complex", freqs=tf.freqs)
        assert float(np.nanmax(merged.magnitude_db)) < -20.0
        # An energy average of the same pair cannot see the cancellation at all.
        energy = average_responses([tf, opposite], method="energy", freqs=tf.freqs)
        assert np.allclose(energy.magnitude_db, 0.0, atol=1e-6)

    def test_energy_average_of_plus_minus_3db(self) -> None:
        merged = average_responses([shifted_db(3.0), shifted_db(-3.0)], method="energy")
        assert merged.magnitude_db.mean() == pytest.approx(energy_mean_db([3.0, -3.0]), abs=1e-6)

    def test_weighted_average(self) -> None:
        merged = average_responses(
            [shifted_db(0.0), shifted_db(10.0)], method="energy", weights=[9.0, 1.0]
        )
        assert merged.magnitude_db.mean() == pytest.approx(
            weighted_energy_db([0.0, 10.0], [9.0, 1.0]), abs=0.01
        )

    def test_median_is_robust_to_one_bad_position(self) -> None:
        assert "median" in MERGE_METHODS
        merged = average_responses(
            [shifted_db(0.0), shifted_db(0.0), shifted_db(0.0), shifted_db(30.0)], method="median"
        )
        assert merged.magnitude_db.mean() == pytest.approx(0.0, abs=0.5)

    def test_coherence_and_spread_flag_a_maverick_position(self) -> None:
        same = [curve("flat", n=512) for _ in range(3)]
        assert np.all(coherence(same) > 0.99)
        assert np.all(magnitude_spread_db(same) < 0.1)
        odd = TransferFunction(
            freqs=same[0].freqs,
            magnitude_db=np.full(len(same[0]), 12.0),
            phase_deg=np.zeros(len(same[0])),
        )
        assert float(np.mean(coherence([*same, odd]))) < 0.8
        assert float(np.mean(magnitude_spread_db([*same, odd]))) > 1.0

    def test_unknown_method_and_empty_input(self) -> None:
        with pytest.raises((ValueError, MinirewError)):
            average_responses([curve("flat")], method="voodoo")
        with pytest.raises(MinirewError):
            average_responses([])

    def test_merge_measurements_end_to_end(self, small_rig, sim_backend) -> None:
        from minirew.session import MeasurementSession

        session = MeasurementSession(
            small_rig, sim_backend, root="/tmp/minirew-merge-test", run_id="merge"
        )
        channel, position = small_rig.channel("L"), small_rig.position("mlp")
        first = session.measure_channel(channel, position)
        second = session.measure_channel(channel, position)
        merged = merge_measurements(
            [first, second], method="complex", align="arrival", smoothing="1/6"
        )
        assert merged.channel == "L"
        assert len(merged.positions) == 2
        assert merged.transfer is not None and len(merged.transfer) > 100
        assert merged.summary().startswith("L:")
        assert "complex/arrival" in merged.summary()
        assert merged.mean_coherence is None or float(merged.mean_coherence) > 0.9
        assert merged.transfer.smoothed(6) is not None
        assert "L" in merge_report([merged])
        assert merged.to_json_dict()["positions"] == merged.positions

    def test_merge_of_a_single_position_is_that_position(self, small_rig, sim_backend) -> None:
        from minirew.session import MeasurementSession

        session = MeasurementSession(
            small_rig, sim_backend, root="/tmp/minirew-merge-test2", run_id="merge"
        )
        measurement = session.measure_channel(small_rig.channel("L"), small_rig.position("mlp"))
        merged = merge_measurements([measurement])
        assert merged.spl is not None
        # The merge works on its own frequency grid; interpolated back onto the
        # measurement's grid it must be the same curve, not an average with anything.
        grid = merged.transfer.freqs
        assert np.allclose(
            merged.transfer.magnitude_db, measurement.transfer.magnitude_at(grid), atol=1e-6
        )
