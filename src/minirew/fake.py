"""A reproducible fake world, so every part of minirew runs in CI.

``fake_backend_for(rig)`` builds a :class:`~minirew.audio_io.FakeBackend` whose rooms
are derived from a real :class:`~minirew.rig.Rig`: one image-source room per mic
position, one path per enabled channel, delays and gains taken from the rig geometry,
and each output band-limited to the channel's band so a sub output really cannot
reproduce 20 kHz.  That is enough for the acquisition, calibration, SPL, merge, delay
and identification code to be tested end to end - including the failure paths (clipped
capture, dead output, swapped wiring).

Everything is seeded, so two runs on the same rig agree to the bit, which lets a smoke
test assert on measured numbers instead of only on "it did not crash".

The unit convention matters for the level tests: captures are in full-scale float
samples, and the room converts a desired SPL into a path gain through
``full_scale_pa_rms`` - so ``-20 dBFS`` out of the rig file really does produce the
rig file's target SPL in the simulation.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

import numpy as np

from .audio_io import FAKE_FULL_SCALE_PA_RMS, FakeBackend, PathSpec, SimulatedRoom, get_backend
from .calibration import weighting_curve_db
from .util import SOUND_SPEED_M_S, lin_to_db

if TYPE_CHECKING:
    from .rig import ChannelSpec, MicPosition, Rig

#: Latency the fake sound card reports, in samples (512 at 48k = 10.67 ms, USB-ish).
DEFAULT_CAPTURE_LATENCY_SAMPLES = 512
#: Reverberation time of the simulated rooms.  Short, like a treated listening room.
DEFAULT_RT60_S = 0.35
#: Energy of the simulated tail relative to the direct arrival.
DEFAULT_TAIL_DB = -20.0
#: Electrical loopback loss, dB, when the rig declares ``reference_output``.
LOOPBACK_GAIN_DB = -6.0


def mean_weighting_db(band_hz: tuple[float, float], weighting: str = "c") -> float:
    """Level a weighting network applies to a sweep covering ``band_hz``.

    A log sweep puts equal energy in every octave, so the network's effect on its level
    is the curve averaged over the band in log frequency.  C-weighting takes ~1 dB off a
    100 Hz - 20 kHz satellite sweep and ~2 dB off a 10 - 150 Hz sub sweep, which is why
    an uncorrected simulation reads low against the rig's SPL targets.
    """
    low, high = float(min(band_hz)), float(max(band_hz))
    if weighting in ("z", "", None) or high <= low:
        return 0.0
    freqs = np.geomspace(max(low, 1e-3), high, 256)
    return float(np.mean(weighting_curve_db(weighting, freqs)))


def path_for(
    rig: Rig,
    channel: ChannelSpec,
    position: MicPosition,
    *,
    rt60_s: float = DEFAULT_RT60_S,
    tail_db: float = DEFAULT_TAIL_DB,
    spl_offset_db: float = 0.0,
    weighting: str | None = None,
) -> PathSpec:
    """Direct path implied by the rig geometry for one (channel, position) pair.

    Distance sets the delay; the channel's SPL target and play level set the gain, so a
    deconvolution of the fake world must return the rig geometry back.  The gain is
    pre-compensated for the rig's SPL weighting network, i.e. the world behaves like a
    rig whose levels have already been trimmed until the *meter* read the target - which
    is what an operator actually does.  ``spl_offset_db`` is how tests make one output
    deliberately louder/quieter than its target.
    """
    sr = rig.samplerate
    distance = (
        1.0 if channel.position_m is None else max(position.distance_to(channel.position_m), 0.05)
    )
    delay_samples = distance / SOUND_SPEED_M_S * sr
    # Capture samples are full-scale relative; SPL is relative to 20 uPa, and
    # ``full_scale_pa_rms`` says how many pascals a 0 dBFS sine is worth.
    network_db = mean_weighting_db(channel.band_hz, weighting or rig.spl_weighting)
    target_pa = 2e-5 * 10.0 ** ((channel.spl_target_db + spl_offset_db - network_db) / 20.0)
    peak_fs = target_pa * math.sqrt(2.0) / FAKE_FULL_SCALE_PA_RMS
    play_dbfs = rig.sweep_for(channel).level_dbfs
    return PathSpec(
        delay_samples=delay_samples,
        gain_db=lin_to_db(peak_fs) - play_dbfs,
        rt60_s=rt60_s,
        tail_db=tail_db,
    )


def rooms_for(
    rig: Rig,
    *,
    rt60_s: float = DEFAULT_RT60_S,
    capture_latency_samples: int = DEFAULT_CAPTURE_LATENCY_SAMPLES,
    seed: int = 0,
    spl_offsets: dict[str, float] | None = None,
    dead_channels: Iterable[str] = (),
    swap_channels: tuple[str, str] | None = None,
    noise_floor_dbfs: float = -92.0,
) -> dict[str, SimulatedRoom]:
    """One :class:`SimulatedRoom` per mic position, keyed by position name.

    ``dead_channels`` drops those paths (an output muted at the amp or a dead cable),
    ``swap_channels`` exchanges two channels' paths (wiring the rig file does not know
    about).  Both are how the tests produce realistic failures.
    """
    offsets = dict(spl_offsets or {})
    dead = set(dead_channels)
    bands: dict[int, tuple[float, float] | None] = {
        channel.output_index: channel.band_hz for channel in rig.channels
    }
    # Which capture channel the microphone actually drives.  A stereo UMIK-2 with one
    # capsule live leaves the other input alone, and capsule detection relies on that.
    from .audio_io import select_capsule

    mic_index = select_capsule(max(1, int(rig.input_channels)), rig.mic_capsule)
    mic_index = max(0, min(mic_index, max(1, int(rig.input_channels)) - 1))
    rooms: dict[str, SimulatedRoom] = {}
    for index, position in enumerate(rig.positions):
        channel_paths: dict[str, PathSpec] = {}
        for channel in rig.channels:
            if channel.name in dead:
                continue
            channel_paths[channel.name] = path_for(
                rig,
                channel,
                position,
                rt60_s=rt60_s,
                spl_offset_db=float(offsets.get(channel.name, 0.0)),
            )
        if swap_channels:
            left, right = swap_channels
            if left in channel_paths and right in channel_paths:
                channel_paths[left], channel_paths[right] = (
                    channel_paths[right],
                    channel_paths[left],
                )
        room_paths: dict[tuple[int, int], PathSpec] = {
            (channel.output_index, mic_index): channel_paths[channel.name]
            for channel in rig.channels
            if channel.name in channel_paths
        }
        reference_input = rig.reference_input_channel
        if reference_input is not None and rig.reference_output is not None:
            # An electrical loopback: no flight time, just the card's own round trip.
            room_paths[(int(rig.reference_output) - 1, int(reference_input) - 1)] = PathSpec(
                delay_samples=0.0, gain_db=LOOPBACK_GAIN_DB, rt60_s=0.0
            )
        rooms[position.name] = SimulatedRoom(
            room_paths,
            samplerate=rig.samplerate,
            noise_floor_dbfs=noise_floor_dbfs,
            capture_latency_samples=capture_latency_samples,
            seed=seed + index,
            name=f"{rig.name}:{position.name}",
            output_bands=bands,
        )
    return rooms


def backend_for(backend: Any, rig: Rig, **kwargs: Any) -> Any:
    """Resolve a backend name (or pass an instance through) against ``rig``.

    ``"fake"`` never means "an empty FakeBackend": callers get a world built from the
    rig, which is what makes ``--backend fake`` useful instead of fatal.
    """
    if isinstance(backend, str) and backend == "fake":
        return fake_backend_for(rig, **kwargs)
    return backend if not isinstance(backend, str) else get_backend(backend)


def fake_backend_for(
    rig: Rig,
    *,
    capture_latency_samples: int = DEFAULT_CAPTURE_LATENCY_SAMPLES,
    seed: int = 0,
    rooms: dict[str, SimulatedRoom] | None = None,
    output_channels: int | None = None,
    **room_kwargs: Any,
) -> FakeBackend:
    """Build the fake backend for ``rig`` (see :func:`rooms_for` for the fault knobs)."""
    if rooms is None:
        rooms = rooms_for(
            rig, capture_latency_samples=capture_latency_samples, seed=seed, **room_kwargs
        )
    return FakeBackend(
        rooms,
        samplerate=rig.samplerate,
        input_channels=max(1, rig.input_channels),
        output_channels=output_channels or rig.output_channel_count(),
        capture_latency_samples=capture_latency_samples,
    )


__all__ = [
    "DEFAULT_CAPTURE_LATENCY_SAMPLES",
    "DEFAULT_RT60_S",
    "DEFAULT_TAIL_DB",
    "LOOPBACK_GAIN_DB",
    "backend_for",
    "fake_backend_for",
    "mean_weighting_db",
    "path_for",
    "rooms_for",
]
