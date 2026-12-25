"""Properties of the room model itself (the corpus's own acceptance).

The corpus tests assert what the *optimiser* achieves on these rooms; this file
asserts the rooms are what the ticket describes: modal low end, speaker rolloff,
minimum-phase wiggles and non-minimum-phase nulls, seeded and reproducible.
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pytest

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.append(str(_HERE))  # append, never insert: must not shadow tests/conftest.py

import corpus  # noqa: E402
from rooms import (  # noqa: E402
    SATELLITE_CHARACTER,
    SUB_CHARACTER,
    ChannelCharacter,
    build_channel_room,
    jitter_for_seat,
    null_response,
    null_zero_radius,
    path_taps,
    sos_response_db,
    sos_zeros_outside_unit_circle,
)


@pytest.fixture()
def sat_room():
    return build_channel_room(np.random.default_rng(6161), SATELLITE_CHARACTER)


@pytest.fixture()
def sub_room():
    return build_channel_room(np.random.default_rng(6162), SUB_CHARACTER)


def test_chain_is_minimum_phase(sat_room, sub_room):
    """Every designed factor (rolloff, modes, wiggles) has its zeros inside |z| = 1."""
    assert sos_zeros_outside_unit_circle(sat_room.sos()) == []
    assert sos_zeros_outside_unit_circle(sub_room.sos()) == []


def test_null_is_non_minimum_phase():
    """The reflection comb's zero sits outside the unit circle and its notch is deep."""
    f_n, depth = 500.0, 9.0
    grid = np.array([f_n])
    h = null_response(grid, f_n, depth)
    assert 20.0 * np.log10(abs(h[0])) == pytest.approx(-depth, abs=0.05)
    assert null_zero_radius(depth) > 1.0  # the zero: |z| = rho > 1


def test_null_notches_are_odd_multiples_and_shallow_with_frequency():
    f_n = 400.0
    at = lambda f: 20.0 * np.log10(abs(null_response(np.array([f]), f_n, 10.0)[0]))  # noqa: E731
    assert at(f_n) < -9.5  # the first notch
    assert at(3.0 * f_n) < -6.0  # the second is still a notch...
    assert at(3.0 * f_n) > at(f_n) + 1.0  # ... but clearly shallower (reflection falloff)
    assert at(2.0 * f_n) > -1.0  # between notches the comb is flat


def test_speaker_rolloff_steep_below_the_corner():
    """The bare rolloff factor is a 2nd-order high-pass: ~12 dB per octave below it."""
    flat = ChannelCharacter(n_modes=0, n_wiggles=0)
    room = build_channel_room(np.random.default_rng(31), flat)
    corner = next(f for f in room.features if f.kind == "rolloff").freq_hz
    grid = np.array([corner / 2.0, corner, corner * 2.0])
    db = room.magnitude_db(grid)
    assert db[0] - db[1] < -8.0  # an octave below the corner: 2nd-order slope
    assert db[1] - db[2] < -1.0  # at the corner: still going down
    assert db[2] > -4.0  # an octave above: essentially through


def test_modal_low_end_and_wiggles_move_the_curve(sat_room):
    """The room is not flat: modes and wiggles leave >= 3 dB of peak-to-peak in band."""
    grid = np.geomspace(90.0, 5000.0, 513)
    db = sat_room.magnitude_db(grid)
    assert float(np.max(db) - np.min(db)) >= 3.0


def test_rooms_are_seeded_reproducible_and_channel_specific():
    spec = corpus.room_by_name("open-lounge")
    a = build_channel_room(np.random.default_rng(corpus.channel_seed(spec, 1)), SATELLITE_CHARACTER)
    b = build_channel_room(np.random.default_rng(corpus.channel_seed(spec, 1)), SATELLITE_CHARACTER)
    c = build_channel_room(np.random.default_rng(corpus.channel_seed(spec, 2)), SATELLITE_CHARACTER)
    grid = np.geomspace(20.0, 8000.0, 257)
    np.testing.assert_array_equal(a.magnitude_db(grid), b.magnitude_db(grid))
    assert not np.allclose(a.magnitude_db(grid), c.magnitude_db(grid))


def test_seat_jitter_is_small_but_real(sat_room):
    seat = jitter_for_seat(sat_room, np.random.default_rng(99))
    grid = np.geomspace(90.0, 5000.0, 513)
    delta = seat.magnitude_db(grid) - sat_room.magnitude_db(grid)
    assert float(np.median(np.abs(delta))) < 1.0
    assert float(np.median(np.abs(delta))) > 0.01


def test_path_taps_reproduce_the_analytic_response(sat_room):
    """irfft round trip: the taps a ``PathSpec`` convolves carry exactly the room."""
    taps = path_taps(sat_room, delay_samples=0.0, rng=np.random.default_rng(5), n=4096, tail=False)
    freqs = np.fft.rfftfreq(4096, d=1.0 / 48_000)
    from_fft = np.fft.rfft(taps, 4096)
    analytic = sat_room.response(freqs)
    # skip the DC/Nyquist bins: irfft forces those real by convention
    assert np.allclose(np.abs(from_fft[1:-1]), np.abs(analytic[1:-1]), rtol=1e-9, atol=1e-9)
    assert np.allclose(np.angle(from_fft[1:-1]), np.angle(analytic[1:-1]), atol=1e-6)


def test_sos_response_matches_biquad_arithmetic():
    from rooms import sos_peaking

    rows = [sos_peaking(1000.0, 2.0, 6.0)]
    assert float(sos_response_db(rows, [1000.0])[0]) == pytest.approx(6.0, abs=1e-9)
    assert float(sos_response_db(rows, [100.0])[0]) == pytest.approx(0.0, abs=0.05)
