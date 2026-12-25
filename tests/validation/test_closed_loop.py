"""The closed loop on rooms that look like rooms (``mini-lu3.8``).

Everything in ``tests/test_verify.py`` checks a *part* of the loop against a curve someone
typed out. The question this file answers is the one the ticket is really about:

> measure, plan, apply, **measure again**, score, decide, refine - on a room the model built
> out of modes, rolloff and reflection nulls. Does the room get better every pass? Does any
> pass make it worse? Does the loop know when to stop, and does it say why in the words an
> operator would use?

The rooms are the validation corpus's (``corpus.py``): deterministic, seeded, measured on the
fake rig with its mic noise and per-seat jitter, and re-measured through the *same* world the
plan was fitted from - so a pass is a real ``run_measurement`` into a real session directory,
with the plan in the path, not a number guessed at.

Three designed rooms, one each for the three verdicts that matter:

* ``benign`` - nothing non-minimum-phase in the way: the loop should **accept** and stop.
* ``corpus treated-square`` - real work left after the first plan: the loop should refine,
  improve every pass, and stop honestly (plateau or the pass limit).
* ``hard-null`` - one designed 17 dB reflection notch at ~320 Hz: the loop should run out of
  things it can legally do and say *non-minimum-phase*, not "converged".

Run on its own (about a minute; the fixtures do the measuring once):

```bash
.venv/bin/python -m pytest tests/validation/test_closed_loop.py -q
```
"""

from __future__ import annotations

import dataclasses
import json
from itertools import pairwise
from pathlib import Path
from typing import Any

import corpus  # noqa: E402  (validation/conftest.py put this directory on sys.path)
import pytest

from minirew.report import ARTIFACT_NAMES, OptimizerPlan, plan_from_session, validate_artifacts
from minirew.verify import (
    DECISION_ACCEPT,
    DECISION_STOP_BUDGET,
    DECISION_STOP_PASS_LIMIT,
    DECISION_STOP_PLATEAU,
    REMEASURE_FAKE,
    VERDICT_IN_TOLERANCE,
    VERDICT_NULLS,
    VERDICT_RESIDUAL,
    FakeWorldReMeasurer,
    SessionReMeasurer,
    VerifyOptions,
    describe_remeasure,
    read_verification,
    verify_session,
)

#: The shipped ``[optimizer] target_tolerance_db``: what "fixed" means by default.
TOLERANCE_DB = 1.5
#: A room with no nulls in the way, judged at a tolerance it can actually reach.
BENIGN_TOLERANCE_DB = 2.5
#: The loop's own prediction of a pass is allowed to be optimistic by this much, no more.
PREDICTION_HONESTY_DB = 0.5
#: Scores are 1/6-oct RMS over a whole band: a pass that fails to move a channel at all
#: repeats to well below a hundredth of a dB, so this is noise, not progress.
NO_REGRESSION_DB = 0.02

#: The stop decisions, so a test can say "it stopped, for a stated reason".
STOPS = {
    "stop-nulls",
    "stop-plateau",
    "stop-pass-limit",
    "stop-budget",
    "stop-no-slots",
    "stop-rolled-back",
    "stop-not-measured",
}


# --------------------------------------------------------------------------------
# The room specs this file designs (the corpus's five rooms are for the fit's tests)
# --------------------------------------------------------------------------------

BENIGN = corpus.RoomSpec(
    name="benign",
    seed=20260914,
    description="a gentle room: modes and wiggles, one shallow reflection - nothing undeletable",
    satellite=corpus._sat(
        n_modes=1, n_wiggles=1, wiggle_gain_db=(3.0, 4.0), null_depth_db=(1.0, 2.0)
    ),
    sub=corpus._sub(n_modes=1, n_wiggles=1, wiggle_gain_db=(3.0, 4.0), null_depth_db=(1.0, 2.0)),
)

HARD_NULL = corpus.RoomSpec(
    name="hard-null",
    seed=31337,
    description="a desk reflection: one 17 dB notch a third of an octave wide around 320 Hz",
    satellite=corpus._sat(null_band=(310.0, 330.0), null_depth_db=(16.0, 18.0)),
)


# --------------------------------------------------------------------------------
# The rigs and the loops
# --------------------------------------------------------------------------------


def short_sweep_rig(config: Any, *, channels: tuple[str, ...] = (), max_sweep_s: float = 2.5):
    """The corpus rig with short sweeps (and optionally a subset of its outputs).

    A verification pass is a measurement, and a measurement is sweep-length bound: 2.5 s
    sweeps keep the whole file to about a minute without touching what is being tested.
    """

    def shorten(spec):
        return dataclasses.replace(
            spec, duration_s=min(spec.duration_s, max_sweep_s), trailing_silence_s=0.2
        )

    rig = corpus.corpus_rig(config, positions=[("mlp", (0.0, 0.0, 1.0))])
    chosen = [channel for channel in rig.channels if not channels or channel.name in channels]
    return dataclasses.replace(
        rig,
        channels=[dataclasses.replace(c, sweep=shorten(c.default_sweep())) for c in chosen],
    )


def run_loop(
    spec: corpus.RoomSpec,
    rig: Any,
    config: Any,
    root: Path,
    *,
    passes: int = 3,
    channels: tuple[str, ...] = (),
    **options: Any,
):
    """The loop, on the fake rig, over a corpus world - the same rooms it was measured in."""
    rooms = corpus.synthetic_rooms_for(spec, rig)
    pre = corpus.measure_room(spec, rig, root)
    report = verify_session(
        pre.root,
        out=root / "artifacts",
        config=config,
        rig=rig,
        options=VerifyOptions(max_passes=passes, **options),
        remeasure=FakeWorldReMeasurer(rig=rig, root=root, run_id=f"{spec.name}-pass", rooms=rooms),
        channels=channels or None,
    )
    return pre.root, report


def scores(report) -> dict[str, list[float]]:
    """Per unit, its deciding score in every pass that measured it."""
    out: dict[str, list[float]] = {}
    for entry in report.passes:
        for row in entry.rows:
            out.setdefault(row.name, [])
            out[row.name].append(row.score_db)
    return out


@pytest.fixture(scope="module")
def loop_rig(loop_config):
    return short_sweep_rig(loop_config)


@pytest.fixture(scope="module")
def loop_config(corpus_config):
    return corpus_config


@pytest.fixture(scope="module")
def treated_loop(loop_config, loop_rig, tmp_path_factory: pytest.TempPathFactory):
    """The corpus room with real work left in it: three passes, plateau or pass limit."""
    root = tmp_path_factory.mktemp("loop-treated")
    session, report = run_loop(corpus.room_by_name("treated-square"), loop_rig, loop_config, root)
    return {"session": session, "report": report, "root": root}


@pytest.fixture(scope="module")
def benign_loop(loop_config, loop_rig, tmp_path_factory: pytest.TempPathFactory):
    """A room with nothing in the way: the loop should verify it and stop."""
    root = tmp_path_factory.mktemp("loop-benign")
    session, report = run_loop(
        BENIGN, loop_rig, loop_config, root, tolerance_db=BENIGN_TOLERANCE_DB
    )
    return {"session": session, "report": report, "root": root}


@pytest.fixture(scope="module")
def null_loop(loop_config, loop_rig, tmp_path_factory: pytest.TempPathFactory):
    """The designed hard null: the loop must run out of legal moves, not converge."""
    root = tmp_path_factory.mktemp("loop-null")
    session, report = run_loop(HARD_NULL, loop_rig, loop_config, root)
    return {"session": session, "report": report, "root": root}


# --------------------------------------------------------------------------------
# the loop really measures, and really refines
# --------------------------------------------------------------------------------


class TestTheLoopReallyMeasures:
    def test_every_pass_after_the_first_is_a_session_on_disk(self, treated_loop) -> None:
        report = treated_loop["report"]
        assert len(report.passes) == 3, "the loop stopped short of what it was allowed"
        for entry in report.passes:
            assert entry.measured, f"pass {entry.index} was never measured"
            directory = Path(str(entry.session))
            assert directory.is_dir(), f"pass {entry.index} has no run directory"
            assert (directory / "measurements").is_dir() or any(directory.iterdir())

    def test_each_pass_runs_through_a_deeper_filter_list(self, treated_loop) -> None:
        report = treated_loop["report"]
        filters = [entry.filters for entry in report.passes]
        assert filters == sorted(filters), f"filters went backwards: {filters}"
        assert filters[-1] > filters[0], (
            f"a refinement that adds nothing is not a refinement: {filters}"
        )

    def test_the_second_pass_fixes_what_the_first_pass_left_in_the_gain_trims(
        self, treated_loop
    ) -> None:
        """The first plan guesses the trims from pre-EQ levels; the second measures them."""
        report = treated_loop["report"]
        first = max(abs(row.level_error_db) for row in report.passes[0].rows)
        last = max(abs(row.level_error_db) for row in report.rows)
        assert first > 1.0, f"the first pass was oddly sure of its levels: {first:.2f} dB"
        assert last < first, f"the trims did not get measured: {first:.2f} -> {last:.2f} dB"

    def test_it_says_who_did_the_measuring(self, treated_loop) -> None:
        """A verified simulation is not a verified room, and the document has to say which."""
        report = treated_loop["report"]
        assert report.re_measured_by == REMEASURE_FAKE
        out = Path(str(treated_loop["root"])) / "artifacts"
        document = read_verification(out)
        assert document["re_measured_by"] == REMEASURE_FAKE
        markdown = (out / "verification.md").read_text(encoding="utf-8")
        assert "simulation" in markdown


class TestItGetsBetter:
    def test_no_pass_leaves_any_channel_worse_than_the_last_one(self, treated_loop) -> None:
        """The ticket's line: pass 2 must not make things worse - for *any* unit."""
        for name, values in scores(treated_loop["report"]).items():
            for earlier, later in pairwise(values):
                assert later <= earlier + NO_REGRESSION_DB, (
                    f"{name} got worse between passes: {earlier:.2f} -> {later:.2f} dB"
                )

    def test_the_room_ends_up_closer_to_the_target_than_it_started(self, treated_loop) -> None:
        rows = treated_loop["report"].rows
        before = max(row.before_db for row in rows)
        after = max(row.score_db for row in rows)
        assert before - after >= 1.0, f"the loop only bought {before - after:.2f} dB"

    def test_the_worst_channel_does_not_improve_by_nothing_at_all(self, treated_loop) -> None:
        keys = [entry.key for entry in treated_loop["report"].passes]
        for earlier, later in pairwise(keys):
            assert later[0] <= earlier[0] + NO_REGRESSION_DB
            assert later[1] < earlier[1] + 1e-9 or later[0] < earlier[0]

    def test_what_the_plan_predicted_is_what_the_room_measured(self, treated_loop) -> None:
        """Honesty, the ticket's own definition: measured minus predicted, in dB."""
        worst = 0.0
        for entry in treated_loop["report"].passes:
            for row in entry.rows:
                assert row.delta_db is not None, f"{row.name} was scored without being measured"
                worst = max(worst, abs(row.delta_db))
        assert worst <= PREDICTION_HONESTY_DB, (
            f"the plan's prediction drifted {worst:.2f} dB from the room it was applied to"
        )

    def test_a_consolidated_sub_pair_is_scored_as_one_unit(self, treated_loop) -> None:
        report = treated_loop["report"]
        names = [row.name for row in report.rows]
        assert "SubFront+SubBack" in names, f"the shipped config consolidates its subs: {names}"
        assert "SubFront" not in names and "SubBack" not in names
        pair = next(row for row in report.rows if row.name == "SubFront+SubBack")
        assert pair.verdict in {VERDICT_IN_TOLERANCE, VERDICT_RESIDUAL, VERDICT_NULLS}


class TestTheVerdicts:
    def test_a_room_with_nothing_in_the_way_is_accepted_and_the_loop_stops(
        self, benign_loop
    ) -> None:
        report = benign_loop["report"]
        assert report.decision == DECISION_ACCEPT, report.reasons
        assert report.accepted
        assert report.final is not None and report.final.decision == DECISION_ACCEPT
        assert report.n_passes < report.options.max_passes, (
            "it stopped because the room was flat, not because it ran out of passes"
        )
        assert all(row.verdict == VERDICT_IN_TOLERANCE for row in report.rows)
        assert "every channel is inside the tolerance" in " ".join(report.reasons)

    def test_a_room_with_work_left_stops_for_a_stated_reason(self, treated_loop) -> None:
        report = treated_loop["report"]
        assert report.decision in STOPS | {DECISION_ACCEPT}, report.decision
        assert report.decision in {DECISION_STOP_PLATEAU, DECISION_STOP_PASS_LIMIT}
        assert len(report.reasons) >= 2, "the first reason is the number, the second is the stop"

    def test_a_hard_null_stops_the_loop_and_names_it_as_non_minimum_phase(self, null_loop) -> None:
        report = null_loop["report"]
        nulled = [row for row in report.rows if row.verdict == VERDICT_NULLS]
        assert nulled, (
            f"the designed notch was not called a null: {[r.verdict for r in report.rows]}"
        )
        assert report.null_limited
        text = " ".join(report.reasons)
        assert "null" in text and "non-minimum-phase" in text, text
        for row in nulled:
            assert row.nulls.non_minimum_phase and row.nulls.dominant
            assert 0.25 <= row.nulls.share <= 1.0, row.nulls.share
            assert row.nulls.unfillable_db > 1.0, "the null contributed almost nothing?"
            # and the dip it blamed is the one this room was built with: ~320 Hz, deep
            dip = min(row.nulls.dips, key=lambda item: abs(item.freq_hz - 320.0))
            assert dip.freq_hz == pytest.approx(320.0, rel=0.06), dip
            assert dip.depth_db > 4.0 and not dip.fillable

    def test_the_null_audit_goes_into_the_json_and_the_markdown(self, null_loop) -> None:
        out = Path(str(null_loop["root"])) / "artifacts"
        document = read_verification(out)
        row = next(
            row
            for pass_entry in document["passes"]
            for row in pass_entry["rows"]
            if row["nulls"]["non_minimum_phase"]
        )
        assert row["nulls"]["unfillable_db"] > 0.0
        assert row["nulls"]["dips"], "the audit records the dips it found"
        markdown = (out / "verification.md").read_text(encoding="utf-8")
        assert "non-minimum-phase" in markdown


# --------------------------------------------------------------------------------
# the loop's own bounds, and the operator's own measurements
# --------------------------------------------------------------------------------


class TestTheLoopsBounds:
    def test_it_stops_at_the_pass_limit_it_was_given(
        self, loop_config, tmp_path_factory: pytest.TempPathFactory
    ) -> None:
        rig = short_sweep_rig(loop_config, channels=("L",))
        root = tmp_path_factory.mktemp("loop-pass-limit")
        _, report = run_loop(
            BENIGN, rig, loop_config, root, passes=1, tolerance_db=0.5, channels=("L",)
        )
        assert report.n_passes == 1
        assert report.decision == DECISION_STOP_PASS_LIMIT, report.reasons
        assert "1 of 1 plans used" in " ".join(report.reasons)

    def test_it_stops_when_the_wall_clock_runs_out(
        self, loop_config, tmp_path_factory: pytest.TempPathFactory
    ) -> None:
        rig = short_sweep_rig(loop_config, channels=("L",))
        root = tmp_path_factory.mktemp("loop-budget")
        rooms = corpus.synthetic_rooms_for(BENIGN, rig)
        pre = corpus.measure_room(BENIGN, rig, root)
        ticks = iter([0.0, 60.0, 120.0, 180.0, 240.0])
        report = verify_session(
            pre.root,
            out=root / "artifacts",
            config=loop_config,
            rig=rig,
            options=VerifyOptions(max_passes=4, budget_s=30.0, tolerance_db=0.5),
            remeasure=FakeWorldReMeasurer(rig=rig, root=root, run_id="budget", rooms=rooms),
            channels=("L",),
            timer=lambda: next(ticks),
        )
        assert report.decision == DECISION_STOP_BUDGET, report.reasons
        assert "60.0 s of 30" in " ".join(report.reasons)

    def test_the_same_measurements_score_the_same_whatever_measured_them(
        self, loop_config, loop_rig, treated_loop
    ) -> None:
        """Feed the loop the operator's own runs instead of the rig's, and compare.

        Same sessions, same plans, same scores: what changed is only *who* measured them,
        which is exactly the distinction ``--post-session`` exists to make.
        """
        report = treated_loop["report"]
        # Each pass's session is the room with *that* pass's plan in it, which is exactly the
        # list an operator hands back after importing a plan and measuring again.
        post = [Path(str(entry.session)) for entry in report.passes[:2]]
        again = verify_session(
            treated_loop["session"],
            remeasure=SessionReMeasurer(post),
            config=loop_config,
            rig=loop_rig,
            options=VerifyOptions(max_passes=2),
        )
        assert again.re_measured_by == describe_remeasure(SessionReMeasurer(post))
        assert "session(s) measured after the plan was applied" in again.re_measured_by
        assert len(again.passes) == 2
        for expected, actual in zip(report.passes[:2], again.passes, strict=True):
            assert actual.key == pytest.approx(expected.key, abs=1e-6)
            assert {row.name: row.verdict for row in actual.rows} == {
                row.name: row.verdict for row in expected.rows
            }


# --------------------------------------------------------------------------------
# what lands on disk
# --------------------------------------------------------------------------------


class TestWhatItWrites:
    def test_the_directory_holds_the_plan_and_its_verification(self, treated_loop) -> None:
        out = Path(str(treated_loop["root"])) / "artifacts"
        keys = ("plan", "markdown", "html", "verification", "verification_md", "verification_html")
        for key in keys:
            assert (out / ARTIFACT_NAMES[key]).is_file(), key
        checked = validate_artifacts(out)
        assert checked.ok, checked.text()
        assert any(check.name == "verification" for check in checked.checks)

    def test_the_plan_written_out_is_the_plan_the_loop_recommends(self, treated_loop) -> None:
        out = Path(str(treated_loop["root"])) / "artifacts"
        report = treated_loop["report"]
        written = OptimizerPlan.load(out / ARTIFACT_NAMES["plan"])
        best = report.best or report.final
        assert written.n_filters == best.filters, "plan.json is not the pass the report keeps"
        assert written.n_filters >= report.passes[0].filters
        document = json.loads((out / ARTIFACT_NAMES["verification"]).read_text(encoding="utf-8"))
        assert document["plan"]["filters"] == written.n_filters
        assert document["decision"] == report.decision
        assert document["passes"][-1]["decision"] == report.decision

    def test_the_refined_plan_still_respects_the_devices_limits(self, treated_loop) -> None:
        """A refinement is a plan: slots per output and the gain window still apply."""
        violations = corpus.constraint_violations(
            treated_loop["report"].plan, corpus.reference_config()
        )
        assert violations == [], violations

    def test_a_refit_of_the_baseline_reproduces_the_first_pass(
        self, loop_config, loop_rig, treated_loop
    ) -> None:
        """Pass 1 is an ordinary plan, so refitting it must give the same filter list back."""
        again = plan_from_session(treated_loop["session"], config=loop_config, rig=loop_rig)
        assert again.n_filters == treated_loop["report"].passes[0].filters
