"""Session fixtures for the optimiser validation corpus (ticket ``mini-lu3.7``.

Everything expensive happens exactly once per pytest session: each corpus room
is measured on the fake backend, planned (smooth -> optimise), then *re-measured
with its own plan applied* so the honesty test has a real "post-EQ actual" to
score.  Roughly a minute of work total, shared by every test in the directory.

The rooms and plans are pure functions of the room seeds, so a failing number
here is a real regression, not a coin flip.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.append(str(_HERE))  # append, never insert: must not shadow tests/conftest.py

import corpus  # noqa: E402

from minirew.fake import fake_backend_for  # noqa: E402
from minirew.session import run_measurement  # noqa: E402


@dataclass
class RoomBundle:
    """One corpus room, end to end: session, plan, and the plan re-measured."""

    spec: corpus.RoomSpec
    rig: Any
    store: Any  # the measured session (pre-plan)
    plan: Any  # OptimizerPlan
    after_store: Any  # the same session with the plan applied, re-measured
    honesty: list[dict[str, Any]]
    measure_s: float
    plan_s: float
    remeasure_s: float


def build_room_bundle(spec: corpus.RoomSpec, config, rig, root: Path) -> RoomBundle:
    """measure(fake) -> smooth+optimise -> apply plan -> re-measure, once."""
    import time

    started = time.perf_counter()
    report = corpus.measure_room(spec, rig, root)
    measured = time.perf_counter()
    plan = corpus.plan_room(report.root, config=config, rig=rig)
    planned = time.perf_counter()
    rooms = corpus.synthetic_rooms_for(spec, rig)
    after_rooms = corpus.apply_plan_to_rooms(rooms, plan, samplerate=rig.samplerate)
    run_id = f"corpus-{spec.name}-after"
    after = run_measurement(rig, fake_backend_for(rig, rooms=after_rooms), root=root, run_id=run_id)
    assert after.ok, f"{spec.name}: the plan-applied world did not measure cleanly: {after.counts}"
    remeasured = time.perf_counter()
    from minirew.session import MeasurementStore

    honesty = corpus.honesty_report(
        plan,
        after_store=MeasurementStore(root, run_id),
        config=config,
        rig=rig,
    )
    return RoomBundle(
        spec=spec,
        rig=rig,
        store=report.root,
        plan=plan,
        after_store=MeasurementStore(root, run_id),
        honesty=honesty,
        measure_s=measured - started,
        plan_s=planned - measured,
        remeasure_s=remeasured - planned,
    )


@pytest.fixture(scope="session")
def corpus_config():
    """The operator's reference config (``configs/minirew.example.toml``)."""
    return corpus.reference_config()


@pytest.fixture(scope="session")
def corpus_rig(corpus_config):
    """The reference rig the whole corpus is measured and planned on."""
    return corpus.corpus_rig(corpus_config)


@pytest.fixture(scope="session")
def corpus_bundles(
    corpus_config, corpus_rig, tmp_path_factory: pytest.TempPathFactory
) -> dict[str, RoomBundle]:
    """Every corpus room, measured + planned + re-measured, built once per session."""
    root = tmp_path_factory.mktemp("validation-corpus")
    bundles: dict[str, RoomBundle] = {}
    for spec in corpus.ROOMS:
        bundles[spec.name] = build_room_bundle(spec, corpus_config, corpus_rig, root)
    return bundles


@pytest.fixture(scope="session")
def pipeline_bundle(corpus_config, tmp_path_factory: pytest.TempPathFactory) -> RoomBundle:
    """The room the whole-pipeline Flex HT XML test runs on (its own rig+plan)."""
    root = tmp_path_factory.mktemp("validation-pipeline")
    spec = corpus.room_by_name("concrete-boom")
    rig = corpus.corpus_rig(corpus_config)
    return build_room_bundle(spec, corpus_config, rig, root)
