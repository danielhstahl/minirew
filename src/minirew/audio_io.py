"""Audio I/O: ALSA/PortAudio through sounddevice, plus a fake backend for tests.

Two implementations of one small protocol (:class:`AudioBackend`):

``SoundDeviceBackend``
    Real ALSA/PortAudio I/O through ``sounddevice``.  Playback and capture run on
    one full-duplex callback stream so the two clocks cannot drift apart, which is
    what makes a swept-sine deconvolution valid.  UMIK-2 specifics live here: the
    mic is *stereo*, the calibrated capsule is selected by name (left/right/mean),
    and the second capsule is a convenient electrical-free way to carry a loopback
    reference.  ``sounddevice`` (or its PortAudio library) may be missing - every
    entry point then raises :class:`BackendError` with the package name to install.

``FakeBackend``
    A deterministic acoustic simulator: per (output, mic) path a delay + gain +
    optional reverb tail, plus a mic noise floor and a device latency.  It is the
    backend CI runs the whole pipeline through - sweeps, alignment, deconvolution,
    SPL and trim solving all behave exactly as on hardware, and a room built by
    :func:`minirew.fake.fake_backend_for` reproduces the rig geometry, so recovered
    delays can be checked against ground truth.

Both return a :class:`Capture` so the rest of the code never learns which backend
it talked to.
"""

from __future__ import annotations

import contextlib
import math
import re
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

import numpy as np
from scipy.fft import irfft, rfft
from scipy.signal import fftconvolve

from .errors import BackendError, CaptureError, DeviceNotFoundError
from .impulse import DelayEstimate, estimate_delay
from .util import (
    Duration,
    db_to_lin,
    fft_len,
    lin_to_db,
    pascals_to_spl_db,
    rms,
    seconds_to_samples,
)

#: Acoustic level that the simulated A/d calls 0 dBFS, in pascals RMS.
#: Equal to a UMIK-2 at 0 dB analog gain with a nominal -33 dBV/Pa sensitivity,
#: which keeps fake SPL numbers in the same range as the real mic.
FAKE_FULL_SCALE_PA_RMS = 5.6234
#: SPL (dB) a simulated loudspeaker produces at 1 m when driven with a full-scale sine.
FAKE_SPEAKER_SPL_AT_1M_PER_FS = 110.0

_UMIK_RE = re.compile(r"umik[\s-]?(\d)", re.IGNORECASE)


# ---------------------------------------------------------------------------------
# Devices
# ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class RateCheck:
    """Answer to "can this card be opened at the rig's sample rate?".

    ``ok`` is True, False, or ``None`` when there is no honest answer; ``reason`` says why, so nobody
    is ever told their hardware is incompatible when it is merely busy.
    """

    ok: bool | None
    reason: str = ""

    @classmethod
    def yes(cls) -> RateCheck:
        return cls(True)

    @classmethod
    def no(cls) -> RateCheck:
        return cls(False)

    @classmethod
    def unknown(cls, reason: str) -> RateCheck:
        return cls(None, reason)


@dataclass(frozen=True)
class DeviceInfo:
    """A capture/playback device as minirew sees it."""

    name: str
    index: int
    max_input_channels: int = 0
    max_output_channels: int = 0
    host_api: str = ""
    default_samplerate: float = 48_000.0

    @property
    def is_capture(self) -> bool:
        return self.max_input_channels > 0

    @property
    def is_playback(self) -> bool:
        return self.max_output_channels > 0

    @property
    def umik_model(self) -> str | None:
        match = _UMIK_RE.search(self.name)
        return f"umik{match.group(1)}" if match else None

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "index": self.index,
            "inputs": self.max_input_channels,
            "outputs": self.max_output_channels,
            "host_api": self.host_api,
            "default_samplerate": self.default_samplerate,
            "umik": self.umik_model,
        }


DeviceSpec = str | int | None


def resolve_device(devices: Sequence[DeviceInfo], spec: DeviceSpec, *, kind: str) -> DeviceInfo:
    """Find a device by index or (case-insensitive) name fragment.

    ``kind`` is ``'input'``, ``'output'`` or ``'duplex'``.  An unqualified
    ``None`` falls back to the host's default device of that kind.
    """
    if kind not in ("input", "output", "duplex"):
        raise ValueError(f"unknown kind {kind!r}")
    wanted = {"input": "is_capture", "output": "is_playback", "duplex": None}[kind]
    candidates = [d for d in devices if wanted is None or getattr(d, wanted)]
    if spec is None:
        if not candidates:
            raise DeviceNotFoundError(f"no {kind} devices available")
        return candidates[0]
    if isinstance(spec, int) or (isinstance(spec, str) and spec.isdigit()):
        index = int(spec)
        for device in candidates:
            if device.index == index:
                return device
        raise DeviceNotFoundError(
            f"no {kind} device with index {index}; known: "
            + ", ".join(f"{d.index}:{d.name}" for d in candidates)
        )
    needle = str(spec).strip().lower()
    if not needle:
        raise DeviceNotFoundError(f"empty {kind} device name")
    matches = [d for d in candidates if needle in d.name.lower()]
    if not matches:
        # Allow a numeric model fragment, e.g. "UMIK-2" matching "UMIK-2 (2 input)".
        digits = re.findall(r"\d+", needle)
        if digits:
            matches = [d for d in candidates if all(str(int(g)) in d.name.lower() for g in digits)]
    if not matches:
        raise DeviceNotFoundError(
            f"no {kind} device matching {spec!r}; known: " + ", ".join(d.name for d in candidates)
        )
    return matches[0]


def find_umik(devices: Sequence[DeviceInfo], *, model: str | None = "2") -> DeviceInfo:
    """Locate a Behringer UMIK USB microphone (``model='2'`` for UMIK-2, ``None`` for any)."""
    want = None if model is None else str(model).lstrip("-1") if str(model) != "1" else "1"
    for device in devices:
        found = device.umik_model
        if found and (want is None or found == f"umik{want}"):
            return device
    known = ", ".join(f"{d.name} ({d.max_input_channels} in)" for d in devices if d.is_capture)
    raise DeviceNotFoundError(
        f"no UMIK-{want or '?'} capture device found; capture devices: {known or 'none'}"
    )


def select_capsule(
    input_channels: int, capsule: str = "left", *, reference_channel: int | None = None
) -> int:
    """Which capture channel holds the measurement capsule.

    The UMIK-1 is mono, so this is trivially 0 unless a loopback reference is wired
    to channel 1.  On the stereo UMIK-2 the operator picks the capsule; ``'mean'``
    sums them (only useful for level metering, never for a transfer function, the
    two capsules are 2 cm apart and the sum comb-filters).
    """
    capsule = str(capsule).lower()
    if input_channels < 1:
        raise BackendError("input_channels must be >= 1")
    if capsule in ("left", "first", "0"):
        mic = 0
    elif capsule in ("right", "second", "1"):
        if input_channels < 2:
            raise BackendError(
                f"capsule 'right' needs a 2-channel capture device, got {input_channels}"
            )
        mic = 1
    elif capsule == "mean":
        mic = -1  # caller sums
    else:
        raise BackendError(f"unknown mic capsule {capsule!r} (expected left/right/first/mean)")
    if reference_channel is not None and mic == reference_channel:
        raise BackendError("the reference channel and the measurement capsule are the same channel")
    return mic


def detect_active_capsule(capture: Capture, *, threshold_dbfs: float = -70.0) -> int:
    """Which input channel actually carries sound (highest RMS above the floor).

    Used by the hardware smoke test: clap once, and whichever capsule jumps is the
    one the calibration file describes.
    """
    levels = [
        float(lin_to_db(max(float(rms(capture.channel(i))), 1e-12)))
        for i in range(capture.channels)
    ]
    best = int(np.argmax(levels))
    if levels[best] < threshold_dbfs:
        raise CaptureError(f"no capture channel above {threshold_dbfs:.0f} dBFS; is the mic live?")
    return best


# ---------------------------------------------------------------------------------
# Captures
# ---------------------------------------------------------------------------------


@dataclass
class Capture:
    """Recorded samples plus everything needed to interpret them."""

    data: np.ndarray
    samplerate: int
    playback_samples: int = 0
    latency_samples: int = 0
    backend: str = ""
    input_device: str = ""
    output_device: str = ""
    overload: bool = False
    xruns: int = 0
    elapsed_s: float = 0.0
    context: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.data = np.asarray(self.data, dtype=float)
        if self.data.ndim == 1:
            self.data = self.data[:, None]

    @property
    def samples(self) -> int:
        return int(self.data.shape[0])

    @property
    def channels(self) -> int:
        return int(self.data.shape[1])

    @property
    def duration_s(self) -> float:
        return self.samples / float(self.samplerate)

    def channel(self, index: int) -> np.ndarray:
        if index < 0 or index >= self.channels:
            raise CaptureError(f"capture has {self.channels} channel(s), asked for {index}")
        return self.data[:, index]

    def capsule(self, capsule: str = "left") -> np.ndarray:
        """Measurement channel for a capsule setting (``mean`` sums the pair)."""
        mic = select_capsule(self.channels, capsule)
        if mic >= 0:
            return self.channel(mic)
        return np.mean(self.data, axis=1) * math.sqrt(0.5)

    def cropped_to_playback(self, *, pad_samples: int = 0) -> np.ndarray:
        """The part of the capture that overlaps the playback (plus a pad)."""
        stop = min(self.samples, self.playback_samples + int(pad_samples))
        return self.data[: max(stop, 0)]

    def noise_floor_dbfs(self, *, samples: int, block_ms: float = 10.0) -> list[float]:
        """Per-capsule noise floor, from the quietest ``block_ms`` block of the first
        ``samples`` samples.

        The window in front of a sweep is where the floor is measured, but a linear-phase
        crossover pre-rings backwards into it, so an average over the whole window would
        report the pre-ring as if it were noise.  Looking for the quietest short block
        measures the floor and ignores the pre-ring.
        """
        n = min(int(samples), self.samples)
        if n < 16:
            return [float("nan")] * self.channels
        block = max(int(round(block_ms * self.samplerate / 1000.0)), 64)
        out: list[float] = []
        for index in range(self.channels):
            window = self.data[:n, index]
            if window.size < block:
                out.append(float(lin_to_db(max(float(rms(window)), 1e-12))))
                continue
            blocks = window[: (window.size // block) * block].reshape(-1, block)
            floor = float(np.min(np.sqrt(np.mean(np.square(blocks), axis=1))))
            out.append(float(lin_to_db(max(floor, 1e-12))))
        return out

    def peak_dbfs(self) -> list[float]:
        return [
            float(lin_to_db(max(float(np.max(np.abs(self.channel(i)))), 1e-12)))
            for i in range(self.channels)
        ]

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "input_device": self.input_device,
            "output_device": self.output_device,
            "samplerate": self.samplerate,
            "samples": self.samples,
            "channels": self.channels,
            "playback_samples": self.playback_samples,
            "latency_samples": self.latency_samples,
            "overload": self.overload,
            "xruns": self.xruns,
            "elapsed_s": round(self.elapsed_s, 4),
            "peak_dbfs": [round(v, 2) for v in self.peak_dbfs()],
        }

    def summary(self) -> str:
        return (
            f"capture {self.samples} samples x {self.channels} ch @ {self.samplerate} Hz "
            f"({self.duration_s:.2f} s) from {self.input_device or '?'} via {self.backend}"
        )


# ---------------------------------------------------------------------------------
# Backend protocol
# ---------------------------------------------------------------------------------


def _as_2d(x: np.ndarray) -> np.ndarray:
    """``(samples, channels)`` view of a playback buffer (a 1-D input is one column)."""
    arr = np.asarray(x, dtype=float)
    if arr.ndim == 1:
        return arr[:, None]
    if arr.ndim != 2:
        raise CaptureError(f"playback must be 1-D or 2-D, got shape {arr.shape}")
    if arr.size == 0:
        raise CaptureError("playback buffer is empty")
    return arr


class AudioBackend(Protocol):
    """What a session needs from hardware."""

    name: str

    def devices(self) -> list[DeviceInfo]: ...

    def play_capture(
        self,
        playback: np.ndarray,
        *,
        samplerate: int,
        output: DeviceSpec = None,
        input: DeviceSpec = None,
        input_channels: int = 1,
        tail_s: float = 0.0,
        blocksize: int = 0,
        timeout_s: float | None = None,
        context: Mapping[str, Any] | None = None,
    ) -> Capture: ...

    def record(
        self,
        *,
        duration_s: float,
        samplerate: int,
        input: DeviceSpec = None,
        input_channels: int = 1,
        blocksize: int = 0,
        context: Mapping[str, Any] | None = None,
    ) -> Capture: ...

    def close(self) -> None: ...


# ---------------------------------------------------------------------------------
# Simulated room
# ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class PathSpec:
    """Direct path from one output to one mic: delay, gain and optional reverb."""

    delay_samples: float
    gain_db: float
    rt60_s: float = 0.0
    tail_db: float = -18.0
    taps: np.ndarray | None = None

    def impulse(
        self, samplerate: int, *, rng: np.random.Generator | None = None, tail_id: int = 0
    ) -> np.ndarray:
        """Discrete impulse response of this path (fractional direct delay + tail)."""
        if self.taps is not None:
            return np.asarray(self.taps, dtype=float) * db_to_lin(self.gain_db)
        gain = float(db_to_lin(self.gain_db))
        delay = float(self.delay_samples)
        length = max(int(delay) + seconds_to_samples(max(self.rt60_s, 0.0), samplerate) + 2, 2)
        out = np.zeros(length)
        i = int(math.floor(delay))
        frac = delay - i
        out[i] += gain * (1.0 - frac)
        out[min(i + 1, length - 1)] += gain * frac
        if self.rt60_s > 0:
            rng = rng or np.random.default_rng(tail_id)
            n_tail = seconds_to_samples(self.rt60_s, samplerate)
            decay = np.exp(
                -np.log(9.0) * np.arange(n_tail) / max(n_tail - 1, 1)
            )  # -60 dB over rt60
            tail = rng.standard_normal(n_tail) * decay
            energy = float(np.sum(tail**2))
            if energy > 0:
                tail *= math.sqrt(float(np.sum(np.square(out))) / energy) * float(
                    db_to_lin(self.tail_db)
                )
            out[i : i + n_tail] += tail
        return out


def _band_mask(freqs: np.ndarray, low: float, high: float, edge: float = 0.02) -> np.ndarray:
    """Smooth 0/1 mask over ``[low, high]`` with cosine edges (2 % by default)."""
    mask = np.ones_like(freqs)
    mask[freqs < low] = 0.0
    ramp = (freqs >= low * (1 - edge)) & (freqs < low)
    if np.any(ramp):
        mask[ramp] = 0.5 * (1 + np.cos(np.pi * (low - freqs[ramp]) / max(low * edge, 1e-9)))
    mask[freqs > high] = 0.0
    ramp = (freqs > high) & (freqs <= high * (1 + edge))
    if np.any(ramp):
        mask[ramp] = 0.5 * (1 + np.cos(np.pi * (freqs[ramp] - high) / max(high * edge, 1e-9)))
    return mask


class SimulatedRoom:
    """A linear acoustic mapping from playback channels to capture channels."""

    def __init__(
        self,
        paths: Mapping[tuple[int, int], PathSpec],
        *,
        samplerate: int = 48_000,
        noise_floor_dbfs: float = -92.0,
        capture_latency_samples: int = 0,
        full_scale_pa_rms: float = FAKE_FULL_SCALE_PA_RMS,
        seed: int = 0,
        name: str = "room",
        output_bands: Mapping[int, tuple[float, float] | None] | None = None,
    ) -> None:
        self.paths = dict(paths.items())
        self.samplerate = int(samplerate)
        self.noise_floor_dbfs = float(noise_floor_dbfs)
        self.capture_latency_samples = int(capture_latency_samples)
        self.full_scale_pa_rms = float(full_scale_pa_rms)
        self.seed = int(seed)
        self.name = name
        #: Per-output band limits (Hz) imitating the speaker and the crossover: a
        #: satellite on an 80 Hz LR4 cannot reproduce 5 kHz, and neither can a
        #: subwoofer.  Applied as a linear-phase mask, i.e. band limiting without the
        #: crossover's group delay.
        self.output_bands: dict[int, tuple[float, float] | None] = dict(output_bands or {})
        self._mask_cache: dict[tuple[int, int], np.ndarray] = {}
        self._rng = np.random.default_rng(self.seed)

    # -- rendering ----------------------------------------------------------

    def path(self, output_index: int, mic_index: int) -> PathSpec | None:
        return self.paths.get((int(output_index), int(mic_index)))

    def render(
        self, playback: np.ndarray, *, tail_s: float = 0.0, noise: bool = True
    ) -> np.ndarray:
        """Convolve every output into every mic channel."""
        play = _as_2d(playback)
        mic_count = max(idx for _, idx in self.paths) + 1 if self.paths else 1
        tail = seconds_to_samples(tail_s, self.samplerate)
        out = np.zeros((play.shape[0] + tail, mic_count))
        cache: dict[tuple[int, int], np.ndarray] = {}
        for (out_idx, mic_idx), path in self.paths.items():
            if out_idx >= play.shape[1]:
                continue
            key = (out_idx, mic_idx)
            if key not in cache:
                cache[key] = path.impulse(
                    self.samplerate, rng=self._rng, tail_id=self.seed + key[0] * 31 + key[1]
                )
            taps = cache[key]
            response = fftconvolve(play[:, out_idx], taps)
            band = self.output_bands.get(out_idx)
            if band is not None:
                response = self._bandlimit(response, band, out_idx)
            out[: response.size, mic_idx] += response[: out.shape[0]]
        latency = self.capture_latency_samples
        if latency:
            out = np.concatenate([np.zeros((latency, mic_count)), out])[
                : max(out.shape[0], play.shape[0] + latency)
            ]
        if noise and self.noise_floor_dbfs > -180:
            amplitude = float(db_to_lin(self.noise_floor_dbfs))
            out = out + self._rng.standard_normal(out.shape) * amplitude
        return out

    def _bandlimit(self, x: np.ndarray, band: tuple[float, float], out_index: int) -> np.ndarray:
        """Linear-phase band mask (cached per output and transform length)."""
        n = int(2 * fft_len(x.size // 2 + 1))
        key = (out_index, n)
        mask = self._mask_cache.get(key)
        if mask is None:
            freqs = np.linspace(0.0, self.samplerate / 2.0, n // 2 + 1)
            low, high = float(min(band)), float(max(band))
            mask = _band_mask(freqs, low, high)
            self._mask_cache[key] = mask
        spectrum = rfft(x, n) * mask
        return np.asarray(irfft(spectrum, n)[: x.size], dtype=float)

    def truth_delay_samples(self, output_index: int, mic_index: int = 0) -> float | None:
        path = self.path(output_index, mic_index)
        return None if path is None else path.delay_samples + self.capture_latency_samples

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"SimulatedRoom({self.name}, {len(self.paths)} paths, sr={self.samplerate})"


def path_gain_db(
    distance_m: float,
    *,
    spl_at_1m_per_fs: float = FAKE_SPEAKER_SPL_AT_1M_PER_FS,
    full_scale_pa: float = FAKE_FULL_SCALE_PA_RMS,
) -> float:
    """Electrical path gain for a full-scale drive at ``distance_m``."""
    return float(
        spl_at_1m_per_fs
        - pascals_to_spl_db(full_scale_pa)
        - 20.0 * math.log10(max(distance_m, 0.05))
    )


def spl_at_distance_db(
    drive_dbfs: float, distance_m: float, *, spl_at_1m_per_fs: float = FAKE_SPEAKER_SPL_AT_1M_PER_FS
) -> float:
    """Ground-truth SPL for the fake rig (used to assert on SPL numbers in tests)."""
    return float(drive_dbfs + spl_at_1m_per_fs - 20.0 * math.log10(max(distance_m, 0.05)))


# ---------------------------------------------------------------------------------
# Fake backend
# ---------------------------------------------------------------------------------


class FakeBackend:
    """Deterministic :class:`AudioBackend` used by the tests and CI."""

    name = "fake"

    def __init__(
        self,
        room: SimulatedRoom | Mapping[str, SimulatedRoom] | None = None,
        *,
        samplerate: int = 48_000,
        input_device: str = "UMIK-2 (fake)",
        output_device: str = "Flex HT (fake)",
        input_channels: int = 1,
        output_channels: int = 8,
        capture_latency_samples: int = 512,
        noise_floor_dbfs: float = -92.0,
        devices: Sequence[DeviceInfo] | None = None,
    ) -> None:
        self.samplerate = int(samplerate)
        self.input_device = input_device
        self.output_device = output_device
        self.input_channels = int(input_channels)
        self.output_channels = int(output_channels)
        self.capture_latency_samples = int(capture_latency_samples)
        self.noise_floor_dbfs = float(noise_floor_dbfs)
        self.rooms: dict[str, SimulatedRoom] = {}
        self.default_room: SimulatedRoom | None = None
        if isinstance(room, SimulatedRoom):
            self.default_room = room
        elif room:
            self.rooms = dict(room)
            self.default_room = next(iter(self.rooms.values()))
        self._devices = list(devices) if devices is not None else self._default_devices()
        self.calls: list[dict[str, Any]] = []

    # -- AudioBackend -------------------------------------------------------

    def devices(self) -> list[DeviceInfo]:
        return list(self._devices)

    def room_for(self, context: Mapping[str, Any] | None) -> SimulatedRoom:
        position = None if not context else context.get("position")
        if position is not None and str(position) in self.rooms:
            return self.rooms[str(position)]
        if self.default_room is not None:
            return self.default_room
        raise BackendError("FakeBackend has no room configured")

    def play_capture(
        self,
        playback: np.ndarray,
        *,
        samplerate: int | None = None,
        output: DeviceSpec = None,
        input: DeviceSpec = None,
        input_channels: int | None = None,
        tail_s: float = 0.0,
        blocksize: int = 0,
        timeout_s: float | None = None,
        context: Mapping[str, Any] | None = None,
    ) -> Capture:
        sr = int(samplerate or self.samplerate)
        play = _as_2d(playback)
        room = self.room_for(context)
        timer = Duration.start()
        data = room.render(play, tail_s=tail_s)
        n_channels = input_channels or self.input_channels
        data = _fit_channels(data, n_channels)
        self.calls.append(
            {"kind": "play_capture", "samples": play.shape[0], "context": dict(context or {})}
        )
        return Capture(
            data=data,
            samplerate=sr,
            playback_samples=int(play.shape[0]),
            latency_samples=self.capture_latency_samples,
            backend=self.name,
            input_device=str(input or self.input_device),
            output_device=str(output or self.output_device),
            # An interface that runs out of headroom is reported, never swallowed.
            overload=bool(data.size and float(np.max(np.abs(data))) >= 1.0),
            elapsed_s=timer.seconds,
            context=dict(context or {}),
        )

    def record(
        self,
        *,
        duration_s: float,
        samplerate: int | None = None,
        input: DeviceSpec = None,
        input_channels: int | None = None,
        blocksize: int = 0,
        context: Mapping[str, Any] | None = None,
    ) -> Capture:
        sr = int(samplerate or self.samplerate)
        room = self.room_for(context)
        n = seconds_to_samples(duration_s, sr)
        rng = np.random.default_rng(room.seed + 1234)
        data = rng.standard_normal((n, input_channels or self.input_channels)) * db_to_lin(
            room.noise_floor_dbfs
        )
        self.calls.append({"kind": "record", "samples": n, "context": dict(context or {})})
        return Capture(
            data=data,
            samplerate=sr,
            playback_samples=0,
            latency_samples=self.capture_latency_samples,
            backend=self.name,
            input_device=str(input or self.input_device),
            context=dict(context or {}),
        )

    def close(self) -> None:
        self.calls.clear()

    # -- helpers ------------------------------------------------------------

    def _default_devices(self) -> list[DeviceInfo]:
        return [
            DeviceInfo(
                self.output_device, 0, 0, self.output_channels, "Fake", float(self.samplerate)
            ),
            DeviceInfo(
                self.input_device, 1, self.input_channels, 0, "Fake", float(self.samplerate)
            ),
        ]

    def with_room(self, room: SimulatedRoom) -> FakeBackend:
        clone = FakeBackend(
            room,
            samplerate=self.samplerate,
            input_device=self.input_device,
            output_device=self.output_device,
            input_channels=self.input_channels,
            output_channels=self.output_channels,
            capture_latency_samples=self.capture_latency_samples,
            noise_floor_dbfs=self.noise_floor_dbfs,
            devices=self._devices,
        )
        clone.rooms = self.rooms
        return clone


def _fit_channels(data: np.ndarray, channels: int) -> np.ndarray:
    """Trim/pad capture channels so the count matches the request.

    Extra capture channels are left silent rather than copied: on real hardware a
    2-input UMIK-2 with only the left capsule enabled shows a near-silent right
    channel, and capsule detection depends on seeing exactly that.
    """
    data = np.atleast_2d(np.asarray(data, dtype=float))
    if data.shape[1] == channels:
        return data
    if data.shape[1] < channels:
        padded = np.zeros((data.shape[0], int(channels)), dtype=float)
        padded[:, : data.shape[1]] = data
        return padded
    return data[:, :channels]


# ---------------------------------------------------------------------------------
# Real backend (sounddevice / PortAudio / ALSA)
# ---------------------------------------------------------------------------------


class SoundDeviceBackend:
    """ALSA/PortAudio backend built on ``sounddevice``."""

    name = "alsa"

    def __init__(self, *, latency: str | float | None = "high", exclusive: bool = True) -> None:
        self.latency = latency
        self.exclusive = bool(exclusive)
        self._sd = _sounddevice()

    def devices(self) -> list[DeviceInfo]:
        sd = self._sd
        out: list[DeviceInfo] = []
        for index, info in enumerate(sd.query_devices()):
            out.append(
                DeviceInfo(
                    name=str(info["name"]),
                    index=index,
                    max_input_channels=int(info["max_input_channels"]),
                    max_output_channels=int(info["max_output_channels"]),
                    host_api=str(info.get("hostapi", "")),
                    default_samplerate=float(info.get("default_samplerate", 48_000)),
                )
            )
        return out

    def rate_support(
        self,
        samplerate: float,
        *,
        kind: str = "output",
        device: Any = None,
        channels: int = 1,
    ) -> RateCheck:
        """Can this device actually be *opened* at ``samplerate``?

        A device's advertised default rate is not a constraint: ALSA's ``hw:`` device takes the
        rate from the stream that opens it, so a card left sitting at 44.1 kHz is not the slightest
        bit incompatible with a 48 kHz measurement. What matters is whether PortAudio will accept
        the rate, which is exactly what ``check_input``/``check_output`` ask - and when even the
        device's own default is refused, the refusal is about ownership, not rates (someone else has
        the PCM open), so the answer is "unknown" with that said out loud.
        """
        sd = self._sd
        check = getattr(sd, f"check_{kind}", None)
        if check is None:
            return RateCheck.unknown("this sounddevice build has no check_input/check_output")

        def opens(rate: float) -> bool | None:
            try:
                return bool(check(samplerate=float(rate), device=device, channels=int(channels)))
            except Exception:  # noqa: BLE001 - a bad device or a missing PortAudio check
                return None

        name = getattr(device, "name", "the device")
        wanted = opens(samplerate)
        if wanted:
            return RateCheck.yes()
        default = getattr(device, "default_samplerate", None)
        if default is None or abs(float(default) - float(samplerate)) <= 1.0:
            # Nothing to compare the refusal against, so take it at face value.
            return (
                RateCheck.no()
                if wanted is False
                else RateCheck.unknown(
                    f"{name} refused {samplerate:.0f} Hz without a second rate to compare it against"
                )
            )
        if opens(default) is True:
            return RateCheck.no()
        return RateCheck.unknown(
            f"{name} refused {samplerate:.0f} Hz and its own {float(default):.0f} Hz too, which is "
            "a PCM someone else owns rather than a rate it cannot do"
        )

    def play_capture(
        self,
        playback: np.ndarray,
        *,
        samplerate: int,
        output: DeviceSpec = None,
        input: DeviceSpec = None,
        input_channels: int = 1,
        tail_s: float = 0.0,
        blocksize: int = 0,
        timeout_s: float | None = None,
        context: Mapping[str, Any] | None = None,
    ) -> Capture:
        sd = self._sd
        devices = self.devices()
        out_dev = resolve_device(devices, output, kind="output")
        in_dev = resolve_device(devices, input, kind="input")
        play = _as_2d(playback)
        total = play.shape[0] + seconds_to_samples(tail_s, samplerate)
        recorded = np.zeros((total, int(input_channels)), dtype=np.float32)
        state = {"play": 0, "rec": 0, "xruns": 0}
        done = threading.Event()

        def callback(indata, outdata, frames, time_info, status):  # noqa: ANN001
            if status:
                state["xruns"] += 1
            free = max(play.shape[0] - state["play"], 0)
            take = min(frames, free)
            if take:
                outdata[:take, :] = play[state["play"] : state["play"] + take, :]
            if take < frames:
                outdata[take:, :] = 0.0
            take_in = min(frames, recorded.shape[0] - state["rec"])
            if take_in:
                recorded[state["rec"] : state["rec"] + take_in, :] = indata[:take_in, :]
            state["play"] += frames
            state["rec"] += take_in
            if state["rec"] >= recorded.shape[0]:
                done.set()
                raise sd.CallbackStop()

        timer = Duration.start()
        wait = timeout_s if timeout_s is not None else max(5.0, total / float(samplerate) + 10.0)
        try:
            with sd.Stream(
                device=(in_dev.index, out_dev.index),
                samplerate=int(samplerate),
                blocksize=int(blocksize),
                channels=(int(input_channels), play.shape[1]),
                dtype="float32",
                callback=callback,
                latency=self.latency,
                finished_callback=done.set,
            ) as stream:
                stream.start()
                if not done.wait(wait):
                    raise TimeoutError(f"capture did not finish within {wait:.1f} s")
        except TimeoutError:
            pass
        except sd.CallbackAbort:
            # The callback raised CallbackStop once the buffer was full: normal end.
            pass
        return Capture(
            data=np.asarray(recorded, dtype=float),
            samplerate=int(samplerate),
            playback_samples=int(play.shape[0]),
            latency_samples=0,
            backend=self.name,
            input_device=in_dev.name,
            output_device=out_dev.name,
            xruns=int(state["xruns"]),
            elapsed_s=timer.seconds,
            context=dict(context or {}),
        )

    def record(
        self,
        *,
        duration_s: float,
        samplerate: int,
        input: DeviceSpec = None,
        input_channels: int = 1,
        blocksize: int = 0,
        context: Mapping[str, Any] | None = None,
    ) -> Capture:
        sd = self._sd
        in_dev = resolve_device(self.devices(), input, kind="input")
        n = seconds_to_samples(duration_s, samplerate)
        timer = Duration.start()
        with sd.InputStream(
            device=in_dev.index,
            samplerate=int(samplerate),
            channels=int(input_channels),
            blocksize=int(blocksize),
            dtype="float32",
            latency=self.latency,
        ) as stream:
            data, xruns = stream.read(n)
        return Capture(
            data=np.asarray(data, dtype=float),
            samplerate=int(samplerate),
            input_device=in_dev.name,
            xruns=int(xruns),
            elapsed_s=timer.seconds,
            context=dict(context or {}),
        )

    def close(self) -> None:
        with contextlib.suppress(Exception):  # best effort - PortAudio can be sulky
            self._sd.terminate()


def _sounddevice():
    """Import ``sounddevice`` lazily with an actionable error message."""
    try:
        import sounddevice as sd

        return sd
    except OSError as exc:  # PortAudio shared library missing
        raise BackendError(
            "PortAudio library not found - install it with 'apt install libportaudio2' "
            f"(or your distribution's equivalent). Original error: {exc}"
        ) from exc
    except ImportError as exc:  # pragma: no cover - dependency missing
        raise BackendError(
            f"the 'sounddevice' package is required for real audio I/O: {exc}"
        ) from exc


def get_backend(name: str = "fake", **kwargs: Any) -> AudioBackend:
    """Backend factory used by the CLI (``--backend fake|alsa|sounddevice``)."""
    key = str(name).lower()
    if key in ("fake", "sim", "null", "none"):
        return FakeBackend(**kwargs)
    if key in ("alsa", "portaudio", "sounddevice", "real"):
        return SoundDeviceBackend(**kwargs)
    raise BackendError(f"unknown backend {name!r} (expected fake or alsa)")


def measure_round_trip_latency(
    backend: AudioBackend,
    *,
    samplerate: int,
    output: DeviceSpec = None,
    input: DeviceSpec = None,
    input_channels: int = 1,
    capsule: str = "left",
    duration_s: float = 0.4,
    level_dbfs: float = -18.0,
    output_index: int = 0,
    context: Mapping[str, Any] | None = None,
) -> DelayEstimate:
    """Measure the fixed playback->capture delay with a click.

    This is what the hardware smoke test writes into
    ``input_latency_correction_s`` so absolute delays measured with
    ``alignment='self'`` can be turned into real flight times.  The returned delay
    still contains the flight time of whatever speaker sits on ``output_index``,
    which the caller subtracts using the rig geometry.
    """
    from .signals import make_burst

    click = make_burst(1000.0, 1, samplerate, level_dbfs=level_dbfs)
    pad = np.zeros(seconds_to_samples(duration_s, samplerate))
    pad[: click.size] = click
    channels = max(1, int(output_index) + 1)
    playback = np.zeros((pad.size, channels))
    playback[:, int(output_index)] = pad
    capture = backend.play_capture(
        playback,
        samplerate=samplerate,
        output=output,
        input=input,
        input_channels=input_channels,
        tail_s=0.05,
        context=context,
    )
    mic = capture.channel(0 if capsule in ("left", "first", "mean") else 1)
    return estimate_delay(mic, click, mode="loopback")


__all__ = [
    "AudioBackend",
    "Capture",
    "DeviceInfo",
    "DeviceSpec",
    "FakeBackend",
    "PathSpec",
    "SimulatedRoom",
    "SoundDeviceBackend",
    "detect_active_capsule",
    "find_umik",
    "get_backend",
    "measure_round_trip_latency",
    "path_gain_db",
    "resolve_device",
    "select_capsule",
    "spl_at_distance_db",
]
