"""End-to-end measurement session tests: names, artifacts, retries, journal, latency.

Covers mini-7ys.1 (session/naming), mini-7ys.3 (clip retries), mini-7ys.6 (journal,
resume, interrupts) and the latency/reference acceptance criteria.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import numpy as np
import pytest

from minirew.audio_io import measure_round_trip_latency
from minirew.errors import MinirewError
from minirew.fake import fake_backend_for, rooms_for
from minirew.session import Job, MeasurementSession, MeasurementStore, run_measurement
from minirew.util import db_to_lin  # noqa: F401  (kept for the level arithmetic above)


def small_rig_copy(**overrides):
    """A private copy of the short-sweep reference rig that a test may mutate."""
    from minirew.rig import MicPosition, reference_positions, reference_rig

    rig = copy.deepcopy(reference_rig(positions=reference_positions()[:1]))
    rig.ir_length_s = 0.2
    rig.positions = [MicPosition("mlp", (2.8, 0.0, 1.1))]
    for channel in rig.channels:
        if channel.name not in {"L", "C", "SubFront"}:
            channel.enabled = False
    for key, value in overrides.items():
        setattr(rig, key, value)
    return rig


@pytest.fixture
def session(small_rig, tmp_path) -> MeasurementSession:
    return MeasurementSession(small_rig, "fake", root=tmp_path / "run", run_id="unit")


class TestSingleChannel:
    def test_channel_name_round_trip(self, small_rig, tmp_path) -> None:
        rig = small_rig_copy()
        report = run_measurement(
            rig, "fake", root=tmp_path / "run", run_id="names", positions=["mlp"], channels=["C"]
        )
        assert [m.channel for m in report.measurements] == ["C"]
        measurement = report.measurements[0]
        assert measurement.group == "center" and measurement.position == "mlp"
        assert measurement.job.id == "C@mlp"

        state = MeasurementStore(report.root.parent, report.run_id)
        loaded = state.load_measurement(Job("C", "mlp"))
        assert loaded.channel == "C" and loaded.group == "center"
        assert json.dumps(loaded.to_json_dict())
        # The journal stores the human name next to the output number it drives.
        journal = state.load_state()["C@mlp"]
        assert (journal.channel, journal.output, journal.status) == (
            "C",
            rig.channel("C").output,
            "done",
        )

    def test_artifacts_land_on_disk(self, small_rig, tmp_path) -> None:
        report = run_measurement(
            small_rig_copy(), "fake", root=tmp_path, run_id="art", positions=["mlp"], channels=["L"]
        )
        directory = report.root / Job("L", "mlp").dirname
        assert {p.name for p in directory.iterdir()} >= {"ir.npz", "fr.csv", "meta.json"}
        assert any(name.startswith("fr_1-") for name in report.jobs[0].artifacts)
        with np.load(directory / "ir.npz") as blob:
            assert blob["h"].size == report.measurements[0].ir.h.size
        assert (report.root / "summary.csv").is_file() and (report.root / "summary.json").is_file()

    def test_ir_length_and_snr_and_smoothing(self, session, small_rig) -> None:
        result = session.measure_channel(small_rig.channel("L"), small_rig.position("mlp"))
        ir = result.ir
        assert ir.length_s == pytest.approx(small_rig.ir_length_s, abs=0.02)
        assert ir.snr_db is not None and ir.snr_db > 30.0
        assert ir.clip is not None and not ir.clip.clipped
        assert set(result.smoothed) >= {"1/12", "1/6", "1/3"}
        assert result.transfer is not None and len(result.transfer) > 100

    def test_sub_uses_its_own_sweep_and_band(self, session, small_rig) -> None:

        satellite = session.sweep_for(small_rig.channel("C"))
        sub_spec = session.sweep_for(small_rig.channel("SubFront"))
        assert sub_spec.fend <= 250.0 and satellite.fend >= 15_000.0
        assert sub_spec != satellite, "the sub needs its own (longer, low-banded) sweep"
        result = session.measure_channel(small_rig.channel("SubFront"), small_rig.position("mlp"))
        assert result.kind == "sub"
        # No HF garbage: almost all the IR energy stays inside the sub's band.
        from scipy.signal import welch

        freqs, psd = welch(result.ir.h, fs=small_rig.samplerate, nperseg=2048)
        inside = (freqs >= 20.0) & (freqs <= 200.0)
        outside = freqs >= 2_000.0
        rejection = 10.0 * np.log10(float(psd[outside].mean()) / float(psd[inside].mean()))
        assert rejection < -40.0, f"only {abs(rejection):.0f} dB of sub-band rejection"
        assert result.ir.snr_db is not None and result.ir.snr_db > 25.0

    def test_spl_reading_uses_the_rig_target(self, session, small_rig) -> None:
        channel = small_rig.channel("L")
        result = session.measure_channel(channel, small_rig.position("mlp"))
        assert result.spl.target_db == pytest.approx(channel.spl_target_db)
        assert 60.0 < result.spl.spl_db < 110.0
        assert result.spl.reliable


class TestClippingRetry:
    def test_hot_channel_is_replayed_6db_quieter(self, tmp_path) -> None:
        rig = small_rig_copy()
        # +35 dB on L drives the capture straight into full scale on the first pass.
        backend = fake_backend_for(rig, rooms=rooms_for(rig, spl_offsets={"L": 35.0}))
        report = run_measurement(
            rig, backend, root=tmp_path, run_id="clip", positions=["mlp"], channels=["L"]
        )
        measurement = report.measurements[0]
        assert measurement.clip_retries >= 1
        assert not measurement.clipped
        original = rig.sweep_for(rig.channel("L")).level_dbfs
        assert measurement.play_level_dbfs == pytest.approx(
            original - 6.0 * measurement.clip_retries
        )
        assert any("clipped" in w and "replayed" in w for w in measurement.warnings)
        assert report.jobs[0].status == "done"

    def test_retry_gives_up_after_the_configured_attempts(self, tmp_path) -> None:
        rig = small_rig_copy(max_clip_retries=0)
        backend = fake_backend_for(rig, rooms=rooms_for(rig, spl_offsets={"L": 60.0}))
        report = run_measurement(
            rig, backend, root=tmp_path, run_id="clip", positions=["mlp"], channels=["L"]
        )
        assert not report.ok and report.failed
        assert "ClippedCaptureError" in report.failed[0].error
        assert report.counts["failed"] == 1

    def test_missing_output_is_deferred_not_fatal(self, tmp_path) -> None:
        """A rig file that names more outputs than the device has is a config fix, not a failure."""
        rig = small_rig_copy()
        inner = fake_backend_for(rig, output_channels=2)

        class TwoOutputBackend:
            """Plays on output 3 the way a 2-output device refuses to."""

            name = "two_out"

            def play_capture(self, playback, *args, **kwargs):
                if (kwargs.get("context") or {}).get("channel") == "C":
                    raise MinirewError("playback needs output 3, the device has 2 channels")
                return inner.play_capture(playback, *args, **kwargs)

            def close(self) -> None:
                pass

        report = run_measurement(
            rig,
            TwoOutputBackend(),
            root=tmp_path,
            run_id="dead",
            positions=["mlp"],
            channels=["L", "C"],
        )
        assert report.deferred == ["C"]
        assert {m.channel for m in report.measurements} == {"L"}
        assert any("not present" in w for w in report.warnings)
        assert report.ok


class TestLatencyAndReference:
    def test_round_trip_latency_is_measured_on_the_backend(self) -> None:
        """The click measurement tracks the card's latency; the speaker's flight time
        rides along on top and is subtracted by the caller."""
        rig = small_rig_copy()
        flights = {}
        for latency in (0, 512, 2_048):
            backend = fake_backend_for(rig, capture_latency_samples=latency)
            flights[latency] = measure_round_trip_latency(
                backend, samplerate=48_000, duration_s=0.2
            ).lag_samples
        assert flights[512] - flights[0] == pytest.approx(512, abs=4.0)
        assert flights[2048] - flights[512] == pytest.approx(1_536, abs=4.0)
        assert flights[0] > 0.0  # the room's own flight time is included, as documented
        assert (
            measure_round_trip_latency(
                fake_backend_for(rig), samplerate=48_000, duration_s=0.2
            ).mode
            == "loopback"
        )

    def test_flight_times_match_the_rig_geometry(self, tmp_path) -> None:
        rig = small_rig_copy()
        report = run_measurement(
            rig, "fake", root=tmp_path, run_id="geo", positions=["mlp"], channels=["L", "C"]
        )
        predicted = rig.predicted_delays_ms(rig.position("mlp"))
        for measurement in report.measurements:
            # "self" alignment still carries the fake card's 512-sample latency.
            assert measurement.ir.arrival_ms == pytest.approx(
                predicted[measurement.channel] + 1000.0 * 512 / 48_000, abs=0.3
            )

    def test_loopback_reference_cancels_the_card_latency(self, tmp_path) -> None:
        rig = small_rig_copy(
            alignment="reference", reference_output=1, reference_input_channel=2, input_channels=2
        )
        report = run_measurement(
            rig, "fake", root=tmp_path, run_id="ref", positions=["mlp"], channels=["L", "C"]
        )
        predicted = rig.predicted_delays_ms(rig.position("mlp"))
        assert len(report.measurements) == 2
        for measurement in report.measurements:
            assert measurement.ir.alignment == "reference"
            assert measurement.ir.arrival_ms == pytest.approx(
                predicted[measurement.channel], abs=0.25
            )

    def test_measured_latency_correction_is_applied(self, tmp_path) -> None:
        """A latency written back to the rig file is applied to every arrival."""
        plain = run_measurement(
            small_rig_copy(),
            "fake",
            root=tmp_path,
            run_id="plain",
            positions=["mlp"],
            channels=["L"],
        )
        rig = small_rig_copy(input_latency_correction_s=512 / 48_000)
        corrected = run_measurement(
            rig, "fake", root=tmp_path / "b", run_id="corr", positions=["mlp"], channels=["L"]
        )
        before = plain.measurements[0].ir.arrival_ms
        after = corrected.measurements[0].ir.arrival_ms
        assert before - after == pytest.approx(1000.0 * 512 / 48_000, abs=1e-6)
        assert corrected.measurements[0].ir.meta["latency_corrected_samples"] == pytest.approx(
            -512.0
        )


class TestJournal:
    def test_resume_skips_completed_jobs(self, tmp_path) -> None:
        rig = small_rig_copy()
        first = run_measurement(
            rig, "fake", root=tmp_path, run_id="r", positions=["mlp"], channels=["L", "C"]
        )
        assert first.counts["done"] == 2
        before = {job.id: job.attempts for job in first.jobs}

        second = run_measurement(
            rig,
            "fake",
            root=tmp_path,
            run_id="r",
            positions=["mlp"],
            channels=["L", "C"],
            resume=True,
        )
        assert second.counts["done"] == 2
        for job in second.jobs:
            assert job.attempts == before[job.id], f"{job.id} was measured twice"
        assert [m.channel for m in second.measurements] == ["C", "L"] or sorted(
            m.channel for m in second.measurements
        ) == ["C", "L"]
        # The resumed numbers came off the disk and are bit-identical.
        store = MeasurementStore(second.root.parent, second.run_id)
        for measurement in second.measurements:
            assert np.allclose(store.load_measurement(measurement.job).ir.h, measurement.ir.h)

    def test_interrupt_mid_run_resumes_without_remeasuring(self, tmp_path) -> None:
        rig = small_rig_copy()
        inner = fake_backend_for(rig)

        class Flaky:
            """Dies on the second job the way a dropped USB device does."""

            name = "flaky"

            def __init__(self) -> None:
                self.calls = 0

            def play_capture(self, *args, **kwargs):
                self.calls += 1
                if self.calls > 1:
                    raise KeyboardInterrupt()
                return inner.play_capture(*args, **kwargs)

            def close(self) -> None:
                pass

        session = MeasurementSession(
            rig,
            Flaky(),
            root=tmp_path,
            run_id="interrupted",
            positions=["mlp"],
            channels=["L", "C", "SubFront"],
        )
        with pytest.raises(KeyboardInterrupt):
            session.run()
        state = session.store.load_state()
        assert state["L@mlp"].status == "done"
        assert state["C@mlp"].status == "running"  # interrupted, so explicitly not done
        assert state["SubFront@mlp"].status == "pending"

        resumed = MeasurementSession(
            rig,
            "fake",
            root=tmp_path,
            run_id="interrupted",
            positions=["mlp"],
            channels=["L", "C", "SubFront"],
            resume=True,
        )
        report = resumed.run()
        assert report.ok and report.counts["done"] == 3
        after = resumed.store.load_state()
        assert after["L@mlp"].attempts == 1, "the finished job was not replayed"
        assert after["C@mlp"].attempts == 2
        assert {Path(p).name for p in after["SubFront@mlp"].artifacts} >= {"ir.npz", "meta.json"}

    def test_failure_is_recorded_and_the_run_continues(self, tmp_path) -> None:
        rig = small_rig_copy()
        backend = fake_backend_for(rig, rooms=rooms_for(rig, spl_offsets={"C": 60.0}))
        session = MeasurementSession(
            rig, backend, root=tmp_path, run_id="partial", positions=["mlp"], channels=["L", "C"]
        )
        report = session.run()
        assert report.counts["done"] == 1 and report.counts["failed"] == 1
        assert "L" in report.table() and "FAILED" in report.table()
        assert not report.ok

    def test_progress_callback_and_store_layout(self, tmp_path) -> None:
        seen: list[str] = []
        rig = small_rig_copy()
        run_measurement(
            rig,
            "fake",
            root=tmp_path,
            run_id="cb",
            positions=["mlp"],
            channels=["L"],
            progress=lambda event, **kw: seen.append(event),
        )
        assert seen == ["start", "done"]
        store = MeasurementStore.open(tmp_path, "cb")
        assert store.manifest()["requested_channels"] == ["L"]
        assert set(store.load_state()) == {"L@mlp"}
        with pytest.raises(MinirewError):
            store.load_measurement(Job("R", "mlp"))
