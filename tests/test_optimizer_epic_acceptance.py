"""The epic ``mini-lu3`` deliverable, in one place: one plan, five decisions, one device.

The epic exists to replace the REW "EQ Target/Filter Density" step and the MSO sub step. Its
deliverable is one sentence - *given measured responses (per channel, per position) it outputs
per-channel PEQ biquads, per-channel delays and gains, a bass-management plan, and a predicted
post-EQ response, all constrained so the result is safe on the Flex HT* - and its regression bar
is the numbers recorded in the reference rig's notes.

Each child ticket proved its own half (``docs/optimizer.md`` indexes the contract documents, and
``docs/parity.md`` §8 the test that pins each number). This module proves the *sentence*, clause
by clause, on one 5.2 rig measured once on the fake backend, so that a regression in a seam -
not in any one engine - has somewhere to fail:

* :class:`TestOnePlanEveryDecision` - the five outputs, in one document, for every output of the
  rig: filters, delay, trim, crossover, and the predicted post-EQ curve the plan claims.
* :class:`TestSafeOnTheFlexHT` - the constraint clause: ten filter slots per output (the count
  ``tests/fixtures/expected.json`` records for the device), the device's and the config's own
  filter ranges, cut-only by default, the summed budgets, the LR4 bass-management plan, and the
  signal-path head-room block that has to budget every output the preset writes.
* :class:`TestThePlanTimesToWhatTheOperatorNamed` - the seam this pass fixed. ``minirew delays``
  has always been told which speaker is the reference (``--reference L``: the recorded rig
  aligned to the left channel); ``minirew optimize`` could not be, so a plan and a delay table
  for one room disagreed by a constant on every output and the plan did not say which convention
  it had used. ``--delay-reference``/``--delay-headroom-ms``, ``[delays]`` in the config and
  ``delay_reference``/``delay_headroom_ms`` on ``POST /api/optimize`` are now the same convention
  on all four surfaces, and ``plan.json``'s ``timing`` block says which one won - down to the sub
  legs, which only agree once ``delays`` is handed the pair the plan solved (that refusal to time
  a pair from two separate legs is what keeps a solved sub delay from being re-aligned away).
* :class:`TestTheDocsSaySo` - the documents that make the above usable, checked against the
  parser and the model rather than against memory (the repo's standing rule for a doc that owns
  a flag: `tests/test_cli_docs.py`, `tests/test_settings_budget.py`).

Deliberately *not* here: the fitted coefficients themselves (``tests/test_optimizer_peq.py``,
``tests/validation/``), the recorded fixture numbers (``tests/test_fixtures.py``,
``tests/test_delay.py``, ``tests/test_optimizer_multisub.py``, ``tests/test_minidsp_headroom.py``)
and the preset a plan writes (``tests/test_minidsp_config_write.py``,
``tests/validation/test_pipeline_flex_xml.py``). This file is about the plan as a whole: that it
exists, that it is complete, that it is legal, and that it says what it did.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pytest

from conftest import bearer, short_sweep
from minirew.cli import build_parser, main
from minirew.config import DEFAULT_HEADROOM_MS, AppConfig
from minirew.delay import DEFAULT_DELAY_RANGE_MS
from minirew.report import TIMING_SCHEMA, OptimizerPlan, plan_from_session
from minirew.rig import Rig

REPO = Path(__file__).resolve().parents[1]
FIXTURE_EXPECTED = REPO / "tests" / "fixtures" / "expected.json"
STAMP = "2026-12-26T10:00:00+00:00"

#: Every output of the reference rig, in Flex HT output order (the labels are the preset's own).
EPIC_CHANNELS = ("L", "R", "C", "SL", "SR", "SubFront", "SubBack")

pytestmark = pytest.mark.slow


def run_cli(*argv: str, capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    """``minirew`` in-process: exit code, stdout, stderr (the house pattern)."""
    code = main(list(argv))
    captured = capsys.readouterr()
    return int(code), captured.out, captured.err


def epic_rig_document() -> dict[str, Any]:
    """The reference rig's layout with short sweeps: 5 satellites + a sub pair, two seats.

    Geometry is ``rigs/ht52.toml``'s, so the arrival order is a real one - which matters here,
    because on this layout the *centre* channel arrives first. A rig where L were first would
    let the plan's fallback accidentally reproduce the recorded convention and hide the seam
    this module exists to pin.
    """
    return {
        "name": "epic-52",
        "ir_length_s": 0.25,
        "smoothing": ["1/6"],
        "channels": [
            {
                "name": "L",
                "output": 1,
                "kind": "satellite",
                "group": "mains",
                "spl_target_db": 75.0,
                "position_m": [-1.5, 2.6, 0.9],
                "sweep": short_sweep(150.0, 8000.0),
            },
            {
                "name": "R",
                "output": 2,
                "kind": "satellite",
                "group": "mains",
                "spl_target_db": 75.0,
                "position_m": [1.5, 2.6, 0.9],
                "sweep": short_sweep(150.0, 8000.0),
            },
            {
                "name": "C",
                "output": 3,
                "kind": "satellite",
                "group": "centre",
                "spl_target_db": 75.0,
                "position_m": [0.0, 2.9, 0.9],
                "sweep": short_sweep(150.0, 8000.0),
            },
            {
                "name": "SL",
                "output": 4,
                "kind": "satellite",
                "group": "surround",
                "spl_target_db": 75.0,
                "position_m": [-2.2, -1.2, 0.9],
                "sweep": short_sweep(150.0, 8000.0),
            },
            {
                "name": "SR",
                "output": 5,
                "kind": "satellite",
                "group": "surround",
                "spl_target_db": 75.0,
                "position_m": [2.2, -1.2, 0.9],
                "sweep": short_sweep(150.0, 8000.0),
            },
            {
                "name": "SubFront",
                "output": 6,
                "kind": "sub",
                "group": "subs",
                "spl_target_db": 78.0,
                "position_m": [-2.4, 3.2, 0.0],
                "sweep": short_sweep(20.0, 120.0),
            },
            {
                "name": "SubBack",
                "output": 7,
                "kind": "sub",
                "group": "subs",
                "spl_target_db": 78.0,
                "position_m": [2.6, -2.6, 0.0],
                "sweep": short_sweep(20.0, 120.0),
            },
        ],
        "positions": [
            {"name": "mlp", "xyz_m": [0.0, 0.0, 1.0]},
            {"name": "seat", "xyz_m": [0.6, 0.2, 1.0]},
        ],
    }


@pytest.fixture(scope="module")
def epic_rig() -> Rig:
    return Rig.from_mapping(epic_rig_document())


@pytest.fixture(scope="module")
def epic_session(epic_rig: Rig, tmp_path_factory: pytest.TempPathFactory) -> Path:
    """One measured 5.2 session: 7 outputs x 2 seats, fake backend, no hardware."""
    from minirew.session import run_measurement

    root = tmp_path_factory.mktemp("epic-session")
    report = run_measurement(epic_rig, "fake", root=root, run_id="epic")
    assert report.ok, f"the epic session did not measure cleanly: {report.counts}"
    return report.root


@pytest.fixture(scope="module")
def epic_plan(epic_session: Path):
    """The plan every clause of the epic sentence is read out of."""
    return plan_from_session(epic_session, stamp=STAMP)


@pytest.fixture(scope="module")
def plan_to_l(epic_session: Path):
    """The same plan with the reference rig's own convention named: align to L."""
    return plan_from_session(epic_session, delay_reference="L", stamp=STAMP)


def optimize_argv(session: Path, out: Path, *extra: str) -> list[str]:
    return [
        "optimize",
        "--session",
        str(session),
        "--out",
        str(out),
        "--no-plots",
        "--stamp",
        STAMP,
        *extra,
    ]


# --------------------------------------------------------------------------------------------
# "it outputs per-channel PEQ biquads, per-channel delays and gains, a bass-management plan,
#  and a predicted post-EQ response"
# --------------------------------------------------------------------------------------------


class TestOnePlanEveryDecision:
    def test_every_measured_output_is_in_the_plan(self, epic_plan, epic_rig: Rig) -> None:
        assert sorted(epic_plan.channel_names) == sorted(EPIC_CHANNELS)
        assert sorted(epic_plan.outputs) == sorted(
            spec.output for spec in epic_rig.enabled_channels
        ), "a plan that drops an output silently is a preset with a speaker missing"

    def test_every_output_carries_all_five_decisions(self, epic_plan) -> None:
        for entry in epic_plan.channels:
            assert entry.gain_db is not None, f"{entry.channel}: no trim"
            assert entry.delay_ms is not None, f"{entry.channel}: no delay"
            assert entry.delay_samples is not None, f"{entry.channel}: no device delay"
            assert entry.crossover.get("managed"), f"{entry.channel}: no crossover decision"
            assert entry.metrics, f"{entry.channel}: no fit metrics"
            for key in ("freqs", "measured_db", "target_db", "eq_db", "corrected_db"):
                assert entry.curves.get(key), f"{entry.channel}: no {key} curve"
            assert entry.measurements, f"{entry.channel}: does not say which files it came from"

    def test_the_prediction_is_published_and_improves_on_the_measurement(self, epic_plan) -> None:
        """The fourth clause of the sentence is a claim, so it has to be checkable per channel."""
        for entry in epic_plan.channels:
            before = entry.metrics["rms_before_db"]
            after = entry.metrics["rms_after_db"]
            assert after <= before + 1e-6, (
                f"{entry.channel}: predicted post-EQ error {after} dB is worse than the "
                f"measured {before} dB with {entry.n_filters} filters fitted"
            )
            assert len(entry.curves["corrected_db"]) == len(entry.curves["measured_db"])

    def test_the_pair_is_solved_and_says_so(self, epic_plan) -> None:
        multisub = epic_plan.multisub
        assert multisub is not None, "a two-sub rig must not fit its subs separately"
        front, back = epic_plan.by_channel("SubFront"), epic_plan.by_channel("SubBack")
        assert front.filters == back.filters, "the merged pair's PEQ belongs on both legs"
        assert multisub["reference"] in ("SubFront", "SubBack")
        assert multisub["cost"]["evaluations"] > 0, "the search cost is part of the answer"

    def test_the_document_survives_its_own_round_trip(self, epic_plan) -> None:
        """`report --plan` re-renders from the file alone, so the file has to hold the decisions."""
        read_back = OptimizerPlan.from_json_dict(epic_plan.to_json_dict())
        assert read_back.to_json_dict() == epic_plan.to_json_dict()
        assert read_back.timing == epic_plan.timing
        for before, after in zip(read_back.channels, epic_plan.channels, strict=True):
            assert (after.delay_ms, after.gain_db, after.filters) == (
                before.delay_ms,
                before.gain_db,
                before.filters,
            )

    def test_the_write_plan_carries_the_same_numbers_as_the_table(self, epic_plan) -> None:
        tables = {row["output"]: row for row in epic_plan.write_plan["channel"]}
        for entry in epic_plan.channels:
            row = tables[entry.output]
            assert row["gain_db"] == pytest.approx(entry.gain_db or 0.0, abs=0.051)
            assert row["delay_ms"] == pytest.approx(entry.delay_ms or 0.0, abs=0.051)
            assert len(row.get("peq") or ()) == entry.n_filters


# --------------------------------------------------------------------------------------------
# "all constrained so the result is safe on the Flex HT (headroom, 10 filters/channel)"
# --------------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def recorded_device() -> dict[str, Any]:
    return json.loads(FIXTURE_EXPECTED.read_text(encoding="utf-8"))["device"]


class TestSafeOnTheFlexHT:
    def test_ten_filters_per_output_is_a_ceiling_not_a_target(
        self, epic_plan, recorded_device: dict[str, Any]
    ) -> None:
        slots = int(recorded_device["peq_sections_per_output"])
        assert slots == 10
        for entry in epic_plan.channels:
            assert entry.n_filters <= slots, f"{entry.channel}: {entry.n_filters} filters"
        assert epic_plan.limits["max_filters_per_output"] == slots

    def test_nothing_boosts_under_the_shipped_policy(self, epic_plan) -> None:
        assert epic_plan.limits["cut_only"] is True
        totals = epic_plan.compute_totals()
        assert totals["total_boost_db"] == 0.0
        for entry in epic_plan.channels:
            assert entry.total_boost_db == 0.0, f"{entry.channel} boosts: {entry.filters}"

    def test_every_filter_sits_inside_the_declared_ranges(self, epic_plan) -> None:
        limits = AppConfig().optimizer
        for entry in epic_plan.channels:
            for item in entry.filters:
                reason = limits.reject_reason(
                    frequency_hz=item.freq_hz, gain_db=item.gain_db, q=item.q
                )
                assert reason is None, f"{entry.channel}: {item} - {reason}"

    def test_the_summed_budgets_hold_on_every_output(self, epic_plan) -> None:
        limits = AppConfig().optimizer
        for entry in epic_plan.channels:
            assert entry.total_boost_db <= limits.max_total_gain_db + 1e-9
            assert abs(entry.total_cut_db) <= limits.max_total_cut_db + 1e-9, entry.channel

    def test_bass_management_is_the_lr4_plan_the_config_prescribes(self, epic_plan) -> None:
        config = AppConfig()
        corners = epic_plan.bass_management["corners"]
        assert corners["C"] == pytest.approx(config.bass_management.center_hz)
        for name in ("L", "R", "SL", "SR", "SubFront", "SubBack"):
            assert corners[name] == pytest.approx(config.bass_management.crossover_hz), name
        checks = epic_plan.bass_management["checks"]
        assert checks["ok"], checks
        assert checks["worst_sum_error_db"] < 0.1, "the LR4 pair must sum flat"
        for entry in epic_plan.channels:
            assert entry.crossover["family"] == config.bass_management.family
            assert entry.crossover["order"] == config.bass_management.order
            assert entry.crossover["lowpass"]["type"] == "LRLPF_4"
            assert entry.crossover["highpass"]["type"] == "LRHPF_4"

    def test_the_headroom_block_budgets_every_output_the_preset_writes(self, epic_plan) -> None:
        rows = {row["output"]: row for row in epic_plan.headroom["channels"]}
        assert set(rows) == set(epic_plan.outputs)
        for row in rows.values():
            assert {"worst_case_dbfs", "margin_db", "risk", "stages"} <= set(row)
            stages = {stage["kind"] for stage in row["stages"]}
            assert {"source", "bass-management", "peq", "merge", "trim"} <= stages, (
                "the budget has to walk the whole path, not the part of it that was fitted"
            )
        if not epic_plan.headroom.get("ok", True):
            assert epic_plan.warnings, "a short budget has to be in the plan's own warnings too"

    def test_every_delay_is_a_whole_sample_inside_the_device_range(
        self, epic_plan, recorded_device: dict[str, Any]
    ) -> None:
        rate = epic_plan.samplerate_hz
        low, high = DEFAULT_DELAY_RANGE_MS
        for entry in epic_plan.channels:
            assert entry.delay_ms is not None and entry.delay_samples is not None
            assert entry.delay_samples == round(entry.delay_ms * rate / 1000.0)
            assert low <= entry.delay_ms <= high
        assert recorded_device["samplerate_hz"] == rate


# --------------------------------------------------------------------------------------------
# the seam this pass closed: one convention for "what is the delay relative to"
# --------------------------------------------------------------------------------------------


class TestThePlanTimesToWhatTheOperatorNamed:
    def test_the_default_fallback_is_stated_not_silent(self, epic_plan) -> None:
        timing = epic_plan.timing
        assert timing["schema"] == TIMING_SCHEMA
        assert timing["reference_source"] == "earliest_arrival"
        assert timing["headroom_source"] == "default"
        assert timing["headroom_ms"] == pytest.approx(DEFAULT_HEADROOM_MS)
        # The fallback is "the first one to arrive", so the reference speaker is the channel
        # sitting at exactly the applied offset - and on this layout that is *not* L.
        at_the_offset = [
            entry.channel
            for entry in epic_plan.channels
            if abs((entry.delay_ms or 0.0) - timing["applied_offset_ms"]) < 5e-4
        ]
        assert timing["reference"] in at_the_offset
        assert timing["reference"] != "L", (
            "this rig is built so the first arrival is not L; if that changed, the seam this "
            "class exists to pin has stopped being visible here"
        )

    def test_a_named_reference_is_recorded_as_named(self, plan_to_l) -> None:
        assert plan_to_l.timing["reference"] == "L"
        assert plan_to_l.timing["reference_source"] == "named"

    def test_the_plan_and_the_delay_table_agree_when_given_the_same_convention(
        self, epic_session: Path, plan_to_l, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """`optimize --delay-reference L` and `delays --reference L` must be one answer.

        That agreement is the whole point of the flag: the plan is what gets written to the box,
        the delay table is what the operator reads, and before this they could not be given the
        same reference speaker. The sub legs need the pair's own two numbers as well, because the
        plan times the merged pair (the MSO step) and `delays` will not invent one - which is
        itself the rule that stops MSO's answer being overwritten by a re-align.
        """
        merge = plan_to_l.timing["sub_merge"]
        code, out, err = run_cli(
            "--json",
            "delays",
            "--root",
            str(epic_session.parent),
            "--run-id",
            epic_session.name,
            "--reference",
            "L",
            "--headroom-ms",
            str(DEFAULT_HEADROOM_MS),
            "--sub-front",
            str(merge["front"]),
            "--sub-rear",
            str(merge["rear"]),
            "--sub-relative-delay",
            str(merge["relative_delay_ms"]),
            "--sub-merged-offset",
            str(merge["merged_offset_ms"]),
            capsys=capsys,
        )
        assert code == 0, err
        table = json.loads(out)
        assert table["reference"] == "L"
        delays = {row["channel"]: row["delay_ms"] for row in table["channels"]}
        samples = table["output_samples"]
        assert sorted(delays) == sorted(plan_to_l.channel_names)
        for entry in plan_to_l.channels:
            # The plan publishes its numbers on a 3-decimal grid (report._round's "ms" kind)
            # and the delay table keeps 4, so "one answer" means one answer at the plan's own
            # resolution: 1.1 us of slack, a nineteenth of a 48 kHz sample (20.8 us).
            assert entry.delay_ms == pytest.approx(delays[entry.channel], abs=1.1e-3), (
                f"{entry.channel}: plan {entry.delay_ms} ms, `delays` {delays[entry.channel]} ms"
            )
            assert entry.delay_samples == samples[entry.channel]
        assert plan_to_l.timing["seat"] == table["position"]

    def test_the_pair_solve_is_the_only_thing_that_moves_the_sub_legs(
        self, epic_session: Path, plan_to_l, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Without the pair's numbers, `delays` times the subs as measured - and says so.

        The difference is not a disagreement between the two surfaces; it is the MSO step, and a
        reader who wants the table to match the plan has to hand it the plan's pair. Refusing to
        time a pair from two separate legs is what protects a solved sub delay from a re-align.
        """
        code, out, err = run_cli(
            "--json",
            "delays",
            "--root",
            str(epic_session.parent),
            "--run-id",
            epic_session.name,
            "--reference",
            "L",
            capsys=capsys,
        )
        assert code == 0, err
        table = json.loads(out)
        assert not table.get("sub_merge"), "no pair was asked for, none was invented"
        plain = {row["channel"]: row["delay_ms"] for row in table["channels"]}
        merged = {entry.channel: entry.delay_ms for entry in plan_to_l.channels}
        for name in ("L", "R", "C", "SL", "SR"):
            assert plain[name] == pytest.approx(merged[name], abs=1.1e-3)
        solved = float(plan_to_l.timing["sub_merge"]["relative_delay_ms"])
        measured = plain["SubBack"] - plain["SubFront"]
        assert abs(solved - measured) > 0.05, (
            "the pair solve is what moves the sub legs; if the two columns agree here, this "
            "test has stopped proving the plan and the table differ for a reason"
        )
        assert merged["SubBack"] - merged["SubFront"] == pytest.approx(solved, abs=1.1e-3)

    def test_the_reserve_moves_every_output_by_exactly_that_much(self, epic_session: Path) -> None:
        twelve = plan_from_session(epic_session, delay_reference="L", stamp=STAMP)
        twenty = plan_from_session(
            epic_session, delay_reference="L", delay_headroom_ms=20.0, stamp=STAMP
        )
        assert twenty.timing["headroom_source"] == "named"
        assert twenty.timing["applied_offset_ms"] == pytest.approx(20.0)
        for before, after in zip(twelve.channels, twenty.channels, strict=True):
            assert after.delay_ms - before.delay_ms == pytest.approx(8.0, abs=1e-6), before.channel
            assert after.delay_ms >= 0.0 and before.delay_ms >= 0.0

    def test_the_config_section_is_the_default_and_the_flag_beats_it(
        self, epic_session: Path
    ) -> None:
        from_config = plan_from_session(
            epic_session, config=AppConfig.from_toml('[delays]\nreference = "L"\n'), stamp=STAMP
        )
        assert from_config.timing["reference"] == "L"
        assert from_config.timing["reference_source"] == "named"
        both = plan_from_session(
            epic_session,
            config=AppConfig.from_toml('[delays]\nreference = "L"\n'),
            delay_reference="C",
            stamp=STAMP,
        )
        assert both.timing["reference"] == "C", "the flag is an override, not a second opinion"

    def test_an_unknown_reference_speaker_is_refused(
        self, epic_session: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, _out, err = run_cli(
            *optimize_argv(epic_session, tmp_path / "out", "--delay-reference", "Tower"),
            capsys=capsys,
        )
        assert code == 2
        assert "Tower" in err

    def test_a_negative_reserve_is_refused(
        self, epic_session: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, _out, err = run_cli(
            *optimize_argv(epic_session, tmp_path / "out", "--delay-headroom-ms", "-1"),
            capsys=capsys,
        )
        assert code == 2
        assert "head-room" in err

    def test_a_rew_import_refuses_a_knob_it_cannot_honour(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A REW export is a curve, not a measurement: there is nothing to time-align.

        The flag is refused rather than ignored, because an operator who typed it meant it.
        """
        code, _out, err = run_cli(
            "optimize",
            "--from-rew",
            str(REPO / "tests" / "fixtures" / "rew"),
            "--out",
            str(tmp_path / "out"),
            "--no-plots",
            "--delay-reference",
            "SubFront",
            capsys=capsys,
        )
        assert code == 2
        assert "no impulse response" in err

    def test_the_written_report_says_which_speaker_is_the_zero_point(
        self, epic_session: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        out = tmp_path / "artifacts"
        code, _stdout, err = run_cli(
            *optimize_argv(epic_session, out, "--delay-reference", "L"), capsys=capsys
        )
        assert code == 0, err
        text = (out / "report.md").read_text(encoding="utf-8")
        section = text.split("## Time alignment", 1)[1].split("##", 1)[0]
        assert "`L`" in section and "the operator named it" in section
        assert "merged pair" in section, "the pair's own relative delay belongs in the section"
        document = json.loads((out / "plan.json").read_text(encoding="utf-8"))
        assert document["timing"]["reference"] == "L"

    def test_the_api_carries_the_same_convention(self, client: Any) -> None:
        """A remote plan under a convention has to be that plan, not the fallback one."""
        started = client.post(
            "/api/sessions",
            headers=bearer(),
            json={
                "run_id": "timing-api",
                "channels": ["L", "R"],
                "positions": ["mlp"],
                "kinds": ["ir"],
            },
        )
        assert started.status_code == 202, started.text
        client.app.state.hub.wait("timing-api", timeout=180.0)  # type: ignore[attr-defined]
        detail = client.get("/api/sessions/timing-api", headers=bearer()).json()
        assert detail["status"] == "completed", detail

        plain = client.post(
            "/api/optimize",
            headers=bearer(),
            json={"session_id": "timing-api", "plots": False},
        )
        assert plain.status_code == 201, plain.text
        named = client.post(
            "/api/optimize",
            headers=bearer(),
            json={
                "session_id": "timing-api",
                "plots": False,
                "delay_reference": "R",
                "delay_headroom_ms": 18.0,
            },
        )
        assert named.status_code == 201, named.text
        assert plain.json()["plan"]["timing"]["reference_source"] == "earliest_arrival"
        timing = named.json()["plan"]["timing"]
        assert timing["reference"] == "R" and timing["reference_source"] == "named"
        assert timing["headroom_ms"] == pytest.approx(18.0)
        assert named.json()["request"]["delay_reference"] == "R"

    def test_the_request_model_refuses_a_reserve_it_cannot_apply(self, client: Any) -> None:
        response = client.post(
            "/api/optimize",
            headers=bearer(),
            json={"session_id": "whatever", "delay_headroom_ms": -5.0},
        )
        assert response.status_code == 422, response.text


# --------------------------------------------------------------------------------------------
# the documents that own these names
# --------------------------------------------------------------------------------------------


def _optimize_flags() -> set[str]:
    subparsers = next(
        action
        for action in build_parser()._actions  # noqa: SLF001 - argparse offers no public hook
        if isinstance(action, argparse._SubParsersAction)  # noqa: SLF001
    )
    return {
        option
        for action in subparsers.choices["optimize"]._actions  # noqa: SLF001
        for option in action.option_strings
    }


class TestTheDocsSaySo:
    def test_the_two_flags_are_real_flags_of_the_plan_command(self) -> None:
        assert {"--delay-reference", "--delay-headroom-ms"} <= _optimize_flags()

    def test_the_plan_documentation_owns_the_flags_and_the_block(self) -> None:
        text = (REPO / "docs" / "optimizer-report.md").read_text(encoding="utf-8")
        for needle in (
            "`--delay-reference CHANNEL`, `--delay-headroom-ms MS`",
            "`timing`",
            "minirew-timing/1",
            "`## Time alignment`",
        ):
            assert needle in text, f"docs/optimizer-report.md must name {needle!r}"

    def test_the_delay_documentation_names_all_three_surfaces(self) -> None:
        text = (REPO / "docs" / "delay-alignment.md").read_text(encoding="utf-8")
        for needle in (
            "`[delays] reference`",
            "optimize --delay-reference",
            "--delay-headroom-ms",
            "earliest_arrival",
        ):
            assert needle in text, f"docs/delay-alignment.md must name {needle!r}"

    def test_the_api_page_names_the_two_fields(self) -> None:
        text = (REPO / "docs" / "api.md").read_text(encoding="utf-8")
        assert "`delay_reference`, `delay_headroom_ms`" in text

    def test_the_example_config_carries_the_section(self) -> None:
        example = (REPO / "configs" / "minirew.example.toml").read_text(encoding="utf-8")
        assert "[delays]" in example
        assert AppConfig.from_toml(example).delays.headroom_ms == pytest.approx(DEFAULT_HEADROOM_MS)
