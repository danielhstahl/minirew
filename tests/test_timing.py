"""The chirp that times every sweep (ADR 0005 §2).

Two claims matter, and both are asserted here rather than argued:

* the anchor is **accurate** - a known fractional delay comes back to a fraction of a
  matched-filter lobe, at a precision a narrow-band sweep could never reach; and
* the anchor is **per-measurement** - shift the capture the way a sound card does between
  two ``play_capture`` calls and the anchor moves with it, so the relative delay of two
  speakers is unchanged. That second claim is the entire reason the chirp exists.
"""

from __future__ import annotations

import math

import numpy as np
import pytest

from minirew.audio_io import PathSpec, SimulatedRoom
from minirew.errors import CaptureError, PlanningError
from minirew.impulse import fractional_shift, measure_impulse_response
from minirew.signals import SweepSpec, TimingChirp, make_log_sweep
from minirew.timing import (
    TimingAnchor,
    anchor_table,
    detect_anchor,
    place_playback,
    plan_layout,
    summarize_anchors,
)

SR = 48_000


def chirp(**kw: object) -> np.ndarray:
    return TimingChirp(**kw).render(SR)  # type: ignore[arg-type]


def sweep_spec(**kw: object) -> SweepSpec:
    base: dict[str, object] = {
        "fstart": 100.0,
        "fend": 18_000.0,
        "duration_s": 1.0,
        "level_dbfs": -12.0,
    }
    base.update(kw)  # type: ignore[arg-type]
    return SweepSpec(**base)  # type: ignore[arg-type]


def place(template: np.ndarray, at: float, size: int) -> np.ndarray:
    """``template`` arriving at sub-sample capture index ``at`` of a ``size`` capture."""
    whole = int(math.floor(at))
    total = max(int(size), whole + template.size + 8)
    buffer_ = np.zeros(total)
    buffer_[whole : whole + template.size] = template
    return fractional_shift(buffer_, at - whole)[:size]


def pair_capture(template: np.ndarray, layout: object, latency: float, size: int) -> np.ndarray:
    """A capture holding both chirps and nothing else, arriving ``latency`` samples late."""
    capture = place(template, latency, size)
    return capture + place(
        template,
        latency + layout.chirp_separation_samples,
        size,  # type: ignore[attr-defined]
    )


def pair_size(template: np.ndarray, layout: object, latency: float = 1_000.0) -> int:
    """How long a capture has to be to hold a pair arriving ``latency`` samples late."""
    return int(layout.total_samples + latency + 8)  # type: ignore[attr-defined]


def run_parts() -> tuple[np.ndarray, SweepSpec, object]:
    template = chirp()
    spec = sweep_spec()
    sweep = make_log_sweep(spec, SR)
    layout = plan_layout(chirp_samples=template.size, sweep_samples=sweep.size, samplerate=SR)
    return template, spec, layout


# ---------------------------------------------------------------------------------
# The signal itself
# ---------------------------------------------------------------------------------


class TestTimingChirp:
    def test_both_kinds_render_at_the_requested_peak(self) -> None:
        for kind in ("chirp", "click"):
            samples = TimingChirp(kind=kind).render(SR)
            assert samples.size > 32
            assert round(20 * np.log10(float(np.max(np.abs(samples)))), 3) == -24.0

    def test_rendering_is_deterministic(self) -> None:
        assert np.array_equal(TimingChirp().render(SR), TimingChirp().render(SR))

    def test_most_of_its_energy_is_in_the_band_it_claims(self) -> None:
        """A short burst has skirts - but they have to be a rounding error, not the signal."""
        low, high = 500.0, 8_000.0
        samples = TimingChirp(band_hz=(low, high)).render(SR)
        power = np.abs(np.fft.rfft(samples)) ** 2
        freqs = np.fft.rfftfreq(samples.size, 1.0 / SR)
        in_band = float(np.sum(power[(freqs >= low) & (freqs <= high)]))
        total = float(np.sum(power))
        assert in_band / total > 0.9

    def test_band_and_kind_are_validated(self) -> None:
        with pytest.raises(ValueError, match="timing kind must be one of"):
            TimingChirp(kind="mls")
        with pytest.raises(ValueError, match="span two distinct"):
            TimingChirp(band_hz=(900.0, 900.0))
        with pytest.raises(ValueError, match="band_hz must be a pair"):
            TimingChirp(band_hz=(500.0, 9_000.0, 12_000.0))
        with pytest.raises(ValueError, match="duration_ms"):
            TimingChirp(duration_ms=0.0)
        with pytest.raises(ValueError, match="level_dbfs"):
            TimingChirp(level_dbfs=3.0)
        with pytest.raises(ValueError, match="unknown timing-chirp"):
            TimingChirp.from_mapping({"kind": "chirp", "reverb": True})

    def test_a_descending_band_is_the_same_chirp(self) -> None:
        """A timing signal is characterised by the band it covers, not by which way it goes."""
        up = TimingChirp(band_hz=(500.0, 9_000.0))
        down = TimingChirp(band_hz=(9_000.0, 500.0))
        assert down.band_hz == up.band_hz
        assert np.array_equal(down.render(SR), up.render(SR))

    def test_from_mapping_copies_a_json_band_back(self) -> None:
        assert TimingChirp.from_mapping({"band_hz": [500.0, 9_000.0]}).band_hz == (500.0, 9_000.0)

    def test_the_lobe_is_the_bandwidth_not_the_duration(self) -> None:
        """The matched filter narrows with bandwidth: a longer chirp is not a sharper one."""
        wide = TimingChirp(band_hz=(400.0, 16_000.0), duration_ms=8.0)
        narrow = TimingChirp(band_hz=(400.0, 2_000.0), duration_ms=8.0)
        assert wide.lobe_ms(SR) < narrow.lobe_ms(SR)
        assert wide.lobe_ms(SR) == pytest.approx(1000.0 / (16_000.0 - 400.0), rel=1e-9)


# ---------------------------------------------------------------------------------
# Layout and placement
# ---------------------------------------------------------------------------------


class TestLayout:
    def test_positions_follow_from_the_lengths(self) -> None:
        layout = plan_layout(
            chirp_samples=100, sweep_samples=1000, samplerate=SR, lead_gap_s=0.1, tail_gap_s=0.2
        )
        assert layout.sweep_at == 100 + 4_800
        assert layout.trailing_at == layout.sweep_at + 1000 + 9_600
        assert layout.chirp_separation_samples == layout.trailing_at
        assert layout.total_samples == layout.trailing_at + 100

    def test_layout_rejects_nonsense(self) -> None:
        with pytest.raises(PlanningError, match="nothing to time"):
            plan_layout(chirp_samples=2, sweep_samples=1000, samplerate=SR)
        with pytest.raises(PlanningError, match="samplerate"):
            plan_layout(chirp_samples=100, sweep_samples=1000, samplerate=0)
        with pytest.raises(PlanningError, match="negative"):
            plan_layout(chirp_samples=100, sweep_samples=1000, samplerate=SR, lead_gap_s=-1.0)

    def test_playback_places_both_chirps_on_the_reference_and_the_sweep_elsewhere(self) -> None:
        template = chirp()
        sweep = make_log_sweep(sweep_spec(), SR)
        layout = plan_layout(chirp_samples=template.size, sweep_samples=sweep.size, samplerate=SR)
        playback = place_playback(
            template, sweep, layout, sweep_output=2, chirp_output=0, output_channels=4
        )
        assert playback.shape == (layout.total_samples, 4)
        assert np.allclose(playback[:, 1], 0.0)
        assert np.allclose(playback[layout.sweep_at : layout.sweep_at + sweep.size, 2], sweep)
        assert np.allclose(playback[0 : template.size, 0], template)
        assert np.allclose(
            playback[layout.trailing_at : layout.trailing_at + template.size, 0], template
        )
        # the same output is legal: measuring the reference speaker itself.
        both = place_playback(template, sweep, layout, sweep_output=0, output_channels=1)
        assert np.allclose(both[0 : template.size, 0], template)
        assert np.allclose(
            both[layout.trailing_at : layout.trailing_at + template.size, 0], template
        )
        assert np.allclose(both[layout.sweep_at : layout.sweep_at + sweep.size, 0], sweep)

    def test_playback_checks_sizes_and_indices(self) -> None:
        template = chirp()
        sweep = np.zeros(1000)
        with pytest.raises(PlanningError, match="sweep has"):
            place_playback(
                template,
                sweep,
                plan_layout(chirp_samples=template.size, sweep_samples=999, samplerate=SR),
                sweep_output=0,
            )
        with pytest.raises(PlanningError, match="chirp has"):
            place_playback(
                template,
                sweep,
                plan_layout(chirp_samples=template.size + 1, sweep_samples=1000, samplerate=SR),
                sweep_output=0,
            )
        with pytest.raises(PlanningError, match="not one of"):
            place_playback(
                template,
                sweep,
                plan_layout(chirp_samples=template.size, sweep_samples=1000, samplerate=SR),
                sweep_output=0,
                chirp_output=7,
                output_channels=4,
            )


# ---------------------------------------------------------------------------------
# Detection
# ---------------------------------------------------------------------------------


class TestDetectAnchor:
    def test_recovers_a_known_fractional_delay(self) -> None:
        template = chirp()
        truth = 1_000.35
        layout = plan_layout(chirp_samples=template.size, sweep_samples=1_000, samplerate=SR)
        capture = pair_capture(template, layout, truth, pair_size(template, layout, truth))
        anchor = detect_anchor(capture, chirp=template, layout=layout, samplerate=SR)
        assert anchor.lead_arrival == pytest.approx(truth, abs=0.15)
        assert anchor.ok and anchor.mode == "pair"
        assert anchor.dropped_samples == pytest.approx(0.0, abs=1e-9)
        assert anchor.sweep_start == pytest.approx(truth + layout.sweep_at, abs=0.15)
        assert anchor.uncertainty_ms is not None and anchor.uncertainty_ms < 0.05

    @pytest.mark.parametrize(("noise_db", "tolerance"), [(-70.0, 0.05), (-55.0, 0.2)])
    def test_tracks_the_delay_as_the_capture_gets_noisier(
        self, noise_db: float, tolerance: float
    ) -> None:
        template = chirp()
        rng = np.random.default_rng(7)
        truth = 800.0
        layout = plan_layout(chirp_samples=template.size, sweep_samples=100, samplerate=SR)
        size = pair_size(template, layout, truth)
        capture = pair_capture(template, layout, truth, size)
        capture = capture + rng.standard_normal(size) * 10 ** (noise_db / 20.0)
        anchor = detect_anchor(capture, chirp=template, layout=layout, samplerate=SR)
        assert anchor.lead_arrival == pytest.approx(truth, abs=tolerance)
        assert anchor.snr_db > 12.0

    def test_the_sweep_does_not_masquerade_as_a_chirp_pair(self) -> None:
        """The trap this design exists to avoid.

        A log sweep correlates with the 8 ms chirp template by more than the chirp's own
        autocorrelation peak, so "take the biggest correlation" returns the middle of the
        sweep. Requiring the pair is what makes that impossible.
        """
        template = chirp()
        sweep = make_log_sweep(sweep_spec(), SR)
        layout = plan_layout(chirp_samples=template.size, sweep_samples=sweep.size, samplerate=SR)
        capture = np.zeros(layout.total_samples)
        capture[layout.sweep_at : layout.sweep_at + sweep.size] = sweep
        loud = float(np.max(np.abs(sweep)))
        quiet = float(np.max(np.abs(template)))
        assert loud > quiet  # the sweep really is the louder thing in the room
        with pytest.raises(CaptureError, match="no timing chirp found"):
            detect_anchor(capture, chirp=template, layout=layout, samplerate=SR)

    def test_a_silent_capture_is_said_out_loud(self) -> None:
        template = chirp()
        layout = plan_layout(chirp_samples=template.size, sweep_samples=100, samplerate=SR)
        with pytest.raises(CaptureError, match="matched nothing"):
            detect_anchor(np.zeros(6_000), chirp=template, layout=layout, samplerate=SR)

    def test_a_capture_shorter_than_the_chirp_is_refused(self) -> None:
        template = chirp()
        layout = plan_layout(chirp_samples=template.size, sweep_samples=100, samplerate=SR)
        with pytest.raises(CaptureError, match="shorter than the timing chirp"):
            detect_anchor(np.ones(8), chirp=template, layout=layout, samplerate=SR)

    def test_a_truncated_capture_anchors_on_the_lead_and_says_what_it_lost(self) -> None:
        template, _spec, layout = run_parts()
        capture = place(template, 1_500.0, 1_500 + template.size + 4)
        anchor = detect_anchor(capture, chirp=template, layout=layout, samplerate=SR)
        assert anchor.mode == "lead"
        assert anchor.trail_arrival is None
        assert anchor.lead_arrival == pytest.approx(1_500.0, abs=0.15)
        assert not anchor.ok
        assert "capture ended before the trailing chirp" in anchor.problems[0]
        assert anchor.sweep_start == pytest.approx(anchor.lead_arrival + layout.sweep_at)

    def test_dropped_samples_inside_the_sweep_are_caught(self) -> None:
        """The failure a post-sweep chirp exists to find: the capture loses frames mid-sweep."""
        template, _spec, layout = run_parts()
        size = pair_size(template, layout)
        capture = pair_capture(template, layout, 1_000.0, size)
        clean = detect_anchor(capture, chirp=template, layout=layout, samplerate=SR)
        assert clean.ok and clean.dropped_samples == pytest.approx(0.0, abs=1e-9)

        hole = slice(layout.sweep_at + 1_000, layout.sweep_at + 1_500)
        cut = np.concatenate([capture[: hole.start], capture[hole.stop :]])
        anchor = detect_anchor(cut, chirp=template, layout=layout, samplerate=SR)
        assert anchor.dropped_samples == pytest.approx(-500.0, abs=1.0)
        assert anchor.dropped_ms == pytest.approx(-500.0 * 1000.0 / SR, rel=1e-9)
        assert not anchor.ok
        assert "dropped 500 samples" in anchor.problems[0]
        assert anchor.clock_ppm < 0

    def test_json_reports_everything_the_operator_acts_on(self) -> None:
        template, _spec, layout = run_parts()
        capture = pair_capture(template, layout, 1_000.0, pair_size(template, layout))
        anchor = detect_anchor(capture, chirp=template, layout=layout, samplerate=SR)
        payload = anchor.to_json_dict()
        assert set(payload) == {
            "kind",
            "mode",
            "lead_arrival_sample",
            "sweep_start_sample",
            "latency_ms",
            "trail_arrival_sample",
            "dropped_samples",
            "clock_ppm",
            "snr_db",
            "trail_snr_db",
            "uncertainty_ms",
            "problems",
        }
        assert payload["mode"] == "pair"
        assert "anchor" in str(anchor)
        assert "layout" in str(layout)


# ---------------------------------------------------------------------------------
# In a room: the claim the design rests on
# ---------------------------------------------------------------------------------


def room(
    *, left_delay: float, right_delay: float, latency: int = 96, rt60_s: float = 0.0
) -> SimulatedRoom:
    return SimulatedRoom(
        {
            (0, 0): PathSpec(delay_samples=left_delay, gain_db=-20.0, rt60_s=rt60_s),
            (1, 0): PathSpec(delay_samples=right_delay, gain_db=-20.0, rt60_s=rt60_s),
        },
        samplerate=SR,
        noise_floor_dbfs=-95.0,
        capture_latency_samples=latency,
        seed=3,
    )


def measure(reference: int, output: int, r: SimulatedRoom) -> tuple[TimingAnchor, float]:
    """One chirp-anchored measurement of ``output``, timed against a chirp from ``reference``."""
    template, spec, layout = run_parts()
    sweep = make_log_sweep(spec, SR)
    playback = place_playback(
        template, sweep, layout, sweep_output=output, chirp_output=reference, output_channels=2
    )
    capture = r.render(playback, tail_s=0.05)[:, 0]
    anchor = detect_anchor(capture, chirp=template, layout=layout, samplerate=SR)
    lead = spec.samples_at(SR)[0]
    ir = measure_impulse_response(
        capture, sweep, SR, sweep_start=lead, anchored_start=anchor.sweep_start + lead
    )
    return anchor, float(ir.flight_samples)


class TestInARoom:
    def test_the_anchor_measures_the_card_and_the_reference_path(self) -> None:
        """Both channels are timed by the *same* chirp from L, so their anchors agree."""
        r = room(left_delay=1_200.4, right_delay=1_560.0)
        left, _ = measure(0, 0, r)
        right, _ = measure(0, 1, r)
        assert left.latency_samples == pytest.approx(96 + 1_200.4, abs=0.4)
        assert right.latency_samples == pytest.approx(left.latency_samples, abs=0.2)

    def test_relative_flight_survives_a_card_that_shifts_between_calls(self) -> None:
        """The whole point: a card offset that changes per measurement does not move the delay.

        ``alignment='self'`` anchored on the nominal lead-in, so a shift of the capture
        between two ``play_capture`` calls went straight into the delay. Here the shift is
        measured by the chirp and cancels.

        Whole-sample path delays: the fake room renders a fractional delay as a two-tap
        linear interpolation, which is a mild filter on the sweep and moves the wavelet's own
        onset by a couple of samples. That is a property of the simulation, so the geometry
        here is integer and the fractional case is asserted on the anchor itself.
        """
        truth = 1_560.0 - 1_200.0
        r = room(left_delay=1_200.0, right_delay=1_560.0)
        _left_anchor, left_flight = measure(0, 0, r)
        _right_anchor, right_flight = measure(0, 1, r)
        assert right_flight - left_flight == pytest.approx(truth, abs=0.75)

        # ... and now with 1000 extra samples of latency on the second call only.
        shifted = room(left_delay=1_200.0, right_delay=1_560.0, latency=96)
        template, spec, layout = run_parts()
        sweep = make_log_sweep(spec, SR)
        playback = place_playback(
            template, sweep, layout, sweep_output=1, chirp_output=0, output_channels=2
        )
        capture = np.concatenate([np.zeros(1_000), shifted.render(playback, tail_s=0.05)[:, 0]])
        anchor = detect_anchor(capture, chirp=template, layout=layout, samplerate=SR)
        lead = spec.samples_at(SR)[0]
        ir = measure_impulse_response(
            capture, sweep, SR, sweep_start=lead, anchored_start=anchor.sweep_start + lead
        )
        assert anchor.latency_samples == pytest.approx(96 + 1_200.0 + 1_000, abs=0.5)
        assert float(ir.flight_samples) - left_flight == pytest.approx(truth, abs=0.75)

    def test_a_reverberant_room_costs_the_onset_a_few_samples_not_the_anchor(self) -> None:
        """The chirp is unbothered by reverb; the sweep's *onset estimate* is a little.

        With a seeded tail on each path, the two impulse responses' threshold crossings land
        a few samples apart for reasons that have nothing to do with timing - which is worth
        recording as the size of the effect rather than pretending it is not there.
        """
        truth = 1_560.0 - 1_200.0
        r = room(left_delay=1_200.0, right_delay=1_560.0, rt60_s=0.25)
        left_anchor, left_flight = measure(0, 0, r)
        right_anchor, right_flight = measure(0, 1, r)
        assert left_anchor.lead_arrival == pytest.approx(96 + 1_200.0, abs=0.5)
        assert right_anchor.lead_arrival == pytest.approx(96 + 1_200.0, abs=0.5)
        assert right_flight - left_flight == pytest.approx(truth, abs=4.0)

    def test_a_sub_sweeper_gets_a_real_arrival_from_the_chirp(self) -> None:
        """A 10-150 Hz sweep cannot resolve its own onset; the chirp can time it anyway."""
        template = chirp()
        spec = SweepSpec(fstart=10.0, fend=150.0, duration_s=2.0, level_dbfs=-12.0)
        sweep = make_log_sweep(spec, SR)
        layout = plan_layout(chirp_samples=template.size, sweep_samples=sweep.size, samplerate=SR)
        r = room(left_delay=1_200.4, right_delay=1_200.4)
        playback = place_playback(
            template, sweep, layout, sweep_output=1, chirp_output=0, output_channels=2
        )
        capture = r.render(playback, tail_s=0.2)[:, 0]
        anchor = detect_anchor(capture, chirp=template, layout=layout, samplerate=SR)
        assert anchor.ok
        assert anchor.uncertainty_ms is not None and anchor.uncertainty_ms < 0.05
        assert anchor.lead_arrival == pytest.approx(96 + 1_200.4, abs=0.4)


# ---------------------------------------------------------------------------------
# Across a run
# ---------------------------------------------------------------------------------


class TestSummary:
    def anchors(self) -> list[tuple[str, TimingAnchor]]:
        template, _spec, layout = run_parts()
        out = []
        for name, shift in (("L", 0.0), ("R", 3.0), ("C", -2.0)):
            size = pair_size(template, layout, 1_000.0 + shift)
            capture = pair_capture(template, layout, 1_000.0 + shift, size)
            out.append((name, detect_anchor(capture, chirp=template, layout=layout, samplerate=SR)))
        return out

    def test_a_steady_run_is_reported_steady(self) -> None:
        summary = summarize_anchors(self.anchors())
        assert summary["stable"] is True
        assert summary["measurements"] == 3
        assert summary["latency_spread_ms"] < 0.2
        assert summary["problems"] == []

    def test_jitter_and_problems_are_listed_not_summarised_away(self) -> None:
        anchors = self.anchors()
        steady = anchors[0][1]
        anchors.append(
            (
                "SubBack",
                TimingAnchor(
                    samplerate=SR,
                    lead_arrival=steady.lead_arrival,
                    sweep_start=steady.sweep_start + 5_000,
                    latency_samples=steady.latency_samples + 5_000,
                    problems=("the capture dropped 12 samples",),
                ),
            )
        )
        summary = summarize_anchors(anchors)
        assert summary["stable"] is False
        assert summary["latency_spread_ms"] > 100
        assert any("dropped 12 samples" in problem for problem in summary["problems"])
        assert "SubBack" in anchor_table(anchors)

    def test_the_table_names_the_columns(self) -> None:
        header = anchor_table(self.anchors()).splitlines()[0]
        for column in ("channel", "latency/ms", "SNR/dB", "drop"):
            assert column in header

    def test_an_empty_run_is_an_error(self) -> None:
        with pytest.raises(PlanningError, match="no anchors"):
            summarize_anchors([])


# ---------------------------------------------------------------------------------
# Guard rails and reporting extras
# ---------------------------------------------------------------------------------


class TestGuardRails:
    def test_layout_reports_in_milliseconds_too(self) -> None:
        template = chirp()
        layout = plan_layout(chirp_samples=template.size, sweep_samples=4_800, samplerate=SR)
        times = layout.at(SR)
        assert times["sweep_at_ms"] == pytest.approx(1000.0 * layout.sweep_at / SR)
        assert times["total_ms"] > times["trailing_at_ms"] > times["sweep_at_ms"]

    def test_detect_validates_its_options(self) -> None:
        template, _spec, layout = run_parts()
        capture = pair_capture(template, layout, 1_000.0, pair_size(template, layout))
        every = {"chirp": template, "layout": layout, "samplerate": SR}
        with pytest.raises(PlanningError, match="samplerate must be positive"):
            detect_anchor(capture, **{**every, "samplerate": 0})
        with pytest.raises(PlanningError, match="bandwidth_hz must be positive"):
            detect_anchor(capture, **{**every, "bandwidth_hz": 0.0})
        with pytest.raises(PlanningError, match="max_latency_s must be positive"):
            detect_anchor(capture, **{**every, "max_latency_s": 0.0})
        with pytest.raises(PlanningError, match="trail_window_ms cannot be negative"):
            detect_anchor(capture, **{**every, "trail_window_ms": -1.0})
        with pytest.raises(CaptureError, match="empty capture"):
            detect_anchor(np.zeros(0), **every)
        with pytest.raises(CaptureError, match="empty timing chirp"):
            detect_anchor(capture, **{**every, "chirp": np.zeros(0)})
        # an explicit bandwidth is honoured instead of measuring the template
        named = detect_anchor(capture, **{**every, "bandwidth_hz": 1_000.0})
        assert named.uncertainty_ms == pytest.approx(
            1.0 / (2.0 * math.sqrt(10 ** (named.snr_db / 20.0))), rel=1e-6
        )

    def test_place_playback_refuses_a_sweep_output_that_is_not_there(self) -> None:
        template = chirp()
        layout = plan_layout(chirp_samples=template.size, sweep_samples=100, samplerate=SR)
        with pytest.raises(PlanningError, match="sweep output"):
            place_playback(template, np.zeros(100), layout, sweep_output=5, output_channels=2)
