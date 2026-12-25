"""Impulse-response tests: clipping, alignment, arrival times and quality gates (mini-7ys.3)."""

from __future__ import annotations

import numpy as np
import pytest
from scipy.signal import correlate

from minirew.errors import CaptureError, ClippedCaptureError
from minirew.impulse import (
    ImpulseOptions,
    arrival_uncertainty_ms,
    check_clipping,
    cut_window,
    deconvolve,
    deconvolve_full,
    envelope,
    estimate_delay,
    find_arrival,
    fractional_shift,
    impulse_quality_warnings,
    measure_impulse_response,
    quietest_floor_dbfs,
    unwrap_peak,
    window_ir,
)
from minirew.signals import SweepSpec, make_log_sweep, sweep_start_index
from minirew.util import db_to_lin

SR = 48_000
SPEC = SweepSpec(
    fstart=100.0, fend=15_000.0, duration_s=2.0, level_dbfs=-18.0, trailing_silence_s=0.3
)


def shifted_capture(
    delay_samples: float, *, level_dbfs: float = -18.0, noise_dbfs: float = -95.0, seed: int = 1
) -> tuple[np.ndarray, np.ndarray, int]:
    sweep = make_log_sweep(SPEC, SR)
    lead = sweep_start_index(SPEC, SR)
    db_to_lin(level_dbfs) / max(float(np.max(np.abs(sweep))), 1e-12) * float(np.max(np.abs(sweep)))
    start = int(round(lead + delay_samples))
    capture = np.zeros(start + sweep.size - lead + SR // 5)
    capture[start : start + (sweep.size - lead)] = (
        sweep[lead:] * db_to_lin(level_dbfs) / max(float(np.max(np.abs(sweep[lead:]))), 1e-12)
    )
    capture += np.random.default_rng(seed).standard_normal(capture.size) * db_to_lin(noise_dbfs)
    return capture, sweep, lead


class TestClipping:
    def test_full_scale_run_is_clipping(self) -> None:
        x = np.sin(np.linspace(0, 200, 10_000)) * 0.9
        x[3_000:3_020] = 1.0
        report = check_clipping(x, threshold=0.999, min_run=3)
        assert report.clipped and report.longest_run >= 20
        assert report.first_index == 3_000
        assert report.peak == pytest.approx(1.0)

    def test_short_spike_is_not_clipping(self) -> None:
        x = np.zeros(1_000)
        x[500] = 1.0
        assert not check_clipping(x, threshold=0.999, min_run=3).clipped

    def test_near_full_scale_sine_is_not_clipping(self) -> None:
        x = 0.98 * np.sin(np.linspace(0, 400, 20_000))
        assert not check_clipping(x).clipped

    def test_raise_if_clipped(self) -> None:
        x = np.ones(100)
        with pytest.raises(ClippedCaptureError):
            check_clipping(x).raise_if_clipped()
        assert check_clipping(x * 0.5).raise_if_clipped() is None


class TestDelayEstimation:
    def test_matched_filter_finds_a_known_delay(self) -> None:
        delay = 5_000
        capture, sweep, lead = shifted_capture(delay)
        estimate = estimate_delay(capture, sweep[lead:])
        assert estimate.lag_samples == pytest.approx(lead + delay, abs=3)
        assert estimate.peak_correlation > 0
        assert estimate.integer_lag == pytest.approx(lead + delay, abs=1)
        assert 0.0 <= estimate.fractional_lag < 1.0
        assert estimate.correlation_snr_db > 30.0

    def test_plain_correlate_finds_the_same_lag(self) -> None:
        """The matched filter must not disagree with a straight correlation of the sweep."""
        delay = 12_345
        capture, sweep, lead = shifted_capture(delay)
        body = sweep[lead:]
        naive = int(np.argmax(np.abs(correlate(capture, body, mode="full")))) - (body.size - 1)
        estimate = estimate_delay(capture, body)
        assert naive == pytest.approx(lead + delay, abs=3)
        assert estimate.lag_samples == pytest.approx(naive, abs=1.0)

    def test_loopback_mode_is_exact_to_the_sub_sample(self) -> None:
        from minirew.signals import make_burst

        click = make_burst(2_000.0, 2, SR, level_dbfs=-12.0)
        capture = np.zeros(SR)
        capture[700 : 700 + click.size] = click
        estimate = estimate_delay(capture, click, mode="loopback")
        assert estimate.lag_samples == pytest.approx(700.0, abs=0.1)

    def test_noise_only_capture_reports_low_confidence(self) -> None:
        rng = np.random.default_rng(5)
        noise = rng.standard_normal(4 * SR) * 1e-5
        _, sweep, lead = shifted_capture(1_000)
        body = sweep[lead:]
        with_sweep = noise.copy()
        with_sweep[lead : lead + body.size] += body
        empty = estimate_delay(noise, body).correlation_snr_db
        full = estimate_delay(with_sweep, body).correlation_snr_db
        assert empty < full - 20.0, "a capture with no sweep must look far less certain"


class TestDeconvolution:
    def test_peak_lands_at_the_true_delay(self) -> None:
        delay = 8_000
        capture, sweep, lead = shifted_capture(delay)
        full = deconvolve_full(capture, sweep[lead:], SR, start=lead)
        assert unwrap_peak(full) == pytest.approx(delay, abs=2)

    def test_negative_delay_unwraps(self) -> None:
        capture, sweep, lead = shifted_capture(0.0)
        full = deconvolve_full(capture, sweep[lead:], SR, start=lead + 5_000)
        assert unwrap_peak(full) == pytest.approx(-5_000, abs=3)

    def test_band_limiting_suppresses_out_of_band_noise(self) -> None:
        capture, sweep, lead = shifted_capture(4_000, noise_dbfs=-70.0)
        plain = deconvolve(capture, sweep[lead:], SR, start=lead, ir_length_s=0.2)
        limited = deconvolve(
            capture, sweep[lead:], SR, start=lead, ir_length_s=0.2, band_hz=(SPEC.fstart, SPEC.fend)
        )
        tail = slice(len(limited) // 2, None)
        assert float(np.std(limited[tail])) < float(np.std(plain[tail]))

    def test_window_cut(self) -> None:
        h = np.zeros(1000)
        h[400] = 1.0
        cut = cut_window(h, 400, pre_roll_samples=100, ir_length_s=1.0, samplerate=SR)
        assert int(np.argmax(np.abs(cut))) == 100


class TestArrival:
    def test_first_arrival_above_threshold(self) -> None:
        h = np.zeros(2_000)
        h[500:] = 1e-6
        ramp = np.linspace(0.0, 1.0, 400)
        h[500:900] = ramp * ramp
        h[900] = 1.0
        h[901:] = 0.02
        found = find_arrival(h, threshold_db=20.0)
        assert found.peak_sample == 900
        # The arrival is the first crossing of (peak - 20 dB): inside the rise, not
        # at the front of the sweep and not at the peak itself.
        assert 500.0 < found.onset_sample < 900.0
        assert found.arrival_sample == pytest.approx(found.onset_sample)
        assert found.snr_db > 10.0
        # A tighter threshold can only push the arrival later, never earlier.
        assert find_arrival(h, threshold_db=0.0).onset_sample >= found.onset_sample
        assert found.peak_envelope >= 0 and np.isfinite(found.noise_envelope)

    def test_deconvolved_ir_arrival_matches_the_geometry(self) -> None:
        for extra_ms in (0.0, 5.0, 20.0, 63.5):
            delay = extra_ms * SR / 1000.0
            capture, sweep, lead = shifted_capture(delay)
            ir = measure_impulse_response(
                capture,
                sweep,
                SR,
                options=ImpulseOptions(ir_length_s=0.2),
                sweep_start=lead,
                noise_floor_samples=lead,
            )
            assert ir.arrival_ms == pytest.approx(extra_ms, abs=0.15), f"extra {extra_ms} ms"

    def test_uncertainty_is_reported_and_shrinks_with_snr(self) -> None:
        wide = arrival_uncertainty_ms(19_900.0, snr_linear=1e4)
        narrow = arrival_uncertainty_ms(140.0, snr_linear=1e4)
        assert wide is not None and narrow is not None
        assert wide < narrow
        assert arrival_uncertainty_ms(None) is None

    def test_narrow_band_sweep_falls_back_to_the_peak(self) -> None:
        spec = SweepSpec(
            fstart=10.0, fend=150.0, duration_s=4.0, level_dbfs=-15.0, trailing_silence_s=0.5
        )
        sweep = make_log_sweep(spec, SR)
        lead = sweep_start_index(spec, SR)
        capture = np.zeros(lead + sweep.size - lead + SR // 2)
        capture[lead + 3_000 : lead + 3_000 + (sweep.size - lead)] = sweep[lead:]
        ir = measure_impulse_response(
            capture,
            sweep,
            SR,
            options=ImpulseOptions(ir_length_s=0.5, band_hz=(10.0, 150.0)),
            sweep_start=lead,
            noise_floor_samples=lead,
        )
        assert ir.arrival_ms == pytest.approx(3_000 / SR * 1000.0, abs=0.6)
        assert ir.meta["arrival_ref"] == "peak"
        assert ir.arrival_uncertainty_ms > 1.0


class TestMeasureImpulseResponse:
    def test_end_to_end_numbers(self) -> None:
        capture, sweep, lead = shifted_capture(6_000, level_dbfs=-18.0, noise_dbfs=-95.0)
        ir = measure_impulse_response(
            capture,
            sweep,
            SR,
            options=ImpulseOptions(ir_length_s=0.3, band_hz=(SPEC.fstart, SPEC.fend)),
            sweep_start=lead,
            noise_floor_samples=lead,
        )
        assert ir.alignment == "self"
        assert ir.snr_db is not None and ir.snr_db > 40.0
        assert ir.noise_floor_dbfs == pytest.approx(-95.0, abs=2.0)
        assert ir.length_s == pytest.approx(0.3, abs=0.01)
        assert ir.clip is not None and not ir.clip.clipped
        assert ir.summary().startswith("IR ")

    def test_clipped_capture_raises_by_default(self) -> None:
        capture, sweep, lead = shifted_capture(5_000)
        capture[10_000:10_040] = 1.0
        with pytest.raises(ClippedCaptureError):
            measure_impulse_response(capture, sweep, SR, sweep_start=lead)
        # With the check off the caller decides what to do with it.
        options = ImpulseOptions(check_clip=False, ir_length_s=0.2)
        ir = measure_impulse_response(capture, sweep, SR, options=options, sweep_start=lead)
        assert ir.clip is not None and ir.clip.clipped

    def test_empty_capture_is_an_error(self) -> None:
        with pytest.raises(CaptureError):
            measure_impulse_response(np.zeros(0), np.zeros(10), SR)

    def test_reference_alignment_removes_the_sound_card_latency(self) -> None:
        """With an electrical loopback, the arrival is the flight time alone."""
        capture, sweep, lead = shifted_capture(9_000)
        # The reference is the same sweep, played at the same moment into a second
        # capture channel: same lead-in, plus the sound card's own latency.
        card_latency = 512
        loopback = np.zeros_like(capture)
        loopback[lead + card_latency : lead + card_latency + (sweep.size - lead)] = sweep[lead:]
        ir = measure_impulse_response(
            capture,
            sweep,
            SR,
            reference=loopback,
            options=ImpulseOptions(
                alignment="reference", ir_length_s=0.3, band_hz=(SPEC.fstart, SPEC.fend)
            ),
            sweep_start=lead,
            noise_floor_samples=lead,
        )
        assert ir.alignment == "reference"
        assert ir.arrival_ms == pytest.approx((9_000 - card_latency) / SR * 1000.0, abs=0.3)

    def test_missing_reference_raises(self) -> None:
        capture, sweep, lead = shifted_capture(100)
        with pytest.raises(CaptureError):
            measure_impulse_response(
                capture, sweep, SR, options=ImpulseOptions(alignment="reference")
            )

    def test_latency_correction_shifts_the_arrival(self) -> None:
        capture, sweep, lead = shifted_capture(9_000)
        options = ImpulseOptions(ir_length_s=0.3, band_hz=(SPEC.fstart, SPEC.fend))
        ir = measure_impulse_response(
            capture, sweep, SR, options=options, sweep_start=lead, noise_floor_samples=lead
        )
        corrected = ir.delayed(-512)
        assert corrected.arrival_ms == pytest.approx(ir.arrival_ms - 1000.0 * 512 / SR, abs=1e-6)


class TestQualityAndWindows:
    def test_snr_gate_warns_on_a_noisy_measurement(self) -> None:
        capture, sweep, lead = shifted_capture(3_000, level_dbfs=-40.0, noise_dbfs=-60.0)
        ir = measure_impulse_response(
            capture,
            sweep,
            SR,
            options=ImpulseOptions(ir_length_s=0.2, band_hz=(SPEC.fstart, SPEC.fend)),
            sweep_start=lead,
            noise_floor_samples=lead,
        )
        warnings = impulse_quality_warnings(ir, min_snr_db=40.0)
        assert any("SNR" in text or "snr" in text for text in warnings)
        assert impulse_quality_warnings(ir, min_snr_db=0.0) == []

    def test_windowing_keeps_the_arrival_and_tapers_the_tail(self) -> None:
        capture, sweep, lead = shifted_capture(4_000)
        options = ImpulseOptions(
            ir_length_s=0.4,
            band_hz=(SPEC.fstart, SPEC.fend),
            window_flat_s=0.1,
            window_taper_s=0.05,
        )
        ir = measure_impulse_response(
            capture, sweep, SR, options=options, sweep_start=lead, noise_floor_samples=lead
        )
        assert ir.window
        assert float(np.max(np.abs(ir.h[-200:]))) < 0.05 * float(np.max(np.abs(ir.h)))

    def test_window_ir_shape(self) -> None:
        h = np.ones(48_000)
        windowed = window_ir(h, SR, flat_s=0.1, taper_s=0.05, start_index=1_000)
        assert windowed.size == h.size
        assert windowed[1_000] == pytest.approx(1.0)
        assert windowed[-1] == pytest.approx(0.0, abs=1e-6)

    def test_envelope_and_fractional_shift(self) -> None:
        x = np.zeros(4_000)
        x[1_000:2_000] = np.sin(np.linspace(0, 400, 1_000))
        env = envelope(x)
        assert env.shape == x.shape and np.all(env >= 0) and not np.iscomplexobj(env)
        shifted = fractional_shift(x, 2.5)
        assert int(np.argmax(envelope(shifted))) == int(np.argmax(envelope(x))) + 2
        assert np.allclose(fractional_shift(x, 0.0), x)

    def test_quietest_floor_ignores_a_loud_tail(self) -> None:
        quiet = np.random.default_rng(2).standard_normal(48_000) * db_to_lin(-90.0)
        loud = np.concatenate([quiet, np.ones(48_000) * 0.5])
        assert quietest_floor_dbfs(loud, samplerate=SR) == pytest.approx(-90.0, abs=1.5)
