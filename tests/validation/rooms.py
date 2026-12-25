"""Synthetic room library: deterministic rooms with a known acoustic story.

This is the corpus generator behind ``tests/validation/`` (ticket ``mini-lu3.7``).
A *room* here is a per-channel filter chain - the thing a listening room plus a
loudspeaker puts between a sweep and the microphone - built from four factors,
each deliberately one of the kinds the optimiser is supposed to tell apart:

* **modal low end** - a handful of resonances spaced like room modes (peaking
  biquads, minimum phase, Q 6..16): the broad booms and peaks a room really has
  below a few hundred Hz, which a cut-only plan can flatten.
* **speaker rolloff** - a 2nd-order Butterworth high-pass per channel class (subs
  roll off around 22-27 Hz, satellites around 70-90 Hz under their crossover).
  Below the corner the response is gone, not equalisable; an honest plan leaves it
  alone and spends its trims elsewhere.
* **min-phase wiggles** - a few broad (Q 2..6) peaking *boosts* between a few
  hundred Hz and a few kHz: seat-stable, EQ-able colouration, which is what an
  improvement floor can honestly demand.
* **non-min-phase nulls** - one boundary-interference comb per channel:
  ``H(f) = 1 - rho(f)·e^{j(phi - 2 pi f tau)}`` with ``rho > 1``.  The zero of
  that transfer sits *outside* the unit circle (|z| = rho > 1), which is what
  "non-minimum phase" means: the notch cannot be equalised by any stable filter,
  only survived.  ``rho(f)`` falls off with frequency the way a real reflection's
  coefficient does, so the first tooth of the comb is deep and later ones are
  shallower.

Rooms differ per channel (each output gets its own seeded chain - different
driver, different corner, different reflection) and are stable across listening
positions: the modal makeup is a property of the room, not of the seat.  A seat
gets a deterministic jitter on top (a few percent of Hz, a dB of level), which is
what a real second measuring position sees.

Everything is seeded from the room's base seed, so two runs agree to the bit and
the floors in ``corpus.py`` can be stated as numbers.

The response is analytic (a function of frequency), which lets the same object
feed two consumers: :func:`synthetic_path` folds it into a ``PathSpec`` so a
sweep can be *measured* through it (the acceptance tests do this end to end), and
:func:`room_transfer_function` hands the curve straight to a fitter (the
benchmark uses that - no point paying for a sweep in order to time a fit).
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np

from minirew.audio_io import PathSpec
from minirew.minidsp.biquads import peaking
from minirew.transfer import TransferFunction

SR = 48_000
TWO_PI = 2.0 * math.pi
#: Length of the room impulse response rendered by :func:`path_taps` (85 ms at 48k).
ROOM_IR_SAMPLES = 8192
#: Relative energy of the diffuse tail added to each path (a treated room: ~-26 dB).
TAIL_ENERGY_RATIO = 0.0025
#: Decay time of that tail, seconds.
TAIL_DECAY_S = 0.3


class RoomModelError(ValueError):
    """A room spec that cannot be built (bad band, bad depth, ...)."""


# ---------------------------------------------------------------------------------
# biquad helpers (the device's own filters, evaluated as a transfer function)
# ---------------------------------------------------------------------------------


def sos_peaking(freq_hz: float, q: float, gain_db: float, *, samplerate: int = SR) -> list[float]:
    """One RBJ peaking section as ``[b0,b1,b2,a0,a1,a2]`` (the device's ``type=PK``)."""
    section = peaking(freq_hz, q, gain_db, sample_rate_hz=samplerate)
    return [*section.numerator, *section.denominator]


def sos_highpass(freq_hz: float, q: float, *, samplerate: int = SR) -> list[float]:
    """One RBJ 2nd-order high-pass section (Butterworth at ``q = 1/sqrt(2)``)."""
    w0 = TWO_PI * float(freq_hz) / samplerate
    alpha = math.sin(w0) / (2.0 * float(q))
    cos_w0 = math.cos(w0)
    b0 = (1.0 + cos_w0) / 2.0
    a0 = 1.0 + alpha
    return [b0 / a0, -2.0 * b0 / a0, b0 / a0, 1.0, -2.0 * cos_w0 / a0, (1.0 - alpha) / a0]


def sos_response_db(
    sos: Sequence[Sequence[float]], freqs: Sequence[float] | np.ndarray, *, samplerate: int = SR
) -> np.ndarray:
    """The dB magnitude a cascade of biquad sections applies at ``freqs``."""
    z = np.exp(-1j * TWO_PI * np.asarray(freqs, dtype=float) / samplerate)
    h = np.ones(z.size, dtype=complex)
    for row in sos:
        b0, b1, b2, a0, a1, a2 = (float(v) for v in row)
        h *= (b0 + b1 * z + b2 * z * z) / (a0 + a1 * z + a2 * z * z)
    return 20.0 * np.log10(np.maximum(np.abs(h), 1e-30))


def sos_zeros_outside_unit_circle(sos: Sequence[Sequence[float]]) -> list[float]:
    """Radii of any filter zeros outside the unit circle (empty = minimum phase).

    Used by the corpus tests to *prove* the claim in the module docstring: the
    modal/wiggle/rolloff chain is minimum phase and the null comb is not.
    """
    radii: list[float] = []
    for row in sos:
        b0, b1, b2 = (float(row[0]), float(row[1]), float(row[2]))
        if abs(b0) < 1e-15:
            continue
        for zero in np.roots([b0, b1, b2]):
            if abs(zero) > 1.0 + 1e-6:
                radii.append(float(abs(zero)))
    return radii


# ---------------------------------------------------------------------------------
# the non-minimum-phase factor
# ---------------------------------------------------------------------------------


def null_response(
    freqs: Sequence[float] | np.ndarray,
    freq_hz: float,
    depth_db: float,
    *,
    falloff: float = 0.35,
) -> np.ndarray:
    """One boundary-interference comb as a complex response (non-minimum-phase).

    ``H(f) = 1 - rho·exp(j(phi - 2 pi f tau))`` with ``rho = 1 + 10^(-depth/20) > 1``
    and ``tau = 1 / (2 f_n)`` so a notch lands exactly on ``freq_hz`` (there
    ``exp(...) = 1`` and ``|H| = rho - 1`` = the requested depth).  The zero of the
    equivalent geometric-series filter sits at ``|z| = rho > 1`` - outside the unit
    circle - so no stable inverse exists: this is exactly the dip ``NullPolicy``
    tells the fitter not to chase.  (Note the counter-intuitive part of the
    arithmetic: the *deeper* the notch, the closer ``rho`` sits to 1.)

    Like any single reflection this is periodic in frequency: further notches land
    at odd multiples of ``freq_hz``.  A real reflection weakens with frequency, so
    ``rho(f)`` drifts back toward 1... i.e. the later teeth get *shallower* - one
    deep notch, a mild comb above it.
    """
    grid = np.asarray(freqs, dtype=float)
    f_n = float(freq_hz)
    if f_n <= 0.0:
        raise RoomModelError(f"null frequency must be positive, got {f_n}")
    if not 0.0 < float(depth_db) < 24.0:
        raise RoomModelError(f"null depth must be in (0, 24) dB, got {depth_db}")
    rho0 = 1.0 + 10.0 ** (-float(depth_db) / 20.0)
    tau = 1.0 / (2.0 * f_n)
    phi = TWO_PI * f_n * tau
    excess = np.minimum((rho0 - 1.0) * (np.maximum(grid, f_n) / f_n) ** float(falloff), 0.8)
    rho_f = 1.0 + excess
    return 1.0 - rho_f * np.exp(1j * (phi - TWO_PI * grid * tau))


def null_zero_radius(depth_db: float) -> float:
    """Where the null's zero sits (``> 1`` = outside the unit circle = non-min-phase)."""
    return 1.0 + 10.0 ** (-float(depth_db) / 20.0)


# ---------------------------------------------------------------------------------
# room specs
# ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class Feature:
    """One designed factor of a room chain (kept as design values, not coefficients)."""

    kind: str  # "rolloff" | "mode" | "wiggle"
    freq_hz: float
    q: float
    gain_db: float = 0.0

    def sos(self) -> list[float]:
        if self.kind == "rolloff":
            return sos_highpass(self.freq_hz, self.q)
        return sos_peaking(self.freq_hz, self.q, self.gain_db)


@dataclass(frozen=True)
class ChannelCharacter:
    """What the chain for one channel class looks like, before seeding."""

    #: High-pass corner band (Hz) the speaker rolls off below: drawn from ``(lo, hi)``.
    rolloff_hz: tuple[float, float] = (70.0, 90.0)
    #: Modal resonance band (Hz) and count.
    mode_band: tuple[float, float] = (90.0, 260.0)
    n_modes: int = 3
    #: EQ-able minimum-phase wiggle band (Hz), count, Q range and gain range (dB, boosts).
    wiggle_band: tuple[float, float] = (200.0, 5000.0)
    n_wiggles: int = 4
    wiggle_q: tuple[float, float] = (2.0, 4.0)
    wiggle_gain_db: tuple[float, float] = (6.0, 11.0)
    #: Non-minimum-phase reflection comb: frequency band (Hz) and depth range (dB).
    null_band: tuple[float, float] = (400.0, 900.0)
    null_depth_db: tuple[float, float] = (7.0, 10.0)


SATELLITE_CHARACTER = ChannelCharacter()
SUB_CHARACTER = ChannelCharacter(
    rolloff_hz=(22.0, 27.0),
    mode_band=(24.0, 150.0),
    n_modes=4,
    wiggle_band=(25.0, 95.0),
    n_wiggles=3,
    wiggle_q=(1.5, 3.5),
    wiggle_gain_db=(5.0, 10.0),
    null_band=(45.0, 120.0),
    null_depth_db=(6.0, 9.0),
)


@dataclass(frozen=True)
class ChannelRoom:
    """The factor chain for one channel: what a seat sees before its jitter."""

    features: tuple[Feature, ...]
    nulls: tuple[tuple[float, float], ...]  # (freq_hz, depth_db)

    def sos(self) -> tuple[tuple[float, ...], ...]:
        return tuple(tuple(f.sos()) for f in self.features)

    def response(self, freqs: Sequence[float] | np.ndarray) -> np.ndarray:
        """Complex room response at ``freqs`` (minimum-phase chain x null combs)."""
        grid = np.asarray(freqs, dtype=float)
        h = np.ones(grid.size, dtype=complex)
        z = np.exp(-1j * TWO_PI * grid / SR)
        for row in self.sos():
            b0, b1, b2, a0, a1, a2 = row
            h *= (b0 + b1 * z + b2 * z * z) / (a0 + a1 * z + a2 * z * z)
        for f_n, depth in self.nulls:
            h *= null_response(grid, f_n, depth)
        return h

    def magnitude_db(self, freqs: Sequence[float] | np.ndarray) -> np.ndarray:
        return 20.0 * np.log10(np.maximum(np.abs(self.response(freqs)), 1e-30))


def build_channel_room(rng: np.random.Generator, character: ChannelCharacter) -> ChannelRoom:
    """Draw one channel's room (rolloff + modes + wiggles + null comb) from ``rng``."""
    lo, hi = character.rolloff_hz
    features = [Feature("rolloff", rng.uniform(lo, hi), 1.0 / math.sqrt(2.0))]
    m_lo, m_hi = character.mode_band
    n = max(0, int(character.n_modes))
    if n:
        # quasi-modal spacing: one mode per slot of the band, jittered inside its slot
        for i, slot in enumerate(sorted(rng.uniform(0.1, 0.9, n))):
            f = math.exp(math.log(m_lo) + (math.log(m_hi) - math.log(m_lo)) * (i + slot) / n)
            features.append(Feature("mode", f, rng.uniform(6.0, 16.0), rng.uniform(2.5, 7.0)))
    w_lo, w_hi = character.wiggle_band
    for _ in range(max(0, int(character.n_wiggles))):
        features.append(
            Feature(
                "wiggle",
                rng.uniform(w_lo, w_hi),
                rng.uniform(*character.wiggle_q),
                rng.uniform(*character.wiggle_gain_db),
            )
        )
    n_lo, n_hi = character.null_band
    d_lo, d_hi = character.null_depth_db
    nulls = ((float(rng.uniform(n_lo, n_hi)), float(rng.uniform(d_lo, d_hi))),)
    return ChannelRoom(features=tuple(features), nulls=nulls)


def jitter_for_seat(room: ChannelRoom, rng: np.random.Generator) -> ChannelRoom:
    """A seat's view of the room: the same factors, small deterministic offsets.

    Second seat in a real room: the modes are the same modes heard at slightly
    different weights, the EQ-able bumps move a little, the reflection comb shifts
    (the mic moved, the path difference changed).  Jitter stays inside +/-3 % in
    Hz and +/-1.5 dB so a two-seat merge still averages a stable signal.
    """
    features = []
    for feature in room.features:
        if feature.kind == "rolloff":
            features.append(feature)  # the driver's corner does not move with the seat
        elif feature.kind == "mode":
            features.append(
                Feature(
                    "mode",
                    feature.freq_hz * rng.uniform(0.97, 1.03),
                    feature.q * rng.uniform(0.9, 1.1),
                    feature.gain_db + rng.uniform(-1.0, 1.0),
                )
            )
        else:
            features.append(
                Feature(
                    "wiggle",
                    feature.freq_hz * rng.uniform(0.97, 1.03),
                    feature.q,
                    float(np.clip(feature.gain_db * rng.uniform(0.8, 1.2), 0.5, 12.0)),
                )
            )
    nulls = tuple(
        (f * rng.uniform(0.96, 1.04), float(np.clip(d + rng.uniform(-1.5, 1.5), 2.0, 14.0)))
        for f, d in room.nulls
    )
    return ChannelRoom(features=tuple(features), nulls=nulls)


# ---------------------------------------------------------------------------------
# world plumbing
# ---------------------------------------------------------------------------------


def room_response_db(room: ChannelRoom, freqs: Sequence[float] | np.ndarray) -> np.ndarray:
    """The room's colouration in dB at ``freqs`` (benchmark entry point)."""
    return room.magnitude_db(freqs)


def room_transfer_function(room: ChannelRoom, *, points: int = 2049) -> TransferFunction:
    """The room as a :class:`~minirew.transfer.TransferFunction` on a 20 Hz-20 kHz grid."""
    grid = np.geomspace(20.0, 20_000.0, points)
    h = room.response(grid)
    return TransferFunction(
        freqs=grid,
        magnitude_db=20.0 * np.log10(np.maximum(np.abs(h), 1e-30)),
        phase_deg=np.degrees(np.angle(h)),
        samplerate=SR,
        meta={"source": "synthetic-room"},
    )


def path_taps(
    room: ChannelRoom,
    *,
    delay_samples: float,
    rng: np.random.Generator,
    n: int = ROOM_IR_SAMPLES,
    tail: bool = True,
) -> np.ndarray:
    """Impulse taps of ``direct arrival * room`` (what a ``PathSpec`` convolves)."""
    h_room = np.fft.irfft(room.response(np.fft.rfftfreq(n, d=1.0 / SR)), n)
    i0 = int(math.floor(delay_samples))
    frac = float(delay_samples) - i0
    arrival = np.zeros(i0 + 2)
    arrival[i0] = 1.0 - frac
    arrival[-1] = frac
    taps = np.convolve(arrival, h_room)
    if tail:
        n_tail = int(TAIL_DECAY_S * SR)
        noise = rng.standard_normal(n_tail) * np.exp(
            -math.log(9.0) * np.arange(n_tail) / max(n_tail - 1, 1)
        )
        scale = TAIL_ENERGY_RATIO * math.sqrt(
            float(np.sum(taps**2)) / max(float(np.sum(noise**2)), 1e-30)
        )
        tail_taps = np.concatenate([np.zeros(i0), noise * scale])
        if tail_taps.size < taps.size:
            tail_taps = np.concatenate([tail_taps, np.zeros(taps.size - tail_taps.size)])
        taps = taps + tail_taps[: taps.size]
    return taps


def synthetic_path(
    base: PathSpec, room: ChannelRoom, *, samplerate: int = SR, seed: int = 0
) -> PathSpec:
    """``base`` (geometry gain/delay) with the room folded into its impulse taps.

    The returned spec keeps ``delay_samples`` and ``gain_db`` so SPL and delay
    extraction still see the rig geometry; the room is purely the ``taps``.
    """
    rng = np.random.default_rng(seed)
    return PathSpec(
        delay_samples=float(base.delay_samples),
        gain_db=float(base.gain_db),
        taps=path_taps(room, delay_samples=float(base.delay_samples), rng=rng),
    )


__all__ = [
    "SATELLITE_CHARACTER",
    "SUB_CHARACTER",
    "ChannelCharacter",
    "ChannelRoom",
    "Feature",
    "RoomModelError",
    "build_channel_room",
    "jitter_for_seat",
    "null_response",
    "null_zero_radius",
    "path_taps",
    "room_response_db",
    "room_transfer_function",
    "sos_highpass",
    "sos_peaking",
    "sos_response_db",
    "sos_zeros_outside_unit_circle",
    "synthetic_path",
]
