"""Optimiser acceptance on the synthetic-room corpus (ticket ``mini-lu3.7``.

For every room in ``tests/validation/corpus.py`` and every channel of every
room, this suite asserts the four numbers the ticket names:

* the 1/6-octave RMS error against the target improves by at least the floor
  (``IMPROVEMENT_FLOOR_DB``) - the quality bar, per channel, per room;
* no constraint violation: frequency range, Q, per-filter gain, cut-only
  policy, filter count, summed boost/cut budgets (``[optimizer]`` in the
      reference config) - ``constraint_violations`` re-checks the *published*
      plan, not the fitter's own bookkeeping;
* the post-EQ error the fit *predicted* matches the error measured after the
  plan was applied to the fake world and re-measured, within
  ``HONESTY_TOLERANCE_DB`` - the prediction model is honest;
* every fit finished inside its time budget (``[optimizer] time_budget_s`` plus
  scheduling slack) and the whole room's plan inside ``room_plan_budget_s``.

Plus two meta-assertions that stop the suite going vacuous: every channel must
carry real pre-plan error (a flat corpus would pass any floor), and every room
must cost roughly its measured share of the CI time budget.

The corpus and the heavy fixtures live in ``corpus.py`` / ``conftest.py`` next
to this file; see ``tests/validation/README.md``.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.append(str(_HERE))  # append, never insert: must not shadow tests/conftest.py

import corpus  # noqa: E402

# ---------------------------------------------------------------------------------
# the corpus itself
# ---------------------------------------------------------------------------------


def test_corpus_is_named_and_seeded():
    """The corpus is a fixed list of named, seeded rooms (a re-seed is deliberate)."""
    assert len(corpus.ROOMS) >= 4
    assert len(set(corpus.ROOM_NAMES)) == len(corpus.ROOM_NAMES)
    assert len({room.seed for room in corpus.ROOMS}) == len(corpus.ROOMS)
    for spec in corpus.ROOMS:
        assert spec.description, f"{spec.name} must say what kind of room it is"


def test_rooms_are_deterministic_per_channel_and_seat():
    """Same seed -> same room, per channel; and the channels really differ."""
    import numpy as np
    from rooms import SATELLITE_CHARACTER, build_channel_room, jitter_for_seat

    spec = corpus.room_by_name("concrete-boom")
    grid = np.geomspace(20.0, 8000.0, 257)
    curves = {}
    for output in (1, 2, 3):
        room = build_channel_room(
            np.random.default_rng(corpus.channel_seed(spec, output)), SATELLITE_CHARACTER
        )
        curves[output] = room.magnitude_db(grid)
        again = build_channel_room(
            np.random.default_rng(corpus.channel_seed(spec, output)), SATELLITE_CHARACTER
        )
        np.testing.assert_array_equal(curves[output], again.magnitude_db(grid))
    assert not np.allclose(curves[1], curves[2]), "channels must not share one room"

    # a seat jitters the room a little, never a lot: the median move stays inside a dB
    # (a deep null shifted 4 % in Hz is the loud exception, not the rule)
    room = build_channel_room(
        np.random.default_rng(corpus.channel_seed(spec, 1)), SATELLITE_CHARACTER
    )
    seat = jitter_for_seat(room, np.random.default_rng(corpus.seat_seed(spec, 1, 1)))
    delta = room.magnitude_db(grid) - seat.magnitude_db(grid)
    assert float(np.median(np.abs(delta))) < 1.0
    assert float(np.max(np.abs(delta))) < 12.0
    assert not np.allclose(delta, 0.0), "a seat identical to the room means the jitter is broken"


# ---------------------------------------------------------------------------------
# the four per-room assertions (parametrized over the corpus)
# ---------------------------------------------------------------------------------


@pytest.mark.parametrize("room_name", corpus.ROOM_NAMES)
def test_improvement_floor(corpus_bundles, room_name):
    """Every channel's 1/6-oct RMS error improves past its floor (acceptance #1)."""
    bundle = corpus_bundles[room_name]
    failures = []
    for entry in bundle.plan.channels:
        floor = corpus.IMPROVEMENT_FLOOR_DB.get(entry.channel_class, 0.0)
        gain = corpus.improvement(entry)
        if gain < floor:
            failures.append(
                f"{entry.channel}: improved {gain:.2f} dB, floor {floor:.2f} dB "
                f"(rms {entry.metrics['rms_before_db']:.2f} -> {entry.metrics['rms_after_db']:.2f})"
            )
    assert not failures, f"room {room_name} missed the improvement floor:\n  " + "\n  ".join(
        failures
    )


@pytest.mark.parametrize("room_name", corpus.ROOM_NAMES)
def test_no_constraint_violations(corpus_bundles, corpus_config, room_name):
    """No plan breaks the operator's limits: bands, Q, gains, count, budgets (#2)."""
    bundle = corpus_bundles[room_name]
    violations = corpus.constraint_violations(bundle.plan, corpus_config)
    assert not violations, f"room {room_name}: " + "; ".join(violations)


@pytest.mark.parametrize("room_name", corpus.ROOM_NAMES)
def test_prediction_is_honest(corpus_bundles, room_name):
    """Predicted post-EQ error matches the re-measured actual within X dB (#3)."""
    bundle = corpus_bundles[room_name]
    failures = []
    for row in bundle.honesty:
        tol = corpus.HONESTY_TOLERANCE_DB.get(row["class"], 2.0)
        if abs(row["delta_db"]) > tol:
            failures.append(
                f"{row['channel']}: predicted {row['predicted_db']:.2f} dB, "
                f"measured-after {row['actual_db']:.2f} dB (delta {row['delta_db']:+.2f}, tol {tol:.1f})"
            )
    assert not failures, f"room {room_name} was not honest about its plan:\n  " + "\n  ".join(
        failures
    )


@pytest.mark.parametrize("room_name", corpus.ROOM_NAMES)
def test_runtime_budget(corpus_bundles, corpus_config, room_name):
    """Every fit inside its budget, every room plan inside the room budget (#4)."""
    bundle = corpus_bundles[room_name]
    findings = corpus.runtime_findings(bundle.plan, corpus_config)
    assert not findings, f"room {room_name}: " + "; ".join(findings)
    assert bundle.plan_s < corpus.room_plan_budget_s(len(bundle.plan.channels))


# ---------------------------------------------------------------------------------
# meta: the corpus stays a real corpus
# ---------------------------------------------------------------------------------


@pytest.mark.parametrize("room_name", corpus.ROOM_NAMES)
def test_corpus_is_not_vacuous(corpus_bundles, room_name):
    """Pre-plan error is real: a flat world would pass every floor by doing nothing."""
    bundle = corpus_bundles[room_name]
    for entry in bundle.plan.channels:
        minimum = corpus.MIN_PRE_PLAN_RMS_DB.get(entry.channel_class, 0.0)
        before = float((entry.metrics or {}).get("rms_before_db", 0.0))
        assert before >= minimum, (
            f"{room_name}/{entry.channel}: pre-plan RMS error is only {before:.2f} dB "
            f"(guard {minimum:.2f}); the room lost its colouration - fix the room, not the floor"
        )


def test_corpus_fits_its_ci_time_budget(corpus_bundles):
    """The whole corpus (measure + plan + re-measure) stays under its CI budget.

    The ticket's acceptance is "corpus runs in CI under 5 min"; this asserts the
    plan-fitting share of that (the measured part is the measurement chain's own
    budget, covered by the measurement tests) with room to spare.
    """
    total_plan = sum(bundle.plan_s for bundle in corpus_bundles.values())
    assert total_plan < 120.0, f"planning the corpus took {total_plan:.1f}s"


@pytest.mark.parametrize("room_name", corpus.ROOM_NAMES)
def test_plans_actually_filter(corpus_bundles, room_name):
    """Every room designs at least one filter in total (a no-op plan is a regression)."""
    bundle = corpus_bundles[room_name]
    total = sum(entry.n_filters for entry in bundle.plan.channels)
    assert total >= 5, f"room {room_name} produced only {total} filters"
