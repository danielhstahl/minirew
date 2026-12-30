"""Hardware smoke-test decision logic (mini-7ys.9).

Every verdict the smoke test can produce - including the "your audio path is broken"
ones - is exercised here against stub backends, because on real gear you only meet
them once and in a panic.  The happy path is covered by the CLI self-test job.
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np

from minirew.audio_io import Capture, DeviceInfo, RateCheck
from minirew.fake import fake_backend_for, rooms_for
from minirew.hardware_smoke import (
    AUDIO_GROUPS,
    Check,
    SmokeReport,
    kernel_card_names,
    run_smoke,
)
from minirew.rig import Rig, reference_positions, reference_rig

SR = 48_000


def device(
    name: str,
    index: int,
    *,
    inputs: int = 0,
    outputs: int = 0,
    host_api: str = "Linux ALSA",
    rate: float = 48_000.0,
) -> DeviceInfo:
    return DeviceInfo(
        name=name,
        index=index,
        max_input_channels=inputs,
        max_output_channels=outputs,
        host_api=host_api,
        default_samplerate=rate,
    )


class StubBackend:
    """A backend that can be made to fail in exactly one way."""

    name = "stub"

    def __init__(
        self,
        devices: list[DeviceInfo],
        *,
        fail_devices: str | None = None,
        fail_record: str | None = None,
        fail_play: str | None = None,
        noise_dbfs: float = -92.0,
        record_levels: list[float] | None = None,
        rate_support: dict[str, bool] | None = None,
        inner=None,
    ) -> None:
        self._devices = devices
        self.fail_devices = fail_devices
        self.fail_record = fail_record
        self.fail_play = fail_play
        self.noise_dbfs = noise_dbfs
        self.record_levels = record_levels
        self.rate_support_map = rate_support
        self.inner = inner
        self.play_calls = 0

    def devices(self):
        if self.fail_devices:
            raise RuntimeError(self.fail_devices)
        return self._devices

    def record(
        self, *, duration_s: float, samplerate: int, input=None, input_channels: int = 1, **kw
    ):
        if self.fail_record:
            raise RuntimeError(self.fail_record)
        n = int(duration_s * samplerate)
        rng = np.random.default_rng(1)
        channels = max(1, input_channels)
        levels = self.record_levels or [self.noise_dbfs] * channels
        data = np.stack(
            [rng.standard_normal(n) * 10.0 ** (float(level) / 20.0) for level in levels[:channels]],
            axis=1,
        )
        return Capture(data=data, samplerate=samplerate, backend=self.name)

    def play_capture(self, playback, **kwargs):
        self.play_calls += 1
        if self.fail_play:
            raise RuntimeError(self.fail_play)
        return self.inner.play_capture(playback, **kwargs)

    def close(self) -> None:
        pass

    def rate_support(self, samplerate, *, kind="input", device=None, channels=1):
        """Would this device open at ``samplerate``? ``None`` when the stub has no opinion."""
        if self.rate_support_map is None:
            return None
        return self.rate_support_map.get(getattr(device, "name", ""))


def mini_rig(**overrides) -> Rig:
    rig = reference_rig(positions=reference_positions()[:1])
    rig.ir_length_s = 0.2
    for channel in rig.channels:
        channel.enabled = channel.name in {"L", "SubFront"}
    for key, value in overrides.items():
        setattr(rig, key, value)
    return rig


def stub_with_real_room(rig: Rig, **kwargs) -> StubBackend:
    inner = fake_backend_for(rig, **kwargs.pop("room_kwargs", {}))
    return StubBackend(inner.devices(), inner=inner, **kwargs)


class TestVerdicts:
    def test_missing_backend_is_the_only_check_and_explains_itself(self) -> None:
        report = run_smoke(backend="sndio")
        assert [c.name for c in report.checks] == ["backend-available"]
        assert not report.ok
        assert "install libportaudio2" in report.checks[0].hint

    def test_device_enumeration_failure_is_reported_not_raised(self) -> None:
        backend = StubBackend([], fail_devices="ALSA card 0 is busy")
        report = run_smoke(backend=backend, rig=mini_rig())
        assert [c.name for c in report.checks] == ["backend-available", "enumerate-devices"]
        assert "busy" in report.checks[-1].detail

    def test_no_devices_at_all_gives_a_hint(self) -> None:
        report = run_smoke(backend=StubBackend([]), rig=mini_rig())
        entry = next(c for c in report.checks if c.name == "enumerate-devices")
        assert not entry.ok
        assert (
            not report.ok
            and next(c for c in report.checks if c.name == "capture-device").ok is False
        )

    def test_capture_device_falls_back_to_the_umik_search(self) -> None:
        devices = [
            device("UMIK-2 (2 input, 1 output)", 3, inputs=2),
            device("Flex HT", 4, outputs=8),
        ]
        rig = mini_rig(input_device="HDMI Audio")
        backend = stub_with_real_room(rig)
        report = run_smoke(
            backend=StubBackend(devices, inner=backend.inner), rig=rig, check_outputs=False
        )
        entry = next(c for c in report.checks if c.name == "capture-device")
        assert entry.ok and "found by UMIK search" in entry.detail

    def test_a_mic_that_is_not_the_model_the_rig_describes_is_a_failure(self) -> None:
        """The model is the SPL scale, so this check exists to make a constant level error loud.

        A UMIK-1 described as `umik2` (or the reverse) moves every dB SPL number by 12 dB with a
        real UMIK-1 calibration file, and every internal verdict still agrees with every other one -
        so the only place it can be caught is where the device name meets the rig file.
        """
        devices = [
            device("UMIK-2 (2 input, 1 output)", 3, inputs=2),
            device("Flex HT", 4, outputs=8),
        ]
        rig = mini_rig(input_device="UMIK-2", mic_model="umik1")
        backend = stub_with_real_room(rig)
        report = run_smoke(
            backend=StubBackend(devices, inner=backend.inner), rig=rig, check_outputs=False
        )
        entry = next(c for c in report.checks if c.name == "mic-model")
        assert not entry.ok and not entry.skipped, entry
        assert "12 dB" in entry.hint and "mic_model" in entry.hint
        assert report.ok is False

    def test_a_matching_device_and_rig_model_passes(self) -> None:
        devices = [device("UMIK1 (1 input)", 3, inputs=1), device("Flex HT", 4, outputs=8)]
        rig = mini_rig(input_device="UMIK1", mic_model="umik1")
        backend = stub_with_real_room(rig)
        report = run_smoke(
            backend=StubBackend(devices, inner=backend.inner), rig=rig, check_outputs=False
        )
        entry = next(c for c in report.checks if c.name == "mic-model")
        assert entry.ok and not entry.skipped, entry.detail

    def test_a_non_umik_capture_device_skips_the_model_check(self) -> None:
        devices = [device("USB Audio CODEC", 3, inputs=2), device("Flex HT", 4, outputs=8)]
        rig = mini_rig(input_device="USB Audio CODEC")
        backend = stub_with_real_room(rig)
        report = run_smoke(
            backend=StubBackend(devices, inner=backend.inner), rig=rig, check_outputs=False
        )
        entry = next(c for c in report.checks if c.name == "mic-model")
        assert entry.skipped and "not a UMIK" in entry.detail

    def test_the_simulated_backend_skips_the_model_check(self) -> None:
        """The fake's device is named UMIK-2 whatever the rig says, so the check must not fire."""
        report = run_smoke(backend="fake", rig=mini_rig(mic_model="umik1"), check_outputs=False)
        entry = next(c for c in report.checks if c.name == "mic-model")
        assert entry.skipped and "simulated" in entry.detail

    def test_the_umik_search_fallback_follows_the_rig_model(self) -> None:
        """The fallback used to search for a UMIK-2 by fiat, blaming the wrong mic."""
        devices = [device("UMIK1 (1 input)", 3, inputs=1), device("Flex HT", 4, outputs=8)]
        rig = mini_rig(input_device="HDMI Audio", mic_model="umik1")
        backend = stub_with_real_room(rig)
        report = run_smoke(
            backend=StubBackend(devices, inner=backend.inner), rig=rig, check_outputs=False
        )
        entry = next(c for c in report.checks if c.name == "capture-device")
        assert entry.ok and "found by UMIK search" in entry.detail, entry.detail
        assert next(c for c in report.checks if c.name == "mic-model").ok

    def test_missing_playback_output_stops_the_run_with_a_hint(self) -> None:
        devices = [device("UMIK-2", 1, inputs=1)]
        report = run_smoke(backend=StubBackend(devices), rig=mini_rig(), check_outputs=False)
        entry = next(c for c in report.checks if c.name == "playback-device")
        assert not entry.ok and "--output" in entry.hint

    def test_a_kernel_card_that_portaudio_skipped_says_so(self, tmp_path: Path) -> None:
        """ "No such device" and "the kernel has it, PortAudio did not list it" are different faults.

        The second one is the common USB-DAC case - something else owns the card, or its audio
        interface is up and down - and it is invisible to an audio-only probe, so the kernel's own
        card list is the only witness.
        """
        cards = tmp_path / "cards"
        cards.write_text(
            " 0 [PCH            ]: HDA-Intel - HDA Intel PCH\n"
            "                      HDA Intel PCH at 0xdf341000 irq 138\n"
            " 2 [HT             ]: USB-Audio - Flex HT\n"
            "                      BMC Media Solutions Flex HT at usb-0000:00:14.0-1, high speed\n",
            encoding="utf-8",
        )
        devices = [device("UMIK-2", 1, inputs=1), device("HDA Intel PCH HDMI", 0, outputs=2)]
        report = run_smoke(
            backend=StubBackend(devices),
            rig=mini_rig(),
            check_outputs=False,
            asound_cards=cards,
        )
        entry = next(c for c in report.checks if c.name == "playback-device")
        assert not entry.ok
        assert "the kernel bound 'Flex HT'" in entry.detail, entry.detail
        assert "fuser" in entry.hint and "pipewire" in entry.hint.lower(), entry.hint
        assert "the box is on USB" in entry.detail, entry.detail

    def test_a_card_the_kernel_does_not_have_either_stays_a_plain_miss(
        self, tmp_path: Path
    ) -> None:
        """No card in the kernel: do not invent a PipeWire explanation, just say what to pass."""
        cards = tmp_path / "cards"
        cards.write_text(" 0 [PCH ]: HDA-Intel - HDA Intel PCH\n", encoding="utf-8")
        devices = [device("UMIK-2", 1, inputs=1), device("HDA Intel PCH HDMI", 0, outputs=2)]
        report = run_smoke(
            backend=StubBackend(devices),
            rig=mini_rig(),
            check_outputs=False,
            asound_cards=cards,
        )
        entry = next(c for c in report.checks if c.name == "playback-device")
        assert not entry.ok and "--output" in entry.hint and "kernel" not in entry.detail

    def test_kernel_card_names_survive_the_real_file_format(self, tmp_path: Path) -> None:
        """The parser reads the actual two-line-per-card layout, not a tidy version of it."""
        cards = tmp_path / "cards"
        cards.write_text(
            " 0 [PCH            ]: HDA-Intel - HDA Intel PCH\n"
            "                      HDA Intel PCH at 0xdf341000 irq 138\n"
            " 1 [Device         ]: USB-Audio - USB Microphone\n"
            "                      BMIC Media Solutions USB Microphone at usb-..., full speed\n",
            encoding="utf-8",
        )
        assert kernel_card_names(cards) == ["HDA Intel PCH", "USB Microphone"]
        assert kernel_card_names(tmp_path / "absent") == [], "a container must read as no-opinion"

    def test_loud_room_fails_the_noise_floor_check(self) -> None:
        rig = mini_rig()
        backend = stub_with_real_room(rig)
        loud = StubBackend(backend.devices(), inner=backend.inner, noise_dbfs=-40.0)
        report = run_smoke(backend=loud, rig=rig, check_outputs=False)
        entry = next(c for c in report.checks if c.name == "mic-noise-floor")
        assert not entry.ok and "gain staging" in entry.hint

    def test_a_dead_microphone_is_reported_as_one(self) -> None:
        rig = mini_rig()
        backend = stub_with_real_room(rig, fail_record="cannot open the default input")
        report = run_smoke(backend=backend, rig=rig, check_outputs=False)
        entry = next(c for c in report.checks if c.name == "mic-noise-floor")
        assert not entry.ok and "UMIK plugged in" in entry.hint

    def test_stereo_capture_reports_which_capsule_is_live(self) -> None:
        rig = mini_rig(input_channels=2, mic_capsule="right")
        inner = fake_backend_for(rig)
        backend = StubBackend(inner.devices(), inner=inner, record_levels=[-95.0, -35.0])
        report = run_smoke(backend=backend, rig=rig, check_outputs=False)
        entry = next(c for c in report.checks if c.name == "mic-capsule")
        assert entry.ok and not entry.skipped and "capsule is channel 1" in entry.detail

    def test_record_failure_makes_latency_unmeasurable(self) -> None:
        rig = mini_rig()
        backend = stub_with_real_room(rig, fail_play="xrun")
        report = run_smoke(backend=backend, rig=rig, channels=["L"])
        assert next(c for c in report.checks if c.name == "loopback-latency").skipped
        sweep = next(c for c in report.checks if c.name == "sweep[L]")
        assert not sweep.ok and "check the cable" in sweep.hint

    def test_a_hot_output_is_flagged_as_clipping(self) -> None:
        rig = mini_rig()
        inner = fake_backend_for(rig, rooms=rooms_for(rig, spl_offsets={"L": 45.0}))
        backend = StubBackend(inner.devices(), inner=inner)
        report = run_smoke(backend=backend, rig=rig, channels=["L"], level_dbfs=-6.0)
        sweep = next(c for c in report.checks if c.name == "sweep[L]")
        assert not sweep.ok and "clipped" in (sweep.detail + sweep.hint)

    def test_a_muted_output_fails_the_snr_verdict(self) -> None:
        rig = mini_rig()
        inner = fake_backend_for(rig, rooms=rooms_for(rig, dead_channels=["L"]))
        backend = StubBackend(inner.devices(), inner=inner)
        report = run_smoke(backend=backend, rig=rig, channels=["L"])
        sweep = next(c for c in report.checks if c.name == "sweep[L]")
        assert not sweep.ok and "SNR" in sweep.detail and "muted" in sweep.hint

    def test_full_sweep_mode_and_report_shape(self) -> None:
        rig = mini_rig()
        backend = stub_with_real_room(rig)
        report = run_smoke(backend=backend, rig=rig, channels=["SubFront"], quick_sweep=False)
        assert report.ok, report.table()
        assert report.per_output[0]["sweep"].startswith("log_sweep")
        assert report.latency_ms is not None and 0.0 < report.latency_ms < 60.0
        assert json.dumps(report.to_json_dict())
        assert (
            "sub" in report.per_output[0]["sweep"].lower()
            or "10-150" in report.per_output[0]["sweep"]
        )


class TestUsbGotchas:
    def test_an_unverifiable_default_is_a_note_not_a_fault(self) -> None:
        """Nothing could be asked of the backend, so say the rate is unverified - never "wrong".

        A hard failure here is a trap: with a UMIK at 48k and a box at 44.1k, 48000 fails the box,
        44100 fails the mic and every other number fails both, so the rig could never pass and the
        user stops believing the probe.
        """
        rig = mini_rig()
        inner = fake_backend_for(rig)
        devices = [
            device("UMIK-2 (fake)", 1, inputs=1, outputs=0, rate=44_100.0),
            device("Flex HT (fake)", 0, outputs=8),
        ]
        backend = StubBackend(devices, inner=inner)
        report = run_smoke(backend=backend, rig=rig, check_outputs=False)
        entry = next(c for c in report.checks if c.name == "sample-rate")
        assert entry.ok and entry.skipped and "44100" in entry.detail
        assert "unverified" in entry.hint and "fuser" in entry.hint
        assert report.ok, report.table()

    def test_a_busy_pcm_is_reported_as_busy_rather_than_incompatible(self) -> None:
        """PipeWire holding the card is refused at every rate: name the owner, not a fake limit."""
        rig = mini_rig()
        inner = fake_backend_for(rig)
        devices = [
            device("UMIK-2 (fake)", 1, inputs=1, outputs=0),
            device("Flex HT (fake)", 0, outputs=8, rate=44_100.0),
        ]
        busy = RateCheck.unknown(
            "Flex HT (fake) refused 48000 Hz and its own 44100 Hz too, which is a PCM someone "
            "else owns rather than a rate it cannot do"
        )
        backend = StubBackend(devices, inner=inner, rate_support={"Flex HT (fake)": busy})
        report = run_smoke(backend=backend, rig=rig, check_outputs=False)
        entry = next(c for c in report.checks if c.name == "sample-rate")
        assert entry.ok and entry.skipped
        assert "someone else owns" in entry.hint and "44100" in entry.detail
        assert report.ok, report.table()

    def test_two_cards_with_different_defaults_is_not_a_mismatch(self) -> None:
        """UMIK-1 at 48k beside a box left at 44.1k: no rig value satisfies both *defaults*.

        ALSA sets the rate when the stream opens, so disagreeing defaults are a fault only if a
        card refuses the rate the rig asks for - saying otherwise makes a healthy rig unpassable.
        """
        rig = mini_rig(input_device="UMIK1 (fake)", mic_model="umik1")
        inner = fake_backend_for(rig)
        devices = [
            device("UMIK1 (fake)", 1, inputs=1, outputs=0, rate=48_000.0),
            device("Flex HT (fake)", 0, outputs=8, rate=44_100.0),
        ]
        backend = StubBackend(devices, inner=inner, rate_support={"Flex HT (fake)": True})
        report = run_smoke(backend=backend, rig=rig, check_outputs=False)
        entry = next(c for c in report.checks if c.name == "sample-rate")
        assert entry.ok, report.table()
        assert "44100" in entry.detail and "open at 48000" in entry.detail
        assert "plug" in entry.hint
        assert report.ok, report.table()

    def test_a_card_that_refuses_the_rig_rate_is_the_real_fault(self) -> None:
        rig = mini_rig(input_device="UMIK1 (fake)", mic_model="umik1")
        inner = fake_backend_for(rig)
        devices = [
            device("UMIK1 (fake)", 1, inputs=1, outputs=0, rate=48_000.0),
            device("Flex HT (fake)", 0, outputs=8, rate=44_100.0),
        ]
        backend = StubBackend(devices, inner=inner, rate_support={"Flex HT (fake)": False})
        report = run_smoke(backend=backend, rig=rig, check_outputs=False)
        entry = next(c for c in report.checks if c.name == "sample-rate")
        assert not entry.ok and "will not open at 48000 Hz" in entry.detail
        assert "aplay" in entry.hint and not report.ok

    def test_measuring_at_44_1k_is_flagged_as_the_box_rate_not_yours(self) -> None:
        """The rate never touches the SPL calibration, but it does touch the fit and its check.

        A UMIK file is a decibel scale; the skew lives in the fact that the peq fit is designed at
        the box's 48 kHz and read back at the rig's 44.1 kHz.
        """
        rig = mini_rig(samplerate=44_100)
        inner = fake_backend_for(rig)
        devices = [
            device("UMIK-2 (fake)", 1, inputs=1, outputs=0, rate=44_100.0),
            device("Flex HT (fake)", 0, outputs=8, rate=44_100.0),
        ]
        backend = StubBackend(devices, inner=inner)
        report = run_smoke(backend=backend, rig=rig, check_outputs=False)
        entry = next(c for c in report.checks if c.name == "sample-rate")
        assert entry.ok, report.table()
        assert "48000" in entry.hint and "8.8" in entry.hint

    def test_matching_rates_pass(self) -> None:
        rig = mini_rig()
        report = run_smoke(backend=stub_with_real_room(rig), rig=rig, check_outputs=False)
        entry = next(c for c in report.checks if c.name == "sample-rate")
        assert entry.ok and "48000" in entry.detail

    def test_pipewire_plugin_is_flagged_as_a_resampling_risk(self) -> None:
        devices = [
            device("UMIK-2 (PipeWire)", 1, inputs=1, host_api="PipeWire"),
            device("Flex HT", 0, outputs=8, host_api="PulseAudio"),
        ]
        rig = mini_rig()
        report = run_smoke(backend=StubBackend(devices), rig=rig, check_outputs=False)
        entry = next(c for c in report.checks if c.name == "resampling-plugin")
        assert entry.skipped and "PipeWire" in entry.detail and "drifting" in entry.hint


class TestPermissions:
    def test_audio_group_grants_access(self, tmp_path: Path) -> None:
        (tmp_path / "pcmC0D0c").write_text("")
        report = run_smoke(
            backend=stub_with_real_room(mini_rig()),
            rig=mini_rig(),
            check_outputs=False,
            groups={"audio"},
            dev_snd=tmp_path,
        )
        entry = next(c for c in report.checks if c.name == "audio-permissions")
        assert entry.ok and "audio" in entry.detail

    def test_missing_group_is_a_failure_with_the_exact_fix(self, tmp_path: Path) -> None:
        (tmp_path / "pcmC0D0c").write_text("")
        report = run_smoke(
            backend=stub_with_real_room(mini_rig()),
            rig=mini_rig(),
            check_outputs=False,
            groups={"users"},
            dev_snd=tmp_path,
        )
        entry = next(c for c in report.checks if c.name == "audio-permissions")
        assert not entry.ok and "usermod -aG audio" in entry.hint and "udev" in entry.hint
        assert set(AUDIO_GROUPS) >= {"audio"}

    def test_no_sound_nodes_means_nothing_to_check(self, tmp_path: Path) -> None:
        report = run_smoke(
            backend=stub_with_real_room(mini_rig()),
            rig=mini_rig(),
            check_outputs=False,
            groups=set(),
            dev_snd=tmp_path,
        )
        entry = next(c for c in report.checks if c.name == "audio-permissions")
        assert entry.skipped and entry.ok


class TestReportPlumbing:
    def test_check_str_covers_all_three_states(self) -> None:
        assert "[ok  ]" in str(Check(name="a", ok=True, detail="d"))
        assert "[FAIL]" in str(Check(name="a", ok=False, detail="d", hint="do this"))
        assert "[skip]" in str(Check(name="a", ok=True, detail="d", skipped=True))
        assert "-> do this" in str(Check(name="a", ok=False, detail="d", hint="do this"))

    def test_empty_report_is_ok_and_printable(self) -> None:
        report = SmokeReport(backend="none")
        assert report.ok
        assert "smoke (none): 0 ok, 0 skipped, 0 failed" in report.summary()
        assert "status" in report.table()
        assert report.to_json_dict()["checks"] == []

    def test_one_failure_makes_the_report_fail(self) -> None:
        report = SmokeReport(backend="x")
        report.add("a", True, "", skipped=True)
        report.add("b", False, "boom")
        assert not report.ok and "1 failed" in report.summary()


class TestRateSupport:
    """The PortAudio question behind `sample-rate`, tested without PortAudio.

    `rate_support` decides whether a card is called incompatible, so each of its three answers has
    to be earned: yes, no-because-the-rate, and no-because-something-else-owns-the-PCM.
    """

    @staticmethod
    def _backend(answers: dict[float, object]):
        from minirew.audio_io import SoundDeviceBackend

        class FakeSD:
            def _check(self, rate: float) -> bool:
                answer = answers[float(rate)]
                if isinstance(answer, str):
                    raise ValueError(answer)
                return bool(answer)

            def check_input(self, *, samplerate, device, channels):
                return self._check(samplerate)

            def check_output(self, *, samplerate, device, channels):
                return self._check(samplerate)

        backend = SoundDeviceBackend.__new__(SoundDeviceBackend)  # built without PortAudio
        backend._sd = FakeSD()
        return backend

    def test_a_card_that_opens_at_the_rig_rate_is_fine_whatever_it_defaults_to(self) -> None:
        backend = self._backend({48_000: True})
        box = device("Flex HT", 0, outputs=8, rate=44_100.0)
        assert backend.rate_support(48_000, kind="output", device=box).ok is True

    def test_a_card_that_still_takes_its_own_default_is_refusing_the_rate(self) -> None:
        backend = self._backend({48_000: False, 44_100: True})
        box = device("Flex HT", 0, outputs=8, rate=44_100.0)
        assert backend.rate_support(48_000, kind="output", device=box).ok is False

    def test_a_card_that_refuses_everything_is_busy_not_incompatible(self) -> None:
        """PipeWire holding the PCM looks identical to an unsupported rate; do not blame the rate."""
        backend = self._backend({48_000: False, 44_100: False})
        box = device("Flex HT", 0, outputs=8, rate=44_100.0)
        answer = backend.rate_support(48_000, kind="output", device=box)
        assert answer.ok is None and "someone else owns" in answer.reason

    def test_a_portaudio_that_cannot_answer_is_not_a_verdict(self) -> None:
        backend = self._backend({48_000: "Invalid sample rate", 44_100: "Invalid sample rate"})
        box = device("Flex HT", 0, outputs=8, rate=44_100.0)
        answer = backend.rate_support(48_000, kind="output", device=box)
        assert answer.ok is None and "second rate" not in answer.reason

    def test_a_portaudio_without_the_checks_is_not_a_verdict_either(self) -> None:
        from minirew.audio_io import SoundDeviceBackend

        class OldSD:
            pass

        backend = SoundDeviceBackend.__new__(SoundDeviceBackend)
        backend._sd = OldSD()
        assert backend.rate_support(48_000, device=device("Flex HT", 0, outputs=8)).ok is None
