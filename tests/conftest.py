"""Shared fixtures: a reference rig, a simulated world around it, and small fast sweeps.

Everything in the suite runs without hardware.  The ``sim_backend`` fixture is the same
one ``minirew --backend fake`` builds, so the tests exercise the same code path the CLI
does - including the level calibration, which is what makes the SPL assertions possible.

The scaffold fixtures at the bottom (``FakeAudioBackend``, ``fake_audio_backend``,
``loopback_backend``, ``reference_config``, ``temp_workspace``) are what later tickets
should reach for: a deterministic synthetic loopback with an exactly-known round-trip
delay, the default operator config, and a scratch directory.
"""

from __future__ import annotations

import math
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from minirew.audio_io import FakeBackend
from minirew.config import AppConfig
from minirew.fake import fake_backend_for
from minirew.rig import Rig, reference_positions, reference_rig
from minirew.signals import SweepSpec, make_log_sweep, sweep_start_index
from minirew.util import SOUND_SPEED_M_S, seconds_to_samples


@pytest.fixture(scope="session")
def rig() -> Rig:
    return reference_rig()


@pytest.fixture(scope="session")
def small_rig() -> Rig:
    """A 3-channel rig with short sweeps, for tests that do not need the full 5.2."""
    rig = reference_rig(positions=reference_positions()[:1])
    object.__setattr__(rig, "ir_length_s", 0.2)
    spec = SweepSpec(
        fstart=200.0, fend=8_000.0, duration_s=1.0, level_dbfs=-18.0, trailing_silence_s=0.2
    )
    rig.default_sweep = spec
    for channel in rig.channels:
        if channel.name in {"L", "C", "SubFront"}:
            continue
        object.__setattr__(channel, "enabled", False)
    return rig


@pytest.fixture(scope="session")
def sim_backend(small_rig):
    return fake_backend_for(small_rig)


@pytest.fixture(scope="session")
def sim_backend_full(rig):
    return fake_backend_for(rig)


@pytest.fixture
def rng() -> np.random.Generator:
    return np.random.default_rng(20240607)


# ---------------------------------------------------------------------------------
# Scaffold fixtures (ticket mini-me4.1)
#
# The contract every later ticket builds on: a hardware-free backend whose timing is
# known to the sample, plus the default operator config.
# ---------------------------------------------------------------------------------


@pytest.fixture(scope="session")
def FakeAudioBackend() -> type[FakeBackend]:
    """The fake backend class, for tests that want to build their own world.

    ``minirew.audio_io.FakeBackend`` is the ``AudioBackend`` implementation the whole
    suite runs on: seeded rooms built from a :class:`~minirew.rig.Rig`, no PortAudio,
    no devices, no permissions.
    """
    return FakeBackend


@pytest.fixture(scope="session")
def loopback_rig() -> Rig:
    """One mic position, stereo capture, electrical loopback on output 1.

    The loopback path has *no* flight time and no reverb, only the card's own round
    trip and a fixed -6 dB, which is exactly what a timing assertion wants.
    """
    return reference_rig(
        positions=reference_positions()[:1],
        reference_output=1,
        reference_input_channel=2,
        input_channels=2,
        ir_length_s=0.1,
    )


@pytest.fixture
def fake_audio_backend(loopback_rig: Rig) -> Iterator[FakeBackend]:
    """A fresh deterministic synthetic-loopback backend (seed 0, bit-identical runs).

    ``play_impulse(backend)`` on ``output=1`` then produces:

    * capture channel 1: the room copy, delayed by the card latency *plus* the
      geometry flight time of that speaker,
    * capture channel 2: the electrical loopback, delayed by the card latency alone.
    """
    backend = fake_backend_for(loopback_rig, seed=0)
    yield backend
    backend.close()  # drops the call log; the rooms are seeded, so nothing is lost


@pytest.fixture(scope="session")
def reference_config() -> AppConfig:
    """The built-in operator config (5 satellites + 2 subs, fake backend, house curve)."""
    return AppConfig.default()


@pytest.fixture
def temp_workspace(tmp_path: Path) -> Path:
    """Empty scratch directory (runs, config files, exports)."""
    workspace = tmp_path / "work"
    workspace.mkdir()
    return workspace


def play_impulse(
    backend: FakeBackend,
    *,
    output: int = 1,
    at_sample: int = 0,
    value: float = 1.0,
    samples: int = 4096,
) -> Any:
    """Play a single sample impulse on the 1-based ``output`` and capture the loopback."""
    playback = np.zeros((samples, int(backend.output_channels)))
    playback[at_sample, int(output) - 1] = value
    return backend.play_capture(playback, samplerate=backend.samplerate, input_channels=2)


def tone(
    freq: float,
    duration_s: float,
    samplerate: int,
    *,
    level_dbfs: float = -20.0,
    phase: float = 0.0,
) -> np.ndarray:
    """A pure sine, peak-normalised to ``level_dbfs``."""
    n = seconds_to_samples(duration_s, samplerate)
    t = np.arange(n) / samplerate
    return db_to_arr(freq, t, level_dbfs, phase)


def db_to_arr(freq: float, t: np.ndarray, level_dbfs: float, phase: float = 0.0) -> np.ndarray:
    return 10.0 ** (level_dbfs / 20.0) * np.sin(2 * math.pi * freq * t + phase)


def delay_samples_for(distance_m: float, samplerate: int) -> float:
    return distance_m / SOUND_SPEED_M_S * samplerate


def make_capture(
    rig: Rig, channel_name: str, *, extra_delay_samples: float = 0.0, level_offset_db: float = 0.0
) -> tuple[np.ndarray, np.ndarray, int]:
    """An exactly-known (capture, sweep, sweep_start) triple for delay tests."""
    channel = rig.channel(channel_name)
    spec = rig.sweep_for(channel)
    sweep = make_log_sweep(spec, rig.samplerate)
    lead = sweep_start_index(spec, rig.samplerate)
    distance = rig.position(rig.positions[0].name).distance_to(
        channel.position_m or (0.0, 0.0, 0.0)
    )
    delay = delay_samples_for(distance, rig.samplerate) + extra_delay_samples
    gain = 10.0 ** (level_offset_db / 20.0)
    start = int(round(lead + delay))
    capture = np.zeros(start + sweep.size + rig.samplerate // 2)
    end = min(capture.size, start + sweep.size - lead)
    capture[start:end] = sweep[lead : lead + (end - start)] * gain
    return capture, sweep, lead


__all__ = [
    "db_to_arr",
    "delay_samples_for",
    "make_capture",
    "play_impulse",
    "tone",
]
