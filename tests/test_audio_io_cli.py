"""Audio backend contract, simulated room and CLI tests (mini-7ys.1, .7 and the smoke flow).

Everything here runs on the fake backend, which is the same code path
``minirew --backend fake`` uses, so the CI run exercises the real CLI.
"""

from __future__ import annotations

import json

import numpy as np
import pytest

from conftest import tone
from minirew.audio_io import (
    Capture,
    FakeBackend,
    PathSpec,
    SimulatedRoom,
    detect_active_capsule,
    find_umik,
    get_backend,
    path_gain_db,
    resolve_device,
    select_capsule,
)
from minirew.cli import main
from minirew.errors import BackendError, DeviceNotFoundError, MinirewError
from minirew.fake import fake_backend_for
from minirew.rig import Rig, reference_rig
from minirew.util import rms

SR = 48_000


def room(**overrides) -> SimulatedRoom:
    """A one-output room on capture channel 0, 64 samples of card latency."""
    kwargs = {"samplerate": SR, "noise_floor_dbfs": -90.0, "capture_latency_samples": 64}
    kwargs.update(overrides)
    return SimulatedRoom({(0, 0): PathSpec(delay_samples=200, gain_db=-12.0, rt60_s=0.2)}, **kwargs)


class TestCapsuleSelection:
    def test_left_capsule_only_fills_the_left_channel(self) -> None:
        backend = FakeBackend(room(), input_channels=2)
        playback = np.zeros((2048, 1))
        playback[:, 0] = tone(1_000.0, 2048 / SR, SR, level_dbfs=-20.0)
        capture = backend.play_capture(playback, samplerate=SR, input_channels=2)
        assert capture.data.shape[1] == 2
        assert rms(capture.capsule("left")) > 0.01
        assert rms(capture.channel(1)) < 1e-4
        assert select_capsule(2, "left") == 0
        assert detect_active_capsule(capture) == 0

    def test_right_capsule_is_a_real_second_input_not_a_copy(self) -> None:
        """A UMIK-2 with the right capsule live drives the reference channel low."""
        right_room = SimulatedRoom(
            {(0, 1): PathSpec(delay_samples=200, gain_db=-12.0)},
            samplerate=SR,
            noise_floor_dbfs=-95.0,
            capture_latency_samples=64,
        )
        backend = FakeBackend(right_room, input_channels=2)
        playback = np.zeros((2048, 1))
        playback[:, 0] = tone(1_000.0, 2048 / SR, SR, level_dbfs=-20.0)
        capture = backend.play_capture(playback, samplerate=SR, input_channels=2)
        assert rms(capture.capsule("right")) > 0.01
        assert rms(capture.channel(0)) < 1e-4
        assert detect_active_capsule(capture) == 1
        assert select_capsule(2, "right") == 1

    def test_both_capsules_active_measures_the_mono_sum(self) -> None:
        both = SimulatedRoom(
            {
                (0, 0): PathSpec(delay_samples=200, gain_db=-12.0),
                (0, 1): PathSpec(delay_samples=200, gain_db=-12.0),
            },
            samplerate=SR,
            noise_floor_dbfs=-95.0,
        )
        capture = FakeBackend(both, input_channels=2).play_capture(
            tone(1_000.0, 2048 / SR, SR, level_dbfs=-20.0)[:, None], samplerate=SR, input_channels=2
        )
        assert rms(capture.channel(0)) == pytest.approx(rms(capture.channel(1)), rel=0.05)
        # "mean" is the power sum of the pair, i.e. 3 dB below a single capsule.
        assert rms(capture.capsule("mean")) == pytest.approx(
            rms(capture.channel(0)) / np.sqrt(2.0), rel=0.05
        )
        with pytest.raises(BackendError):
            select_capsule(2, "centre")

    def test_a_mono_device_refuses_a_capsule_it_does_not_have(self) -> None:
        capture = FakeBackend(room(), input_channels=1).play_capture(
            tone(1_000.0, 2048 / SR, SR, level_dbfs=-20.0)[:, None], samplerate=SR, input_channels=1
        )
        assert capture.data.shape[1] == 1
        assert rms(capture.capsule("left")) > 0.01
        with pytest.raises(BackendError):
            capture.capsule("right")  # the rig file cannot ask for a capsule that is not there
        with pytest.raises(BackendError):
            select_capsule(0, "left")


class TestBackendContract:
    def test_play_capture_shape_and_metadata(self, small_rig) -> None:
        backend = fake_backend_for(small_rig)
        capture = backend.play_capture(
            np.zeros((2048, small_rig.output_channel_count()), dtype=np.float32),
            samplerate=SR,
            output="Flex HT",
            input="UMIK-2",
            input_channels=1,
            tail_s=0.1,
            context={"channel": "L"},
        )
        assert capture.data.ndim == 2 and capture.data.shape[1] == 1
        assert capture.data.shape[0] > 2048  # tail + latency included
        assert capture.samplerate == SR
        assert capture.backend == "fake"
        assert capture.context["channel"] == "L"
        assert capture.duration_s > 0
        assert capture.playback_samples == 2048
        assert capture.latency_samples == 512
        assert json.dumps(capture.to_json_dict())
        assert "capture" in capture.summary().lower() or "ch" in capture.summary()

    def test_per_request_parameters_are_honoured(self, small_rig) -> None:
        """The contract passes device/layout per call, so one backend serves every job."""
        backend = fake_backend_for(small_rig, capture_latency_samples=256)
        playback = np.zeros((1024, small_rig.output_channel_count()), dtype=np.float32)
        playback[:, 0] = tone(1_000.0, 1024 / SR, SR, level_dbfs=-20.0)
        mono = backend.play_capture(playback, samplerate=SR, input_channels=1, tail_s=0.05)
        stereo = backend.play_capture(playback, samplerate=SR, input_channels=2, tail_s=0.4)
        assert mono.data.shape[1] == 1 and stereo.data.shape[1] == 2
        assert stereo.samples > mono.samples

    def test_overload_and_xrun_are_reported_on_the_capture(self) -> None:
        capture = FakeBackend(room(), input_channels=1).play_capture(
            np.full((2048, 1), 4.0, dtype=np.float32), samplerate=SR
        )
        assert capture.overload  # the interface would have clipped
        assert capture.xruns == 0
        quiet = FakeBackend(room()).play_capture(
            np.full((2048, 1), 0.01, dtype=np.float32), samplerate=SR
        )
        assert not quiet.overload

    def test_capture_helpers(self) -> None:
        backend = FakeBackend(room())
        sweep = np.concatenate([np.zeros(SR // 2), tone(25.0, 0.5, SR, level_dbfs=-20.0)])
        capture = backend.play_capture(sweep[:, None], samplerate=SR)
        from minirew.spl import noise_floor_dbfs

        plain = noise_floor_dbfs(capture.channel(0)[: SR // 4], SR)
        weighted = noise_floor_dbfs(capture.channel(0)[: SR // 4], SR, weighting="c")
        assert plain == pytest.approx(-90.0, abs=2.0)
        assert weighted < plain - 1.0, "the floor must go through the same weighting as the reading"
        assert len(capture.peak_dbfs()) == capture.data.shape[1]
        assert capture.cropped_to_playback().size >= sweep.size
        assert Capture(data=np.zeros((100, 2)), samplerate=SR).to_json_dict()["channels"] == 2

    def test_backend_lookup_and_missing_room(self) -> None:
        assert isinstance(get_backend("fake"), FakeBackend)
        with pytest.raises(MinirewError):
            get_backend("sndio")
        with pytest.raises(MinirewError):
            get_backend("fake").play_capture(np.zeros((10, 1)), samplerate=SR)

    def test_path_gain_is_inverse_square(self) -> None:
        assert path_gain_db(2.0) - path_gain_db(1.0) == pytest.approx(-6.02, abs=0.02)
        assert path_gain_db(0.5) - path_gain_db(1.0) == pytest.approx(6.02, abs=0.02)


class TestDeviceDiscovery:
    def test_fake_devices_look_like_the_real_rig(self) -> None:
        devices = fake_backend_for(reference_rig()).devices()
        assert any("UMIK-2" in d.name and d.max_input_channels for d in devices)
        assert any("Flex HT" in d.name and d.max_output_channels >= 7 for d in devices)
        umik = find_umik(devices)
        assert umik.max_input_channels >= 1 and umik.default_samplerate == SR
        with pytest.raises(DeviceNotFoundError):
            find_umik([d for d in devices if "UMIK-2" not in d.name])

    def test_resolution_by_name_index_and_case(self) -> None:
        devices = fake_backend_for(reference_rig()).devices()
        out = resolve_device(devices, "Flex HT", kind="output")
        assert out.max_output_channels >= 7
        assert resolve_device(devices, out.index, kind="output").index == out.index
        assert resolve_device(devices, "  FLEX ht ", kind="output").index == out.index
        assert resolve_device(devices, None, kind="input").name.startswith("UMIK")
        with pytest.raises(DeviceNotFoundError):
            resolve_device(devices, "SoundBlaster", kind="input")
        with pytest.raises(DeviceNotFoundError):
            resolve_device(devices, out.index, kind="input")


class TestCLI:
    def test_rig_and_devices(self, capsys, tmp_path) -> None:
        assert main(["rig"]) == 0
        assert "L" in capsys.readouterr().out
        path = tmp_path / "rig.toml"
        assert main(["rig", "--out", str(path)]) == 0
        assert path.exists() and "flex ht" in path.read_text().lower()
        assert Rig.load(path).channel_names[0] == "L"
        capsys.readouterr()
        assert main(["--json", "devices"]) == 0
        payload = json.loads(capsys.readouterr().out)
        assert any(
            "UMIK-2" in d["name"] and d["inputs"] >= 1 and d["umik"] == "umik2" for d in payload
        )
        assert any("Flex HT" in d["name"] and d["outputs"] >= 7 for d in payload)

    def test_measure_summary_trims_merge(self, capsys, tmp_path) -> None:
        rig = reference_rig()
        rig.positions = rig.positions[:1]
        for channel in rig.channels:
            channel.enabled = channel.name in {"L", "C"}
        rig_path = tmp_path / "rig.toml"
        rig.save(rig_path)
        run_dir = tmp_path / "runs"
        assert (
            main(["measure", "--rig", str(rig_path), "--root", str(run_dir), "--run-id", "cli"])
            == 0
        )
        out = capsys.readouterr().out
        assert "L" in out and "mlp" in out

        assert main(["summary", "--root", str(run_dir), "--run-id", "cli"]) == 0
        assert "mlp" in capsys.readouterr().out

        assert main(["trims", "--root", str(run_dir), "--run-id", "cli"]) == 0
        assert "trim" in capsys.readouterr().out.lower()

        assert (
            main(
                ["--json", "merge", "--root", str(run_dir), "--run-id", "cli", "--smoothing", "1/6"]
            )
            == 0
        )
        payload = json.loads(capsys.readouterr().out)
        assert {row["channel"] for row in payload} >= {"L", "C"}
        assert "TF" in payload[0]["transfer"]

    def test_measure_dry_run_lists_the_plan(self, capsys, tmp_path) -> None:
        rig = reference_rig()
        rig_path = tmp_path / "rig.toml"
        rig.save(rig_path)
        assert (
            main(
                [
                    "measure",
                    "--rig",
                    str(rig_path),
                    "--root",
                    str(tmp_path / "r"),
                    "--run-id",
                    "plan",
                    "--dry-run",
                ]
            )
            == 0
        )
        out = capsys.readouterr().out
        assert "mlp" in out and "SubFront" in out and "sweep" in out.lower()

    def test_identify_confirm_and_write(self, capsys, tmp_path) -> None:
        rig_path = tmp_path / "rig.toml"
        main(["rig", "--out", str(rig_path)])
        capsys.readouterr()
        assert main(["identify", "--rig", str(rig_path)]) == 0
        text = capsys.readouterr().out
        assert "speaker" in text and "confidence" in text

        assert main(["identify", "--rig", str(rig_path), "--apply"]) == 0
        assert "confirmed" in capsys.readouterr().out

        out_rig = tmp_path / "fixed.toml"
        c_output = reference_rig().channel("C").output
        assert (
            main(
                [
                    "identify",
                    "--rig",
                    str(rig_path),
                    "--confirm",
                    f"{c_output}=L",
                    "--apply",
                    "--write-rig",
                    str(out_rig),
                ]
            )
            == 0
        )
        capsys.readouterr()
        written = Rig.load(out_rig)
        assert written.channel("C").output < written.channel("L").output

    def test_smoke_self_test(self, capsys) -> None:
        assert main(["smoke", "--self-test"]) == 0
        out = capsys.readouterr().out
        assert "PASS" in out
        for word in ("device", "noise", "latency", "sweep"):
            assert word in out.lower(), word

    def test_bad_arguments_are_clean_errors(self, capsys, tmp_path) -> None:
        assert main(["measure", "--rig", str(tmp_path / "nope.toml")]) != 0
        assert "nope.toml" in capsys.readouterr().err
        assert main(["summary", "--root", str(tmp_path / "nowhere"), "--run-id", "ghost"]) != 0
        assert "error" in capsys.readouterr().err.lower()

    def test_version_and_help(self, capsys) -> None:
        assert main(["version"]) == 0
        assert "minirew" in capsys.readouterr().out.lower()
        with pytest.raises(SystemExit) as exit_info:
            main(["--help"])
        assert exit_info.value.code == 0
