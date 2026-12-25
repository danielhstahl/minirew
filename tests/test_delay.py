"""Delay/level extraction from impulse responses (``mini-lu3.2``, REW time-alignment parity).

Two kinds of assertion live here.

* Numerical ones on synthetic impulse responses whose direct arrival is known to the
  sample: each picker's bias must be small and - the property that actually matters for a
  time alignment - *the same for every channel measured over the same band*, so relative
  delays come out right even where the absolute arrival is only approximate.
* The fixture regression (``TestRecordedTimeAlignment``): synthesise the rig of
  ``tests/fixtures/expected.json`` from its recorded ``measured_offset_ms`` / SPL numbers
  and reproduce the recorded device delays (L 12.0 / R 12.3 / C 11.3525 / SL 9.6032 /
  SR 10.0665 / SubFront 1.3387 / SubBack 13.1187 ms) to 0.1 ms, including the 12 ms
  headroom choice and the merged-sub rule that puts the rear sub 11.78 ms behind the front.

The synthetic IRs are deliberately not a delta: a min-phase band-limited wavelet (what a
deconvolved log sweep leaves behind) for the satellites, a linear-phase one for the
narrow-band subs, plus reflections and a noise floor.
"""

from __future__ import annotations

import functools
import json
import re
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from scipy.signal import hilbert

from minirew.delay import (
    ARRIVAL_MODES,
    DEFAULT_DELAY_RANGE_MS,
    DEFAULT_HEADROOM_MS,
    IR_START_MODES,
    ArrivalPoint,
    ChannelLevels,
    DelayPlan,
    MeasuredIR,
    SubMerge,
    align_delays,
    arrival_ms_for_distance,
    distance_from_positions,
    distance_m,
    extract_delays,
    ir_start,
    level_trim_hints,
    measure_levels,
    relative_delays,
    resolve_sub_delays,
    speed_of_sound_m_s,
)
from minirew.errors import DelayExtractionError, PlanningError
from minirew.impulse import ImpulseOptions, ImpulseResponse, measure_impulse_response
from minirew.minidsp.config_write import DEFAULT_MAX_DELAY_MS
from minirew.rig import reference_positions, reference_rig
from minirew.signals import SweepSpec, make_log_sweep, sweep_start_index
from minirew.util import db_to_lin

SR = 48_000
REPO = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures"

#: The satellite measurement band and the subwoofer band of the reference rig.
SATELLITE_BAND = (100.0, 20_000.0)
SUB_BAND = (10.0, 150.0)


# =================================================================================
# synthetic impulse responses
# =================================================================================


def _band_kernel(
    band_hz: tuple[float, float], n: int = 48_000, *, min_phase: bool = True
) -> np.ndarray:
    """Band-limited impulse with its main feature at sample 0, peak-normalised."""
    freqs = np.arange(n // 2 + 1) * SR / n
    spec = np.zeros(freqs.size, dtype=complex)
    spec[(freqs >= band_hz[0]) & (freqs <= band_hz[1])] = 1.0
    kernel = np.fft.irfft(spec, n)
    if min_phase:
        # A swept-sine deconvolution is minimum phase: same magnitude, energy at the front.
        magnitude = np.abs(np.fft.rfft(kernel))
        magnitude = np.maximum(magnitude, magnitude.max() * 1e-7)
        phase = -np.imag(hilbert(np.log(magnitude)))
        kernel = np.fft.irfft(magnitude * np.exp(1j * phase), n)
    return kernel / float(np.max(np.abs(kernel)))


def _fractional_shift(x: np.ndarray, delay: float) -> np.ndarray:
    n = 1 << int(np.ceil(np.log2(max(x.size, 2))))
    spec = np.fft.rfft(x, n)
    freqs = np.arange(spec.size) / n
    return np.fft.irfft(spec * np.exp(-2j * np.pi * freqs * delay), n)[: x.size]


@functools.lru_cache(maxsize=256)
def synthetic_ir(
    arrival_ms: float,
    band_hz: tuple[float, float],
    *,
    peak_dbfs: float = -20.0,
    min_phase: bool = True,
    reflections: tuple[tuple[float, float], ...] = ((11.0, -9.0), (23.0, -14.0), (41.0, -19.0)),
    noise_dbfs: float = -95.0,
    seed: int = 7,
    length_s: float = 0.5,
) -> np.ndarray:
    """An IR whose direct path arrives at ``arrival_ms`` (fractional samples allowed).

    Cached, because a dozen of these per test run is a lot of FFTs for a fixed shape.
    """
    samples = int(length_s * SR)
    kernel = _band_kernel(band_hz, min_phase=min_phase)
    delay = arrival_ms * SR / 1000.0
    whole = int(np.floor(delay))
    fractional = delay - whole
    body = _fractional_shift(kernel, fractional)
    out = np.zeros(whole + body.size + SR)
    out[whole : whole + body.size] = body
    for offset_ms, level_db in reflections:
        extra = body * db_to_lin(level_db)
        start = whole + int(round(offset_ms * SR / 1000.0))
        out[start : start + extra.size] += extra
    rng = np.random.default_rng(seed)
    out += rng.standard_normal(out.size) * db_to_lin(noise_dbfs)
    out *= 1.0 / max(float(np.max(np.abs(out))), 1e-12)  # exactly 0 dBFS before scaling
    out *= db_to_lin(peak_dbfs)
    return out[:samples]


def satellite_ir(arrival_ms: float, **kw: Any) -> np.ndarray:
    return synthetic_ir(arrival_ms, SATELLITE_BAND, min_phase=True, **kw)


def sub_ir(arrival_ms: float, **kw: Any) -> np.ndarray:
    """Sub IR: 10-150 Hz and linear phase (a narrow-band sweep has no resolve-able front)."""
    return synthetic_ir(arrival_ms, SUB_BAND, min_phase=False, **kw)


def sweep_capture(
    delay_samples: float, band: tuple[float, float]
) -> tuple[np.ndarray, np.ndarray, int]:
    """A capture of a log sweep delayed by ``delay_samples`` (for the acquisition handoff test)."""
    spec = SweepSpec(
        fstart=band[0], fend=band[1], duration_s=2.0, level_dbfs=-18.0, trailing_silence_s=0.3
    )
    sweep = make_log_sweep(spec, SR)
    lead = sweep_start_index(spec, SR)
    body = sweep[lead:]
    start = int(round(lead + delay_samples))
    capture = np.zeros(start + body.size + SR // 5)
    capture[start : start + body.size] = (
        body * db_to_lin(-18.0) / max(float(np.max(np.abs(body))), 1e-12)
    )
    capture += np.random.default_rng(11).standard_normal(capture.size) * db_to_lin(-95.0)
    return capture, sweep, lead


# =================================================================================
# speed of sound and distance
# =================================================================================


class TestDistance:
    def test_library_default_matches_rew(self) -> None:
        # 343 m/s is what REW (and minirew.identify) assumes, so a delay difference means
        # the same number of metres in both tools.
        assert distance_m(1.0) == pytest.approx(0.343)
        assert arrival_ms_for_distance(0.343) == pytest.approx(1.0)

    def test_temperature_and_humidity(self) -> None:
        assert speed_of_sound_m_s(20.0) == pytest.approx(343.42, abs=0.1)
        assert speed_of_sound_m_s(0.0) == pytest.approx(331.3, abs=0.1)
        assert speed_of_sound_m_s(20.0, humidity=1.0) > speed_of_sound_m_s(20.0)
        assert speed_of_sound_m_s(20.0, humidity=0.5) < speed_of_sound_m_s(20.0, humidity=1.0)

    def test_round_trip(self) -> None:
        for meters in (0.5, 1.0, 3.7, 12.4):
            assert distance_m(arrival_ms_for_distance(meters)) == pytest.approx(meters)

    def test_distance_from_positions(self) -> None:
        meters, ms = distance_from_positions((3.0, 4.0, 0.0), (0.0, 0.0, 0.0))
        assert meters == pytest.approx(5.0)
        assert ms == pytest.approx(arrival_ms_for_distance(5.0))
        with pytest.raises(PlanningError, match="xyz"):
            distance_from_positions((1.0, 2.0), (0.0, 0.0, 0.0))


# =================================================================================
# arrival pickers
# =================================================================================


class TestArrivalPickers:
    def test_threshold_tracks_a_known_arrival(self) -> None:
        errors = []
        for fraction in (0.0, 0.1, 0.25, 0.5, 0.75, 0.9):
            arrival_ms = 12.0 + fraction * 1000.0 / SR
            point = ir_start(
                satellite_ir(arrival_ms), samplerate=SR, mode="threshold", band_hz=SATELLITE_BAND
            )
            assert point.mode == "threshold"
            assert point.fallback == ""
            errors.append(point.time_ms - arrival_ms)
        assert max(abs(e) for e in errors) < 0.05, f"absolute bias too big: {errors}"
        # The property that matters: the bias is the *same* for every channel measured over
        # this band, so relative delays do not inherit it.  What is left is quantisation -
        # the interpolated envelope crossing is only good to about a sample (0.02 ms).
        assert max(errors) - min(errors) < 2.0 * 1000.0 / SR, f"bias is not consistent: {errors}"

    def test_threshold_matches_the_deconvolution_stages_rule(self) -> None:
        """Same wavelet, same threshold: delay.py and impulse.py must agree exactly."""
        h = satellite_ir(9.0)
        from minirew.impulse import find_arrival

        point = ir_start(h, samplerate=SR, band_hz=SATELLITE_BAND)
        assert point.sample == pytest.approx(
            find_arrival(h, threshold_db=20.0).arrival_sample, abs=1e-9
        )

    def test_threshold_db_moves_the_start_monotonically(self) -> None:
        h = satellite_ir(10.0)
        points = [
            ir_start(h, samplerate=SR, threshold_db=db, band_hz=SATELLITE_BAND)
            for db in (6.0, 12.0, 20.0, 30.0)
        ]
        times = [p.time_ms for p in points]
        # A deeper threshold walks further back from the peak, so it can only start earlier.
        assert times == sorted(times, reverse=True), "a tighter threshold cannot start earlier"
        assert all(p.threshold_db is not None for p in points)

    def test_narrow_band_falls_back_to_the_peak_and_says_so(self) -> None:
        point = ir_start(sub_ir(8.0), samplerate=SR, mode="threshold", band_hz=SUB_BAND)
        assert point.requested_mode == "threshold"
        assert point.mode == "peak"
        assert "onset" in point.fallback
        # A 10-150 Hz wavelet is ~7 ms wide: the arrival cannot be trusted to better than
        # that, and the plan must not pretend otherwise.
        assert point.uncertainty_ms is not None and point.uncertainty_ms > 1.0

    def test_peak_mode_is_sub_sample_accurate_on_a_symmetric_wavelet(self) -> None:
        errors = []
        for fraction in (0.0, 0.25, 0.5, 0.75):
            arrival_ms = 6.0 + fraction * 1000.0 / SR
            point = ir_start(sub_ir(arrival_ms), samplerate=SR, mode="peak", band_hz=SUB_BAND)
            assert point.mode == "peak"
            errors.append(point.time_ms - arrival_ms)
        assert max(abs(e) for e in errors) < 0.02, errors

    def test_max_energy_is_consistent_between_channels(self) -> None:
        """Its own bias is a window wide; the *difference* between two channels is right."""
        a = ir_start(satellite_ir(11.0), samplerate=SR, mode="max_energy", band_hz=SATELLITE_BAND)
        b = ir_start(
            satellite_ir(11.0 + 0.7), samplerate=SR, mode="max_energy", band_hz=SATELLITE_BAND
        )
        assert a.mode == "max_energy" and b.mode == "max_energy"
        assert (b.time_ms - a.time_ms) == pytest.approx(0.7, abs=0.02)
        assert a.peak_sample is not None and a.peak_sample >= a.sample

    def test_search_start_skips_an_earlier_click(self) -> None:
        h = satellite_ir(2.0) + satellite_ir(14.0)
        naive = ir_start(h, samplerate=SR, band_hz=SATELLITE_BAND)
        skipped = ir_start(
            h, samplerate=SR, band_hz=SATELLITE_BAND, search_start=int(6.0 * SR / 1000.0)
        )
        assert naive.time_ms == pytest.approx(2.0, abs=0.1)
        assert skipped.time_ms == pytest.approx(14.0, abs=0.1)

    def test_band_from_the_measurement_is_what_triggers_the_fallback(self) -> None:
        h = sub_ir(8.0)
        wide_claim = ir_start(h, samplerate=SR, mode="threshold")
        narrow_claim = ir_start(h, samplerate=SR, mode="threshold", band_hz=SUB_BAND)
        assert wide_claim.mode == "threshold"
        assert narrow_claim.mode == "peak"

    def test_energy_window_wider_than_the_response_is_the_whole_response(self) -> None:
        point = ir_start(
            satellite_ir(1.0),
            samplerate=SR,
            mode="max_energy",
            band_hz=SATELLITE_BAND,
            energy_window_ms=60_000.0,
        )
        assert point.mode == "max_energy" and point.sample == 0.0

    def test_snr_narrows_the_reported_uncertainty(self) -> None:
        h = satellite_ir(8.0)
        loud = ir_start(h, samplerate=SR, band_hz=SATELLITE_BAND, snr_db=80.0)
        quiet = ir_start(h, samplerate=SR, band_hz=SATELLITE_BAND, snr_db=6.0)
        assert loud.uncertainty_ms < quiet.uncertainty_ms

    def test_rejections(self) -> None:
        with pytest.raises(DelayExtractionError, match="empty"):
            ir_start(np.zeros(0), samplerate=SR)
        with pytest.raises(DelayExtractionError, match="silent"):
            ir_start(np.zeros(1_000), samplerate=SR)
        with pytest.raises(PlanningError, match="mode must be one of"):
            ir_start(satellite_ir(1.0), samplerate=SR, mode="by-ear")
        with pytest.raises(PlanningError, match="reference"):
            ir_start(satellite_ir(1.0), samplerate=SR, mode="reference")
        with pytest.raises(PlanningError, match="samplerate"):
            ir_start(satellite_ir(1.0), samplerate=0)

    def test_arrival_point_json_and_str(self) -> None:
        point = ir_start(sub_ir(4.0), samplerate=SR, band_hz=SUB_BAND)
        data = point.to_json_dict()
        assert data["mode"] == "peak" and data["requested_mode"] == "threshold"
        assert data["arrival_ms"] == pytest.approx(point.time_ms, abs=1e-4)
        assert "fell back" in str(point)
        assert "fell back" not in str(ir_start(satellite_ir(4.0), samplerate=SR))
        assert point.ms == point.time_ms

    def test_the_channel_modes_cover_the_sample_pickers_and_the_anchor(self) -> None:
        h = satellite_ir(3.0)
        for mode in IR_START_MODES:
            assert ir_start(h, samplerate=SR, mode=mode).mode in {mode, "peak"}
        # The two channel-level modes are not sample pickers: ir_start refuses them and
        # MeasuredIR.arrival implements them.
        for mode in ("auto", "reference"):
            with pytest.raises(PlanningError, match="ir_start"):
                ir_start(h, samplerate=SR, mode=mode)
            assert MeasuredIR("L", h, SR, arrival_ms=3.0).arrival(mode=mode).mode == "reference"
            assert MeasuredIR("L", h, SR).arrival(mode="auto").mode == "threshold"
            with pytest.raises(DelayExtractionError, match="no arrival to reference"):
                MeasuredIR("L", h, SR).arrival(mode="reference")
        assert set(ARRIVAL_MODES) == {"auto", "reference", *IR_START_MODES}


# =================================================================================
# levels
# =================================================================================


class TestLevels:
    def test_peak_rms_and_crest(self) -> None:
        levels = measure_levels(satellite_ir(10.0, peak_dbfs=-18.0))
        assert levels.peak_dbfs == pytest.approx(-18.0, abs=0.05)
        assert levels.rms_dbfs < levels.peak_dbfs
        assert levels.crest_db == pytest.approx(levels.peak_dbfs - levels.rms_dbfs)
        assert levels.window == "full"
        assert levels.peak > 0 and levels.rms > 0

    def test_window_after_the_arrival(self) -> None:
        h = satellite_ir(10.0, peak_dbfs=-20.0)
        arrival = ir_start(h, samplerate=SR, band_hz=SATELLITE_BAND)
        short = measure_levels(h, samplerate=SR, start_sample=arrival.sample, window_ms=2.0)
        whole = measure_levels(h, samplerate=SR)
        assert short.window == "window"
        # The window holds the direct path and nothing later, so its RMS is louder.
        assert short.rms_dbfs > whole.rms_dbfs

    def test_level_rejections(self) -> None:
        with pytest.raises(DelayExtractionError, match="empty"):
            measure_levels(np.zeros(0))
        with pytest.raises(PlanningError, match="samplerate"):
            measure_levels(satellite_ir(1.0), window_ms=5.0)
        with pytest.raises(DelayExtractionError, match="outside"):
            measure_levels(satellite_ir(1.0), samplerate=SR, start_sample=1e6, window_ms=1.0)

    def test_level_window_wider_than_the_response(self) -> None:
        # A window that swallows the whole IR is not an error, it is the whole IR.
        levels = measure_levels(satellite_ir(1.0), samplerate=SR, window_ms=10_000.0)
        assert levels.window == "window" and levels.rms > 0

    def test_json_round_trip_keys(self) -> None:
        data = ChannelLevels(
            peak=1.0, peak_dbfs=0.0, rms=0.1, rms_dbfs=-20.0, crest_db=20.0
        ).to_json_dict()
        assert data["relative_peak_db"] is None and data["window"] == "full"


# =================================================================================
# relative -> absolute
# =================================================================================


class TestRelativeAndOffset:
    def test_reference_defaults_to_the_earliest_channel(self) -> None:
        name, relative = relative_delays({"L": 12.0, "C": 11.0, "SR": 13.0})
        assert name == "C"
        assert relative == pytest.approx({"L": 1.0, "C": 0.0, "SR": 2.0})

    def test_explicit_reference(self) -> None:
        name, relative = relative_delays({"L": 12.0, "C": 11.0}, reference="L")
        assert name == "L" and relative == pytest.approx({"L": 0.0, "C": -1.0})
        with pytest.raises(PlanningError, match="not in the channel set"):
            relative_delays({"L": 1.0}, reference="nope")
        with pytest.raises(PlanningError, match="at least one"):
            relative_delays({})

    def test_headroom_offset_reproduces_the_convention(self) -> None:
        relative = {"L": 0.0, "R": 0.3, "SL": -2.3968}
        offset, applied = align_delays(relative)
        assert offset == DEFAULT_HEADROOM_MS
        assert {k: v.delay_ms for k, v in applied.items()} == pytest.approx(
            {"L": 12.0, "R": 12.3, "SL": 9.6032}
        )
        assert all(v.clamped is None for v in applied.values())

    def test_tight_offset_spends_the_minimum(self) -> None:
        relative = {"L": 0.0, "R": 0.3, "SL": -2.3968}
        offset, applied = align_delays(relative, offset_mode="tight")
        assert offset == pytest.approx(2.3968)
        assert min(v.delay_ms for v in applied.values()) == pytest.approx(0.0)
        assert max(v.delay_ms for v in applied.values()) == pytest.approx(2.6968)

    def test_clamps_are_reported_not_hidden(self) -> None:
        relative = {"L": 0.0, "Early": -30.0, "Late": 900.0}
        offset, applied = align_delays(relative, headroom_ms=12.0, delay_range_ms=(0.0, 100.0))
        assert applied["Early"].clamped == "low" and applied["Early"].delay_ms == 0.0
        assert applied["Early"].requested_ms == pytest.approx(-18.0)
        assert applied["Late"].clamped == "high" and applied["Late"].delay_ms == 100.0
        assert applied["L"].clamped is None

    def test_offset_policy_rejections(self) -> None:
        with pytest.raises(PlanningError, match="offset mode"):
            align_delays({"L": 0.0}, offset_mode="vibes")
        with pytest.raises(PlanningError, match="at least one relative delay"):
            align_delays({})
        with pytest.raises(PlanningError, match="range .* is empty"):
            align_delays({"L": 0.0}, delay_range_ms=(10.0, 5.0))


class TestSubPair:
    def test_relative_delay_from_mso_is_added_to_the_front_sub(self) -> None:
        pair = resolve_sub_delays(
            SubMerge(relative_delay_ms=11.78), offset_ms=-10.6613, applied_offset_ms=12.0
        )
        assert pair.front_delay_ms == pytest.approx(1.3387)
        assert pair.rear_delay_ms == pytest.approx(13.1187)
        assert pair.relative_delay_ms == pytest.approx(11.78)
        assert pair.lifted_ms == 0.0 and not pair.clamped and pair.warnings == ()

    def test_the_pair_is_lifted_together_when_it_would_go_negative(self) -> None:
        pair = resolve_sub_delays(
            SubMerge(relative_delay_ms=3.0), offset_ms=-14.0, applied_offset_ms=12.0
        )
        assert pair.front_delay_ms == pytest.approx(0.0)
        assert pair.rear_delay_ms == pytest.approx(3.0)
        assert pair.lifted_ms == pytest.approx(2.0)
        assert pair.relative_delay_ms == pytest.approx(3.0), "MSO's delay must survive"
        assert any("lifted" in w for w in pair.warnings)

    def test_a_rear_sub_that_would_be_negative_lifts_the_pair(self) -> None:
        pair = resolve_sub_delays(
            SubMerge(relative_delay_ms=-2.0), offset_ms=1.0, applied_offset_ms=0.0
        )
        assert pair.front_delay_ms == pytest.approx(2.0)
        assert pair.rear_delay_ms == pytest.approx(0.0)

    def test_a_front_sub_past_the_ceiling_is_clamped_too(self) -> None:
        pair = resolve_sub_delays(
            SubMerge(relative_delay_ms=1.0),
            offset_ms=0.0,
            applied_offset_ms=12.0,
            delay_range_ms=(0.0, 5.0),
        )
        assert pair.front_delay_ms == pytest.approx(5.0)
        assert pair.rear_delay_ms == pytest.approx(5.0)
        assert pair.clamped and len(pair.warnings) == 2

    def test_a_pair_that_cannot_fit_is_clamped_out_loud(self) -> None:
        pair = resolve_sub_delays(
            SubMerge(relative_delay_ms=50.0),
            offset_ms=0.0,
            applied_offset_ms=0.0,
            delay_range_ms=(0.0, 10.0),
        )
        assert pair.clamped and pair.rear_delay_ms == pytest.approx(10.0)
        assert pair.relative_delay_ms == pytest.approx(10.0)
        assert any("does not fit" in w for w in pair.warnings)


# =================================================================================
# extract_delays
# =================================================================================


def small_set() -> dict[str, MeasuredIR]:
    """Three satellites and a raw sub pair, arrivals known to the sample."""
    return {
        "L": MeasuredIR("L", satellite_ir(12.0), SR, band_hz=SATELLITE_BAND, output=1),
        "R": MeasuredIR("R", satellite_ir(12.3), SR, band_hz=SATELLITE_BAND, output=2),
        "SL": MeasuredIR("SL", satellite_ir(9.6), SR, band_hz=SATELLITE_BAND, output=5),
        "SubFront": MeasuredIR(
            "SubFront", sub_ir(10.0), SR, band_hz=SUB_BAND, role="sub", output=7
        ),
        "SubBack": MeasuredIR("SubBack", sub_ir(5.3), SR, band_hz=SUB_BAND, role="sub", output=8),
    }


class TestExtractDelays:
    def test_relative_delays_come_out_of_the_responses(self) -> None:
        plan = extract_delays(small_set(), reference="L")
        assert plan.reference == "L"
        assert plan.relative_ms["R"] == pytest.approx(0.3, abs=0.05)
        assert plan.relative_ms["SL"] == pytest.approx(-2.4, abs=0.05)
        assert plan.relative_ms["SubBack"] == pytest.approx(-6.7, abs=0.05)
        assert plan.delays_ms["L"] == pytest.approx(DEFAULT_HEADROOM_MS)
        assert plan.feasible and plan.clamped == []
        assert plan.sub_merge is None

    def test_reference_defaults_to_the_earliest_arrival(self) -> None:
        plan = extract_delays(small_set())
        assert plan.reference == "SubBack"
        assert plan.relative_ms["SubBack"] == pytest.approx(0.0)
        # Nothing needs a headroom offset in that case: the plan is already positive.
        tight = extract_delays(small_set(), offset_mode="tight")
        assert min(tight.delays_ms.values()) == pytest.approx(0.0, abs=1e-9)

    def test_levels_and_distances_are_reported_per_channel(self) -> None:
        channels = small_set()
        channels["R"] = MeasuredIR("R", satellite_ir(12.3, peak_dbfs=-23.0), SR, output=2)
        plan = extract_delays(
            channels,
            reference="L",
            expected_distances_m={"L": distance_m(12.0), "R": distance_m(12.3) + 0.5},
        )
        by = plan.by_channel()
        assert by["L"].levels is not None and by["L"].levels.relative_peak_db == 0.0
        assert by["R"].levels is not None
        assert by["R"].levels.relative_peak_db == pytest.approx(-3.0, abs=0.05)
        assert by["R"].levels.relative_rms_db is not None
        # metres implied by the arrival, and the residual against the rig geometry.
        assert by["L"].distance_m == pytest.approx(distance_m(12.0), abs=0.01)
        assert by["L"].expected_distance_m == pytest.approx(distance_m(12.0), abs=1e-6)
        assert by["L"].distance_error_m == pytest.approx(0.0, abs=0.02)
        assert by["R"].distance_error_m == pytest.approx(-0.5, abs=0.02)
        assert by["SubFront"].relative_distance_m > by["SubBack"].relative_distance_m

    def test_device_range_clamps_are_visible(self) -> None:
        plan = extract_delays(small_set(), reference="R", delay_range_ms=(0.0, 5.0))
        assert plan.by_channel()["L"].clamped == "high"
        assert not plan.feasible
        assert any("above the device range" in w for w in plan.warnings)
        assert all(v <= 5.0 for v in plan.delays_ms.values())

    def test_merged_pair_uses_the_merged_measurement(self) -> None:
        merge = SubMerge(relative_delay_ms=11.78, merged_offset_ms=-10.6613)
        plan = extract_delays(small_set(), reference="L", sub_merge=merge)
        by = plan.by_channel()
        assert by["SubFront"].delay_ms == pytest.approx(1.3387)
        assert by["SubBack"].delay_ms == pytest.approx(13.1187)
        assert "merged" in by["SubBack"].note
        assert plan.sub_merge is not None
        assert plan.sub_merge["relative_delay_ms"] == pytest.approx(11.78)
        # The individually measured offsets are kept next to it for diagnostics: they
        # disagree with MSO's delay, which is exactly why the merged one wins.
        assert plan.sub_merge["measured_relative_ms"] == pytest.approx(-4.7, abs=0.1)

    def test_merged_pair_can_be_timed_from_its_own_response(self) -> None:
        merged = MeasuredIR("SubMerged", sub_ir(1.3387), SR, band_hz=SUB_BAND, role="sub")
        plan = extract_delays(
            small_set(), reference="L", sub_merge=SubMerge(relative_delay_ms=11.78, merged=merged)
        )
        assert plan.delays_ms["SubFront"] == pytest.approx(1.3387, abs=0.03)
        assert plan.delays_ms["SubBack"] == pytest.approx(13.1187, abs=0.03)

    def test_merged_pair_that_needs_lifting_keeps_its_relative_delay(self) -> None:
        merge = SubMerge(relative_delay_ms=4.0, merged_offset_ms=-20.0)
        plan = extract_delays(small_set(), reference="L", sub_merge=merge)
        by = plan.by_channel()
        assert by["SubFront"].delay_ms == pytest.approx(0.0)
        assert by["SubBack"].delay_ms == pytest.approx(4.0)
        assert plan.sub_lifted_ms == pytest.approx(8.0)
        assert not plan.feasible
        assert any("lifted" in w for w in plan.warnings)

    def test_merged_pair_must_name_channels_that_exist(self) -> None:
        with pytest.raises(PlanningError, match="not in the channel set"):
            extract_delays(small_set(), sub_merge=SubMerge(front="SubWoofer"))
        with pytest.raises(PlanningError, match="merged_offset_ms"):
            extract_delays(small_set(), sub_merge=SubMerge())

    def test_reference_mode_channels_use_the_handed_over_arrival(self) -> None:
        # Re-measured against the timing reference: numbers, no samples needed.
        channels = {
            name: MeasuredIR(name, arrival_ms=arrival_ms)
            for name, arrival_ms in (("L", 12.0), ("R", 12.3), ("SubBack", 5.3))
        }
        plan = extract_delays(channels, reference="L", mode="reference")
        assert {c.mode for c in plan.channels} == {"reference"}
        assert plan.relative_ms["SubBack"] == pytest.approx(-6.7)
        assert plan.delays_ms["SubBack"] == pytest.approx(5.3)
        # A reference-mode channel with nothing referenced is a hard error, not a guess.
        with pytest.raises(DelayExtractionError, match="no arrival to reference"):
            extract_delays(
                {"L": MeasuredIR("L", satellite_ir(1.0), SR), "X": MeasuredIR("X")},
                mode="reference",
            )

    def test_per_channel_mode_override(self) -> None:
        channels = small_set()
        channels["R"] = MeasuredIR("R", satellite_ir(12.3), SR, arrival_mode="peak")
        plan = extract_delays(channels, reference="L")
        assert plan.by_channel()["R"].mode == "peak"
        assert plan.by_channel()["L"].mode == "threshold"

    def test_max_energy_and_tight_offset_stay_consistent(self) -> None:
        plan = extract_delays(small_set(), reference="L", mode="max_energy", offset_mode="tight")
        assert all(c.mode == "max_energy" for c in plan.channels)
        assert plan.relative_ms["R"] == pytest.approx(0.3, abs=0.05)
        assert plan.applied_offset_ms > 0.0

    def test_output_units(self) -> None:
        plan = extract_delays(small_set(), reference="L")
        samples = plan.output_samples(48_000)
        assert samples["L"] == 576
        assert samples["R"] == round(plan.delays_ms["R"] * 48)
        assert plan.quantised_ms(48_000)["L"] == pytest.approx(12.0)
        assert plan.total_spread_ms >= plan.spread_ms
        with pytest.raises(PlanningError, match="samplerate"):
            plan.output_samples(0)

    def test_per_output_ms_for_a_write_plan(self) -> None:
        plan = extract_delays(small_set(), reference="L")
        per_output = plan.per_output_ms()
        assert per_output[1] == pytest.approx(plan.delays_ms["L"])
        assert per_output[8] == pytest.approx(plan.delays_ms["SubBack"])
        anonymous = extract_delays(
            {"L": satellite_ir(12.0), "R": satellite_ir(12.3)}, samplerate=SR, reference="L"
        )
        with pytest.raises(PlanningError, match="output number"):
            anonymous.per_output_ms()
        assert anonymous.per_output_ms({"L": 1, "R": 2}) == {
            1: pytest.approx(12.0),
            2: pytest.approx(12.3, abs=0.05),
        }

    def test_levels_measured_over_a_window_after_the_arrival(self) -> None:
        plan = extract_delays(small_set(), reference="L", level_window_ms=5.0)
        by = plan.by_channel()
        assert by["L"].levels is not None and by["L"].levels.window == "window"
        assert by["R"].levels is not None
        assert by["R"].levels.relative_peak_db == pytest.approx(0.0, abs=0.1)

    def test_a_reference_channel_without_samples_leaves_levels_unrelated(self) -> None:
        # The reference came over as a number, so there is nothing to compare levels to.
        plan = extract_delays(
            {"L": MeasuredIR("L", arrival_ms=12.0), "R": satellite_ir(12.3)},
            samplerate=SR,
            reference="L",
        )
        assert plan.by_channel()["L"].levels is None
        assert plan.by_channel()["R"].levels is not None
        assert plan.by_channel()["R"].levels.relative_peak_db is None
        assert plan.by_channel()["R"].needs_headroom_ms == 0.0
        assert plan.by_channel()["L"].needs_headroom_ms == 0.0
        assert DelayPlan(channels=[], reference="L", applied_offset_ms=0.0).spread_ms == 0.0

    def test_reporting_views(self) -> None:
        plan = extract_delays(small_set(), reference="L", sub_merge=SubMerge(merged_offset_ms=-1.0))
        text = plan.table()
        assert "channel" in text and "SubBack" in text and "delay/ms" in text
        assert "threshold" in text
        summary = plan.summary()
        assert "aligned to 'L'" in summary and "subs merged" in summary
        data = plan.to_json_dict()
        assert data["reference"] == "L" and data["headroom_ms"] == DEFAULT_HEADROOM_MS
        assert data["sub_merge"]["rear"] == "SubBack"
        assert {c["channel"] for c in data["channels"]} == set(small_set())
        assert json.dumps(data)  # must be serialisable for the CLI/API
        assert plan.levels and isinstance(plan.levels["L"], ChannelLevels)
        assert plan.arrivals_ms["L"] == pytest.approx(plan.by_channel()["L"].arrival_ms, abs=1e-4)
        assert isinstance(plan.arrivals["L"], ArrivalPoint)

    def test_rejections(self) -> None:
        with pytest.raises(PlanningError, match="at least one"):
            extract_delays([])
        with pytest.raises(PlanningError, match="at least one"):
            extract_delays({})
        with pytest.raises(PlanningError, match="twice"):
            extract_delays(
                [MeasuredIR("L", satellite_ir(1.0), SR), MeasuredIR("L", sub_ir(2.0), SR)]
            )
        with pytest.raises(PlanningError, match="needs a name"):
            extract_delays([MeasuredIR("", satellite_ir(1.0), SR)])

    def test_narrow_band_fallback_is_reported_as_a_warning(self) -> None:
        plan = extract_delays(small_set(), reference="L")
        assert plan.by_channel()["SubBack"].mode == "peak"
        assert any("fell back to peak" in w for w in plan.warnings)


class TestMeasuredIR:
    def test_coerce_accepts_the_obvious_shapes(self) -> None:
        assert MeasuredIR.coerce("L", satellite_ir(1.0), samplerate=SR).samplerate == SR
        assert MeasuredIR.coerce("L", 4.5).arrival_ms == pytest.approx(4.5)
        wrapped = MeasuredIR.coerce("L", MeasuredIR("L", arrival_ms=1.0), output=3)
        assert wrapped.output == 3
        ir = ImpulseResponse(h=satellite_ir(6.0), samplerate=SR, flight_samples=6.0 * SR / 1000)
        channel = MeasuredIR.coerce("L", ir, output=1)
        assert channel.arrival_ms == pytest.approx(6.0, abs=1e-9)
        with pytest.raises(PlanningError, match="samplerate"):
            MeasuredIR.coerce("L", satellite_ir(1.0))

    def test_from_impulse_carries_band_snr_and_uncertainty(self) -> None:
        ir = ImpulseResponse(
            h=sub_ir(3.0),
            samplerate=SR,
            flight_samples=3.0 * SR / 1000.0,
            snr_db=60.0,
            meta={"band_hz": list(SUB_BAND), "arrival_uncertainty_ms": 3.5},
        )
        channel = MeasuredIR.from_impulse("Sub", ir, role="sub", output=7)
        assert channel.band_hz == SUB_BAND and channel.snr_db == 60.0
        assert channel.uncertainty_ms == pytest.approx(3.5)
        assert channel.role == "sub" and channel.output == 7
        # anchored=False hands the timing back to the delay step.
        assert MeasuredIR.from_impulse("Sub", ir, anchored=False).arrival_ms is None

    def test_an_explicit_band_beats_the_one_recorded_on_the_ir(self) -> None:
        ir = ImpulseResponse(
            h=satellite_ir(3.0), samplerate=SR, meta={"band_hz": [100.0, 20_000.0]}
        )
        assert MeasuredIR.from_impulse("L", ir, band_hz=SUB_BAND).band_hz == SUB_BAND

    def test_a_number_only_channel_can_still_report_its_band(self) -> None:
        point = MeasuredIR("Sub", arrival_ms=4.0, band_hz=SUB_BAND).arrival(mode="reference")
        assert point.bandwidth_hz == pytest.approx(140.0)
        assert point.source == "given"

    def test_uncertainty_survives_when_the_picker_has_none(self) -> None:
        channel = MeasuredIR("L", satellite_ir(4.0), SR, uncertainty_ms=1.25)
        assert channel.arrival().uncertainty_ms == pytest.approx(1.25)

    def test_a_channel_with_neither_samples_nor_arrival_is_useless(self) -> None:
        with pytest.raises(DelayExtractionError, match="no samples"):
            MeasuredIR("X").arrival()
        with pytest.raises(PlanningError, match="samplerate"):
            MeasuredIR("X", satellite_ir(1.0)).arrival()
        with pytest.raises(PlanningError, match="arrival mode"):
            MeasuredIR("X", satellite_ir(1.0), SR, arrival_mode="nonsense").arrival()
        assert MeasuredIR("X").levels() is None


class TestLevelCrossCheck:
    def test_hints_have_the_gain_steps_sign(self) -> None:
        channels = small_set()
        channels["R"] = MeasuredIR("R", satellite_ir(12.3, peak_dbfs=-23.0), SR)
        plan = extract_delays(channels, reference="L")
        hints = level_trim_hints(plan)
        assert hints["L"] == pytest.approx(0.0)
        assert hints["R"] == pytest.approx(3.0), "a 3 dB quieter channel wants +3 dB"
        assert level_trim_hints(plan, use="rms")["R"] != pytest.approx(0.0)
        with pytest.raises(PlanningError, match="use must be"):
            level_trim_hints(plan, use="leq")

    def test_channels_without_samples_are_skipped(self) -> None:
        plan = extract_delays({"L": MeasuredIR("L", arrival_ms=1.0)}, reference="L")
        assert level_trim_hints(plan) == {}


# =================================================================================
# handoff from the acquisition stage
# =================================================================================


class TestAcquisitionHandoff:
    def test_deconvolved_responses_align_to_their_injected_delay(self) -> None:
        """Sweep -> IR -> delay plan, with the delay the room was built with."""
        responses: dict[str, MeasuredIR] = {}
        injected = {"L": 0.0, "R": 0.7, "C": -1.4}
        for name, extra_ms in injected.items():
            capture, sweep, lead = sweep_capture(6_000 + extra_ms * SR / 1000.0, SATELLITE_BAND)
            ir = measure_impulse_response(
                capture,
                sweep,
                SR,
                options=ImpulseOptions(ir_length_s=0.2, band_hz=SATELLITE_BAND),
                sweep_start=lead,
                noise_floor_samples=lead,
            )
            responses[name] = MeasuredIR.from_impulse(name, ir)
        plan = extract_delays(responses, reference="L")
        assert plan.relative_ms["R"] == pytest.approx(0.7, abs=0.05)
        assert plan.relative_ms["C"] == pytest.approx(-1.4, abs=0.05)
        assert plan.feasible
        # The acquisition stage's own arrival is what from_impulse carried over.
        assert plan.by_channel()["L"].arrival_ms == pytest.approx(
            responses["L"].arrival_ms or 0.0, abs=1e-6
        )

    def test_reference_alignment_gives_the_acoustic_flight_time(self) -> None:
        """A loopback-aligned IR is the reference mode's evidence, not a re-detection."""
        from minirew.signals import make_burst

        spec = SweepSpec(
            fstart=100.0, fend=15_000.0, duration_s=1.0, level_dbfs=-18.0, trailing_silence_s=0.2
        )
        sweep = make_log_sweep(spec, SR)
        lead = sweep_start_index(spec, SR)
        body = sweep[lead:]
        click = make_burst(2_000.0, 2, SR, level_dbfs=-12.0)
        plan_parts: dict[str, MeasuredIR] = {}
        for name, flight_ms in (("L", 6.0), ("R", 6.4)):
            capture = np.zeros(lead + body.size + SR // 2)
            start = int(lead + flight_ms * SR / 1000.0)
            capture[start : start + body.size] = body
            reference = np.zeros(capture.size)
            reference[500 : 500 + click.size] = click
            ir = measure_impulse_response(
                capture,
                sweep,
                SR,
                reference=reference,
                options=ImpulseOptions(ir_length_s=0.2, alignment="reference"),
                sweep_start=lead,
            )
            assert ir.alignment == "reference"
            plan_parts[name] = MeasuredIR.from_impulse(name, ir)
        plan = extract_delays(plan_parts, mode="reference", reference="L")
        assert {c.mode for c in plan.channels} == {"reference"}
        assert plan.relative_ms["R"] == pytest.approx(0.4, abs=0.05)


# =================================================================================
# the recorded rig (acceptance criterion)
# =================================================================================


@pytest.fixture(scope="module")
def recorded() -> dict[str, Any]:
    """The manifest's ``expected`` block, plus the channel/output map it belongs to."""
    data = json.loads((FIXTURES / "expected.json").read_text(encoding="utf-8"))
    out = dict(data["expected"])
    out["channels"] = data["channels"]
    out["device"] = data["device"]
    return out


def recorded_channels(recorded: dict[str, Any]) -> dict[str, MeasuredIR]:
    """The reference rig as impulse responses, built from its recorded measurements.

    Each channel's direct path arrives at ``reference_delay_ms + measured_offset_ms`` - the
    times REW reported against the left channel - and its IR peak sits ``measured_spl_db``
    above the 68 dB reference, so the levels tell the same story as the SPL trims.
    """
    alignment = recorded["time_alignment"]
    spl = recorded["spl"]["measured_spl_db"]
    base = float(alignment["reference_delay_ms"])
    channels: dict[str, MeasuredIR] = {}
    for index, (name, offset_ms) in enumerate(sorted(alignment["measured_offset_ms"].items())):
        is_sub = name.startswith("Sub")
        seed = 400 + index  # deterministic: a per-process salted hash would not be
        channels[name] = MeasuredIR(
            name=name,
            h=synthetic_ir(
                base + float(offset_ms),
                SUB_BAND if is_sub else SATELLITE_BAND,
                peak_dbfs=-20.0 + (float(spl[name]) - 68.0),
                min_phase=not is_sub,
                seed=seed,
            ),
            samplerate=SR,
            band_hz=SUB_BAND if is_sub else SATELLITE_BAND,
            role="sub" if is_sub else "satellite",
            group="subs" if is_sub else "mains",
            output=int(recorded["channels"][name]["output"]),
        )
    return channels


def merged_sub_response(recorded: dict[str, Any]) -> MeasuredIR:
    """The post-MSO re-measurement of the merged pair, as a single IR."""
    alignment = recorded["time_alignment"]
    arrival = float(alignment["reference_delay_ms"]) + float(alignment["post_mso_sub_offset_ms"])
    return MeasuredIR(
        "SubMerged",
        sub_ir(arrival, seed=99),
        SR,
        band_hz=SUB_BAND,
        role="sub",
        note="measured with both subs playing, after MSO merged them",
    )


class TestRecordedTimeAlignment:
    """Reproduce ``tests/fixtures/expected.json``'s recorded delays from IRs.

    The rig is synthesised from the recorded *measurements* (``measured_offset_ms``, the
    relative arrival times REW reported against the left channel, plus the post-MSO sub
    re-measurement) and their recorded levels, then put through the same
    :func:`extract_delays` call an operator would make: reference L, the 12 ms headroom
    and the merged sub pair with MSO's 11.78 ms sub-to-sub delay.

    Why 12 ms: a Flex HT delay word is unsigned, so REW's relative numbers cannot be
    written as they are; the reference speaker is given 12 ms of delay and every other
    channel its offset from that.  It is the smallest round reserve that (a) keeps the
    most-advanced channel non-negative after the merged-sub re-measurement, and (b) leaves
    room for MSO to move the subs *earlier* later without needing a re-align.  See
    ``docs/delay-alignment.md``.
    """

    TOLERANCE_MS = 0.1

    def test_recorded_delays_are_reproduced_to_0p1_ms(self, recorded: dict[str, Any]) -> None:
        alignment = recorded["time_alignment"]
        plan = extract_delays(
            recorded_channels(recorded),
            reference=alignment["reference_channel"],
            headroom_ms=float(alignment["reference_delay_ms"]),
            sub_merge=SubMerge(
                relative_delay_ms=float(recorded["mso"]["subback_delay_ms"]),
                merged=merged_sub_response(recorded),
            ),
        )
        for name, want in alignment["delays_ms"].items():
            got = plan.by_channel()[name].delay_ms
            assert got == pytest.approx(want, abs=self.TOLERANCE_MS), (
                f"{name}: extracted {got:.4f} ms, recorded {want:.4f} ms"
            )
        assert plan.applied_offset_ms == pytest.approx(12.0)
        assert plan.sub_merge is not None
        assert plan.sub_merge["relative_delay_ms"] == pytest.approx(11.78)

    def test_whole_sample_delays_match_the_preset(self, recorded: dict[str, Any]) -> None:
        alignment = recorded["time_alignment"]
        samplerate = int(recorded["device"]["samplerate_hz"])
        plan = extract_delays(
            recorded_channels(recorded),
            reference=alignment["reference_channel"],
            headroom_ms=float(alignment["reference_delay_ms"]),
            sub_merge=SubMerge(
                merged_offset_ms=float(alignment["post_mso_sub_offset_ms"]),
                relative_delay_ms=float(recorded["mso"]["subback_delay_ms"]),
            ),
        )
        samples = plan.output_samples(samplerate)
        for name, want in alignment["quantised_delay_samples_at_48k"].items():
            # Whole-sample rounding means one sample of disagreement is possible: an
            # extraction that is right to 0.1 ms is 4.8 samples at 48 kHz.
            assert abs(samples[name] - want) <= 1, f"{name}: {samples[name]} vs {want}"

    def test_relative_levels_reproduce_the_spl_trims(self, recorded: dict[str, Any]) -> None:
        """The IR levels must tell the same story as the SPL trims the human recorded."""
        spl = recorded["spl"]
        alignment = recorded["time_alignment"]
        plan = extract_delays(recorded_channels(recorded), reference=alignment["reference_channel"])
        hints = level_trim_hints(plan)
        reference_trim = float(spl["gains_db"][alignment["reference_channel"]])
        for name, trim in spl["gains_db"].items():
            want = float(trim) - reference_trim
            assert hints[name] == pytest.approx(want, abs=0.25), (
                f"{name}: IR levels suggest {hints[name]:+.2f} dB, SPL says {want:+.2f} dB"
            )

    def test_headroom_choice_is_documented_and_default(self, recorded: dict[str, Any]) -> None:
        assert float(recorded["time_alignment"]["reference_delay_ms"]) == DEFAULT_HEADROOM_MS
        # Without the headroom the plan is only feasible because L is not the earliest
        # speaker: the subs beat it to the microphone, so a bare relative delay would be
        # negative for them and the reserve is what makes the plan writable.
        bare = extract_delays(recorded_channels(recorded), reference="L", headroom_ms=0.0)
        assert bare.by_channel()["SubBack"].clamped == "low"
        assert not bare.feasible

    def test_device_range_is_the_one_the_writer_uses(self) -> None:
        assert DEFAULT_DELAY_RANGE_MS == (0.0, DEFAULT_MAX_DELAY_MS)


class TestWritePlanIntegration:
    """``extract_delays`` output feeds ``minirew xml write`` unchanged."""

    def test_delay_plan_can_drive_a_device_write_plan(self, recorded: dict[str, Any]) -> None:
        from minirew.minidsp import config_write as cw
        from minirew.minidsp.config_io import ms_to_samples, parse

        template = parse(REPO / "tests" / "fixtures" / "minidsp" / "channel_and_bm.xml")
        alignment = recorded["time_alignment"]
        plan = extract_delays(
            recorded_channels(recorded),
            reference=alignment["reference_channel"],
            headroom_ms=float(alignment["reference_delay_ms"]),
            sub_merge=SubMerge(
                merged_offset_ms=float(alignment["post_mso_sub_offset_ms"]),
                relative_delay_ms=float(recorded["mso"]["subback_delay_ms"]),
            ),
        )
        per_output = plan.per_output_ms()
        assert set(per_output) == {c["output"] for c in recorded["channels"].values()}
        device_plan = cw.load_plan(
            {
                "schema": cw.PLAN_SCHEMA_VERSION,
                "channel": [
                    {"output": output, "delay_ms": delay}
                    for output, delay in sorted(per_output.items())
                ],
            }
        )
        assert cw.validate_plan(template, device_plan) == ()
        resolution = cw.resolve_plan(template, device_plan)
        assert resolution.ok and resolution.warnings == ()
        written = {c.output: c.delay_ms for c in resolution.channels if c.delay_ms is not None}
        samples = plan.output_samples(48_000)
        for name, delay in plan.delays_ms.items():
            output = recorded["channels"][name]["output"]
            # The delay word is whole samples (and the file prints ms with two decimals),
            # so what lands on the device is this channel's delay rounded to the sample
            # grid - never a different delay.
            assert ms_to_samples(delay, 48_000) == samples[name]
            assert ms_to_samples(float(written[output]), 48_000) == samples[name]


# =================================================================================
# the CLI: a run on the fake backend, aligned
# =================================================================================


def run_cli(*argv: str, capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    from minirew.cli import main

    code = main(list(argv))
    captured = capsys.readouterr()
    return int(code), captured.out, captured.err


@pytest.fixture(scope="module")
def aligned_run(tmp_path_factory: pytest.TempPathFactory) -> tuple[Any, str, str]:
    """A tiny fake-backend run (three satellites) and where it landed."""
    from minirew.session import run_measurement

    root = tmp_path_factory.mktemp("delays-run")
    rig = reference_rig(positions=reference_positions()[:1])
    rig.ir_length_s = 0.2
    for channel in rig.channels:
        if channel.name not in {"L", "R", "C"}:
            channel.enabled = False
    report = run_measurement(
        rig, "fake", root=root, run_id="align", positions=["mlp"], channels=["L", "R", "C"]
    )
    assert report.ok
    return rig, str(root), report.run_id


class TestCli:
    def test_delays_prints_a_plan_for_the_run(
        self, aligned_run: Any, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rig, root, run_id = aligned_run
        code, out, err = run_cli("delays", "--root", root, "--run-id", run_id, capsys=capsys)
        assert code == 0, err
        assert "position mlp" in out and "delay/ms" in out
        for name in ("L", "R", "C"):
            assert name in out
        # The window a stored IR is cut into says nothing on its own; the plan has to use
        # the arrival the acquisition stage anchored, which is what "how" reports.
        assert "reference" in out
        # The spread of the relative delays is the rig's own geometry spread.
        predicted = rig.predicted_delays_ms(rig.position("mlp"))
        geometric = max(predicted.values()) - min(predicted.values())
        printed = re.search(r"spread ([0-9.]+) ms", out)
        assert printed is not None
        assert float(printed.group(1)) == pytest.approx(geometric, abs=0.05)

    def test_delays_json_is_machine_readable(
        self, aligned_run: Any, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rig, root, run_id = aligned_run
        code, out, err = run_cli(
            "--json",
            "delays",
            "--root",
            root,
            "--run-id",
            run_id,
            "--reference",
            "L",
            capsys=capsys,
        )
        assert code == 0, err
        data = json.loads(out)
        assert data["run_id"] == run_id and data["position"] == "mlp"
        assert data["reference"] == "L" and data["headroom_ms"] == DEFAULT_HEADROOM_MS
        delays = {c["channel"]: c["delay_ms"] for c in data["channels"]}
        assert delays["L"] == pytest.approx(DEFAULT_HEADROOM_MS, abs=0.05)
        predicted = rig.predicted_delays_ms(rig.position("mlp"))
        for name, delay_ms in predicted.items():
            assert delays[name] - DEFAULT_HEADROOM_MS == pytest.approx(
                delay_ms - predicted["L"], abs=0.25
            )
        assert data["output_samples"]["L"] == round(delays["L"] * 48)
        # geometry residuals are reported against the rig file
        assert all(c["expected_distance_m"] is not None for c in data["channels"])
        assert all(c["levels"]["peak_dbfs"] < 0 for c in data["channels"])

    def test_delays_honours_the_picker_and_offset_options(
        self, aligned_run: Any, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _, root, run_id = aligned_run
        code, out, err = run_cli(
            "--json",
            "delays",
            "--root",
            root,
            "--run-id",
            run_id,
            "--offset-mode",
            "tight",
            "--mode",
            "max_energy",
            "--threshold-db",
            "15",
            capsys=capsys,
        )
        assert code == 0, err
        data = json.loads(out)
        assert data["offset_mode"] == "tight"
        assert min(c["delay_ms"] for c in data["channels"]) == pytest.approx(0.0)
        assert data["arrival_mode"] == "max_energy"

    def test_delays_sub_merge_options_shape_the_sub_delays(
        self, aligned_run: Any, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _, root, run_id = aligned_run
        code, out, err = run_cli(
            "--json",
            "delays",
            "--root",
            root,
            "--run-id",
            run_id,
            "--reference",
            "L",
            "--sub-merged-offset",
            "-3.0",
            "--sub-relative-delay",
            "4.5",
            "--sub-front",
            "C",
            "--sub-rear",
            "R",
            capsys=capsys,
        )
        assert code == 0, err
        data = json.loads(out)
        delays = {c["channel"]: c["delay_ms"] for c in data["channels"]}
        assert delays["C"] == pytest.approx(9.0)
        assert delays["R"] == pytest.approx(13.5)
        assert data["sub_merge"]["relative_delay_ms"] == pytest.approx(4.5)

    def test_delays_refuses_a_position_that_is_not_in_the_run(
        self, aligned_run: Any, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _, root, run_id = aligned_run
        with pytest.raises(SystemExit) as excinfo:
            run_cli(
                "delays", "--root", root, "--run-id", run_id, "--position", "kitchen", capsys=capsys
            )
        assert "no measurements for position" in str(excinfo.value)

    def test_delays_needs_a_run_with_measurements(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from minirew.session import MeasurementStore

        MeasurementStore.create(
            tmp_path, "empty", {"rig": reference_rig().to_json_dict(), "run_id": "empty"}
        )
        code, _out, err = run_cli(
            "delays", "--root", str(tmp_path), "--run-id", "empty", capsys=capsys
        )
        assert code == 1
        assert "no completed measurements" in err
