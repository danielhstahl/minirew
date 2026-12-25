"""Tests for the sweep generator and probe signals (mini-7ys.2).

Acceptance: sweeps are correct (chirp rate, band limits, levels) and generation of a
6 s sweep takes well under a second.
"""

from __future__ import annotations

import time

import numpy as np
import pytest
from scipy.fft import rfft

from minirew.signals import (
    DEFAULT_SWEEPS,
    SweepSpec,
    clamp_to_headroom,
    describe_sweep,
    fit_level,
    level_report,
    make_burst,
    make_impulse,
    make_log_sweep,
    make_noise,
    make_sine,
    place_in_channels,
    sweep_length_samples,
    sweep_start_index,
)
from minirew.util import lin_to_db, rms

SR = 48_000


def dominant_freq(x: np.ndarray, samplerate: int) -> float:
    spectrum = np.abs(rfft(np.asarray(x) * np.hanning(len(x))))
    freqs = np.arange(spectrum.size) * samplerate / (2 * (spectrum.size - 1))
    band = (freqs > 20) & (freqs < samplerate / 2 * 0.98)
    return float(freqs[band][np.argmax(spectrum[band])])


def zero_rate(x: np.ndarray, samplerate: int) -> float:
    crossings = int(np.sum(np.diff(np.signbit(x.astype(float)))))
    return crossings / (len(x) / samplerate)


class TestSweepSpec:
    def test_defaults_follow_the_workflow_of_record(self) -> None:
        sat, sub = DEFAULT_SWEEPS["satellite"], DEFAULT_SWEEPS["sub"]
        assert (sat.fstart, sat.fend) == pytest.approx((100.0, 20_000.0))
        assert (sub.fstart, sub.fend) == pytest.approx((10.0, 150.0))
        assert sat.level_dbfs == pytest.approx(-20.0)

    def test_sample_counts(self) -> None:
        spec = SweepSpec(
            fstart=20.0,
            fend=20_000.0,
            duration_s=6.0,
            leading_silence_s=0.01,
            trailing_silence_s=0.3,
        )
        assert spec.samples_at(SR) == (480, 288_000, 14_400)
        assert sweep_start_index(spec, SR) == 480
        assert sweep_length_samples(spec, SR) == 480 + 288_000 + 14_400
        assert spec.total_seconds() == pytest.approx(6.31)

    def test_validation(self) -> None:
        # A downsweep is legal (REW offers one); equal or non-positive edges are not.
        assert SweepSpec(fstart=1_000.0, fend=500.0).fend == pytest.approx(500.0)
        with pytest.raises(ValueError):
            SweepSpec(fstart=1_000.0, fend=1_000.0)
        with pytest.raises(ValueError):
            SweepSpec(fstart=-20.0)
        with pytest.raises(ValueError):
            SweepSpec(duration_s=0.0)
        with pytest.raises(ValueError):
            SweepSpec(level_dbfs=3.0)
        with pytest.raises(ValueError):
            SweepSpec(oversample=0)

    def test_with_level_and_lowered_are_copies(self) -> None:
        spec = SweepSpec()
        assert spec.with_level(-14.0).level_dbfs == pytest.approx(-14.0)
        assert spec.lowered(6.0).level_dbfs == pytest.approx(spec.level_dbfs - 6.0)
        assert spec.level_dbfs == pytest.approx(-20.0)


class TestLogSweep:
    def test_band_limits(self) -> None:
        spec = SweepSpec(fstart=100.0, fend=15_000.0, duration_s=3.0)
        sweep = make_log_sweep(spec, SR)
        lead = sweep_start_index(spec, SR)
        body = sweep[lead : lead + int(3.0 * SR)]
        assert dominant_freq(body[: len(body) // 30], SR) < 400.0
        assert dominant_freq(body[-len(body) // 30 :], SR) > 6_000.0

    def test_instantaneous_frequency_is_a_straight_line_in_log_frequency(self) -> None:
        """The definition of a logarithmic sweep: log f(t) is linear in t."""
        from scipy.signal import hilbert

        spec = SweepSpec(fstart=200.0, fend=8_000.0, duration_s=4.0, level_dbfs=-12.0)
        sweep = make_log_sweep(spec, SR)
        body = sweep[sweep_start_index(spec, SR) :][: int(4.0 * SR)]
        phase = np.unwrap(np.angle(hilbert(body)))
        freq = np.gradient(phase) * SR / (2 * np.pi)
        edge = int(0.2 * SR)  # drop the fades, where pitch is meaningless
        t = np.arange(body.size)[edge:-edge] / SR
        pitch = freq[edge:-edge]
        keep = pitch > 0
        slope, intercept = np.polyfit(t[keep], np.log2(pitch[keep]), 1)
        assert slope == pytest.approx(np.log2(spec.fend / spec.fstart) / spec.duration_s, rel=0.02)
        assert 2**intercept == pytest.approx(spec.fstart, rel=0.05)
        assert 2 ** (slope * spec.duration_s + intercept) == pytest.approx(spec.fend, rel=0.03)

    def test_level_is_the_peak_amplitude(self) -> None:
        for level in (-36.0, -20.0, -6.0):
            sweep = make_log_sweep(
                SweepSpec(fstart=50.0, fend=12_000.0, duration_s=2.0, level_dbfs=level), SR
            )
            assert float(np.max(np.abs(sweep))) == pytest.approx(10.0 ** (level / 20.0), rel=2e-3)

    def test_fade_keeps_the_sweep_inside_its_band(self) -> None:
        spec = SweepSpec(fstart=500.0, fend=4_000.0, duration_s=2.0, fade_ms=10.0)
        spectrum = np.abs(rfft(make_log_sweep(spec, SR)))
        freqs = np.arange(spectrum.size) * SR / (2 * (spectrum.size - 1))
        in_band = (freqs >= spec.fstart) & (freqs <= spec.fend)
        out_of_band = (freqs > 20) & (freqs < spec.fstart * 0.4)
        assert spectrum[out_of_band].max() < spectrum[in_band].max() * 0.02

    def test_six_second_sweep_is_fast(self) -> None:
        """The ticket's 'under a second' acceptance criterion."""
        spec = SweepSpec(fstart=20.0, fend=20_000.0, duration_s=6.0, oversample=2)
        start = time.perf_counter()
        sweep = make_log_sweep(spec, SR)
        elapsed = time.perf_counter() - start
        assert sweep.size > 6 * SR
        assert elapsed < 1.0, f"sweep generation took {elapsed:.3f} s"

    def test_oversample_only_changes_rendering_quality(self) -> None:
        base = make_log_sweep(SweepSpec(fstart=100.0, fend=8_000.0, duration_s=1.0), SR)
        over = make_log_sweep(
            SweepSpec(fstart=100.0, fend=8_000.0, duration_s=1.0, oversample=4), SR
        )
        assert base.size == over.size
        assert float(np.max(np.abs(base - over))) < 5e-3


class TestOtherSignals:
    def test_sine(self) -> None:
        x = make_sine(997.0, 0.5, SR, level_dbfs=-12.0)
        assert dominant_freq(x, SR) == pytest.approx(997.0, rel=0.01)
        assert float(np.max(np.abs(x))) == pytest.approx(10.0 ** (-12.0 / 20.0), rel=1e-3)

    def test_burst_is_short_and_at_the_right_pitch(self) -> None:
        x = make_burst(1_000.0, 3, SR)
        assert int(np.sum(np.abs(x) > 1e-9)) <= SR // 10
        assert dominant_freq(x, SR) == pytest.approx(1_000.0, rel=0.1)

    def test_impulse(self) -> None:
        x = make_impulse(1000, index=50)
        assert int(np.argmax(np.abs(x))) == 50
        assert np.count_nonzero(x) == 1

    def test_noise_is_flat_and_reproducible(self) -> None:
        a = make_noise(1.0, SR, color="white", rms_level_dbfs=-30.0, seed=7)
        b = make_noise(1.0, SR, color="white", rms_level_dbfs=-30.0, seed=7)
        c = make_noise(1.0, SR, color="white", rms_level_dbfs=-30.0, seed=8)
        assert np.array_equal(a, b) and not np.array_equal(a, c)
        assert lin_to_db(rms(a)) == pytest.approx(-30.0, abs=0.5)
        spectrum = 20 * np.log10(np.abs(rfft(a)) + 1e-12)
        freqs = np.arange(spectrum.size) * SR / (2 * (spectrum.size - 1))
        low = spectrum[(freqs > 100) & (freqs < 1_000)].mean()
        high = spectrum[(freqs > 8_000) & (freqs < 20_000)].mean()
        assert abs(low - high) < 4.0, "white noise should be flat, not pink"

    def test_pink_noise_falls_3_db_per_octave(self) -> None:
        x = make_noise(4.0, SR, color="pink", rms_level_dbfs=-25.0, seed=3)
        spectrum = 20 * np.log10(np.abs(rfft(x)) + 1e-12)
        freqs = np.arange(spectrum.size) * SR / (2 * (spectrum.size - 1))
        band = (freqs > 100) & (freqs < 16_000)
        slope = np.polyfit(np.log2(freqs[band]), spectrum[band], 1)[0]
        assert slope == pytest.approx(-3.0, abs=1.0)


class TestChannelPlacement:
    def test_output_index_is_zero_based(self) -> None:
        # Output *numbers* in a rig file are 1-based; the buffer index is 0-based.
        sweep = make_sine(1_000.0, 0.1, SR)
        out = place_in_channels(sweep, 8, 2)
        assert out.shape == (sweep.size, 8)
        assert np.all(out[:, 2] == pytest.approx(sweep))
        assert np.all(out[:, [0, 1, 3, 7]] == 0.0)

    def test_bad_channel_numbers(self) -> None:
        with pytest.raises(ValueError):
            place_in_channels(np.zeros(10), 2, -1)
        with pytest.raises(ValueError):
            place_in_channels(np.zeros(10), 2, 2)
        with pytest.raises(ValueError):
            place_in_channels(np.zeros(100), 2, 0, length=10)


class TestLevels:
    def test_level_report(self) -> None:
        x = make_sine(1_000.0, 0.5, SR, level_dbfs=-18.0)
        report = level_report(x)
        assert report.peak_dbfs == pytest.approx(-18.0, abs=0.05)
        assert report.rms_dbfs == pytest.approx(-21.0, abs=0.15)
        assert report.crest_factor_db == pytest.approx(3.0, abs=0.2)
        assert report.clipped_samples == 0

    def test_clipping_is_counted(self) -> None:
        x = np.sin(np.linspace(0, 100, 5_000))
        x[1000:1050] = 1.0
        report = level_report(x)
        assert report.clipped_samples >= 40
        assert report.headroom_db <= 0.0

    def test_clamp_to_headroom(self) -> None:
        x = np.ones(100)
        clamped = clamp_to_headroom(x * 2.0, limit_dbfs=-6.0)
        assert float(np.max(np.abs(clamped))) == pytest.approx(10.0 ** (-6.0 / 20.0), rel=1e-6)

    def test_fit_level_normalises(self) -> None:
        x = np.sin(np.linspace(0, 500, 10_000)) * 0.5
        fitted = fit_level(x, -20.0, mode="peak", safety_db=0.0)
        assert float(np.max(np.abs(fitted))) == pytest.approx(10.0 ** (-20.0 / 20.0), rel=1e-3)


def test_describe_sweep_mentions_band_level_and_rate() -> None:
    text = describe_sweep(
        SweepSpec(fstart=100.0, fend=20_000.0, duration_s=3.0, level_dbfs=-20.0), SR
    )
    normalised = text.replace(",", "").replace(" ", "")
    assert "100" in normalised and "20000" in normalised
    assert "-20" in text
