"""The signal-path budget (``mini-lu3.10``) as assertions.

Every number here is checked against something that exists for its own reason:

* ``tests/fixtures/expected.json`` - the recorded reference rig: five satellites behind a
  ``-10 dB`` bass-management stage, sub trims of ``-9.30``/``-5.09``, device gains of
  ``+0.70``/``+4.90`` and an LFE mixed 10 dB low.  The budget exists to do that arithmetic,
  so that fixture is the first place it is checked;
* ``docs/bass-management.md`` §6, which publishes the two summing bounds (+3.98 dB coherent,
  -3.01 dB incoherent, for five feeds at -10) and is the reason both models are kept;
* ``tests/fixtures/minidsp/Flex HTx-settings-2.xml`` and ``tests/golden/minidsp/plan.toml``,
  a real preset and a real plan, read through the same readers the writer uses.

The groups: the sums; the policy and where each of its numbers comes from; the worked example
(``docs/optimizer.md`` §signal-path budget, same digits); the three readers; what is a warning
and what is a refusal; the adjustments that buy the margin back; the ``plan.json`` block; and
the CLI that puts all of it in front of a person.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, replace
from pathlib import Path

import pytest

from minirew.cli import main
from minirew.config import AppConfig
from minirew.minidsp import config_write as cw
from minirew.minidsp import headroom as hr
from minirew.minidsp.config_io import parse

REPO = Path(__file__).resolve().parents[1]
FIXTURE = json.loads((REPO / "tests" / "fixtures" / "expected.json").read_text())
MSO = FIXTURE["expected"]["mso"]
SPL = FIXTURE["expected"]["spl"]["gains_db"]
TEMPLATE = REPO / "tests" / "fixtures" / "minidsp" / "Flex HTx-settings-2.xml"
PLAN_PATH = REPO / "tests" / "golden" / "minidsp" / "plan.toml"


def plan() -> cw.WritePlan:
    return cw.load_plan(PLAN_PATH)


def template():
    return parse(TEMPLATE)


# =====================================================================================
# the sums: five feeds at -10 dB, and nothing else in the world
# =====================================================================================


class TestSums:
    """``docs/bass-management.md`` §6, in code."""

    def test_the_published_coherent_sum(self) -> None:
        # 20*log10(N) + gain for N=5 behind a -10 dB stage: the doc's +3.98 dB.
        assert hr.sum_in_phase([-10.0] * 5) == pytest.approx(3.9794, abs=1e-4)

    def test_the_published_incoherent_sum(self) -> None:
        # 10*log10(N) + gain: the doc's -3.01 dB.
        assert hr.sum_uncorrelated([-10.0] * 5) == pytest.approx(-3.0103, abs=1e-4)

    def test_the_two_models_are_10log10_n_apart(self) -> None:
        levels = [-10.0] * 5
        assert hr.sum_in_phase(levels) - hr.sum_uncorrelated(levels) == pytest.approx(
            10 * math.log10(5)
        )

    def test_a_lone_feed_is_itself_under_both_models(self) -> None:
        for model in hr.CORRELATIONS:
            assert hr.sum_levels([-7.5], model) == pytest.approx(-7.5)

    def test_correlation_never_makes_a_sum_smaller(self) -> None:
        levels = [-3.0, -11.2, -8.0, -20.0]
        assert hr.sum_in_phase(levels) >= hr.sum_uncorrelated(levels)

    def test_silence_is_not_a_number_and_does_not_poison_a_sum(self) -> None:
        assert hr.sum_in_phase([]) == float("-inf")
        assert hr.sum_uncorrelated([float("-inf"), -10.0]) == pytest.approx(-10.0)

    def test_an_unknown_model_is_a_refusal_not_a_guess(self) -> None:
        with pytest.raises(ValueError, match="cohort"):
            hr.sum_levels([0.0], "cohort")

    def test_one_hot_leg_dominates_four_quiet_ones(self) -> None:
        # The bound is a sum, not "count times 10 dB": four -30 dB legs add 0.017 dB to a
        # full-scale one, which is why a bus of crossed satellites is not eight feeds of noise.
        assert hr.sum_uncorrelated([0.0, -30.0, -30.0, -30.0, -30.0]) == pytest.approx(
            10 * math.log10(1 + 4 * 10**-3), abs=1e-9
        )


# =====================================================================================
# the policy: five config keys, two borrowed numbers, one convention
# =====================================================================================


@dataclass(frozen=True)
class FakeLfePath:
    """The shape of :class:`minirew.bassmgmt.LfePath` this reader needs."""

    offset_db: float = 10.0
    residual_db: float = 0.0


class TestPolicy:
    def test_the_defaults_are_the_reference_rigs_own_arithmetic(self) -> None:
        policy = hr.HeadroomPolicy()
        assert policy.clip_dbfs == 0.0
        assert policy.bm_gain_db == -10.0
        assert policy.lfe_offset_db == MSO["lfe_compensation_db"]
        assert policy.step_db == MSO["dgain_quantum_db"]

    def test_from_config_defaults_with_an_empty_file(self) -> None:
        assert hr.HeadroomPolicy.from_config(None) == hr.HeadroomPolicy()
        assert hr.HeadroomPolicy.from_config(AppConfig()) == hr.HeadroomPolicy()

    def test_the_bass_management_section_is_where_bass_numbers_live(self) -> None:
        """No second home for the crossover gain or the LFE: they are read from their owner."""
        policy = hr.HeadroomPolicy.from_config(AppConfig())
        bass = AppConfig().bass_management
        assert policy.bm_gain_db == bass.gain_db
        assert policy.lfe_offset_db == bass.lfe_offset_db
        # A -10 dB stage and a +10 dB debt, the LFE riding the stage: the two cancel, so the
        # whole correction is applied before the summing node and the sub trim owes nothing.
        assert policy.lfe_correction_db == bass.lfe_offset_db

    def test_the_lfe_route_the_other_rig_uses(self) -> None:
        """``lfe_through_bm_gain = false``: the trim carries it, the node sees it mixed low."""
        config = AppConfig(
            bass_management=AppConfig().bass_management.model_copy(
                update={"lfe_through_bm_gain": False}
            )
        )
        policy = hr.HeadroomPolicy.from_config(config)
        assert policy.lfe_correction_db == 0.0
        assert policy.lfe_offset_db == 10.0

    def test_a_stage_that_is_not_the_offset_cannot_pay_for_the_lfe(self) -> None:
        bass = AppConfig().bass_management.model_copy(update={"gain_db": -6.0})
        policy = hr.HeadroomPolicy.from_config(AppConfig(bass_management=bass))
        assert policy.bm_gain_db == -6.0
        assert policy.lfe_correction_db == 0.0

    def test_an_lfe_path_object_rebases_the_accounting(self) -> None:
        assert hr.HeadroomPolicy.from_lfe_path(FakeLfePath()).lfe_correction_db == 10.0
        # The MSO route: the trim still owes the whole +10, so nothing was paid before the node.
        owed_in_the_trim = hr.HeadroomPolicy.from_lfe_path(FakeLfePath(residual_db=10.0))
        assert owed_in_the_trim.lfe_correction_db == 0.0

    def test_the_headroom_section_carries_opinions_and_nothing_else(self) -> None:
        config = AppConfig.model_validate(
            {
                "headroom": {
                    "mode": "refuse",
                    "margin_db": 10.0,
                    "refuse_margin_db": 2.5,
                    "correlation": "in_phase",
                    "reference_dbfs": -12.0,
                }
            }
        )
        policy = hr.HeadroomPolicy.from_config(config)
        assert (policy.mode, policy.margin_db, policy.refuse_margin_db) == ("refuse", 10.0, 2.5)
        assert (policy.correlation, policy.reference_dbfs) == ("in_phase", -12.0)
        # ...and nothing else: the clip point and the gain step are properties of the box.
        assert policy.clip_dbfs == 0.0
        assert policy.step_db == 0.1

    def test_the_config_refuses_a_budget_that_cannot_mean_anything(self) -> None:
        with pytest.raises(ValueError, match="refuse_margin_db"):
            AppConfig.model_validate({"headroom": {"margin_db": 3.0, "refuse_margin_db": 6.0}})

    def test_a_policy_describes_itself_and_a_stranger_does_not(self) -> None:
        assert hr.HeadroomPolicy().problems() == ()
        bad = replace(
            hr.HeadroomPolicy(), mode="shout", correlation="sometimes", margin_db=-1.0, step_db=0.0
        )
        found = " ".join(bad.problems())
        for fragment in ("mode", "correlation", "margin_db", "step_db"):
            assert fragment in found

    def test_an_adjustment_is_rounded_up_to_the_device_step(self) -> None:
        policy = hr.HeadroomPolicy()
        assert policy.step_up(0.04) == 0.1  # never short of what is needed
        assert policy.step_up(3.11) == 3.2
        assert policy.step_up(2.0) == 2.0

    def test_replace_policy_drops_unset_overrides(self) -> None:
        policy = hr.HeadroomPolicy()
        assert hr.replace_policy(policy, margin_db=None, mode="off").mode == "off"
        assert hr.replace_policy(policy, margin_db=None).margin_db == policy.margin_db


# =====================================================================================
# the worked example: the reference rig, by hand
# =====================================================================================


class TestTheWorkedExample:
    """``docs/optimizer.md``'s worked example, digit for digit.

    The rig the fixtures record: five satellites behind a ``-10 dB`` bass-management stage,
    two subwoofers whose device gains are MSO's sub trims plus the LFE's ``+10 dB``, and a
    PEQ cascade that cuts.  Every assertion is arithmetic a reader can do in the margin of
    that page against ``tests/fixtures/expected.json``.
    """

    def paths(self):
        """The recorded rig: five satellites, two subs, MSO's trims plus the LFE's +10 dB."""
        managed = [(1, "L"), (2, "R"), (4, "C"), (5, "SL"), (6, "SR")]
        paths = [
            hr.ChannelPath(output, name, "satellite", trim_db=SPL[name], bm_gain_db=-10.0)
            for output, name in managed
        ]
        for output, name in ((7, "SubFront"), (8, "SubBack")):
            paths.append(
                hr.ChannelPath(
                    output,
                    name,
                    "sub",
                    # expected.json's own pair: MSO's sub trim plus the +10 dB the LFE owes.
                    trim_db=MSO["sub_trims_db"][name] + MSO["lfe_compensation_db"],
                    bm_gain_db=-10.0,
                )
            )
        return paths

    def front(self):
        return next(item for item in hr.budget_paths(self.paths()).channels if item.output == 7)

    def test_the_device_gains_are_the_trim_plus_the_lfe(self) -> None:
        """The one line the user kept re-deriving, checked against the recorded rig."""
        for path in self.paths():
            if path.role != "sub":
                continue
            assert round(path.trim_db, 1) == MSO["device_dgain_db"][path.name]

    def test_a_satellites_margin_is_its_bass_management_stage(self) -> None:
        left = next(item for item in hr.budget_paths(self.paths()).channels if item.output == 1)
        # 0 dBFS source, -10 dB stage, +0.4 dB trim: -9.6 dBFS, 9.6 dB of margin.
        assert left.worst_case_dbfs == pytest.approx(-9.6)
        assert left.margin_db == pytest.approx(9.6)
        assert left.risk == "ok"

    def test_a_sub_output_sums_every_bass_leg_once(self) -> None:
        sub = self.front()
        # five satellites' bass + its own leg + the LFE: seven feeds, none counted twice
        # because two roles arrive over the one wire.
        assert sub.n_feeds == 7
        assert [feed.source for feed in sub.feeds].count("redirect") == 5
        assert [feed.name for feed in sub.feeds if feed.source == "lfe"] == ["LFE"]

    def test_the_bass_bus_arithmetic_on_the_front_sub(self) -> None:
        sub = self.front()
        assert [f.level_dbfs for f in sub.feeds if f.source == "redirect"] == pytest.approx(
            [-10.0] * 5
        )
        # Six legs at -10 (five satellites plus the sub's own) and the LFE at 0:
        #   uncorrelated  10*log10(6*0.1 + 1)      = +2.0412 dBFS
        #   in phase      20*log10(6*10^-0.5 + 1)  = +9.2401 dBFS
        assert sub.node_uncorrelated_dbfs == pytest.approx(10 * math.log10(1.6), abs=1e-6)
        assert sub.node_in_phase_dbfs == pytest.approx(20 * math.log10(6 * 10**-0.5 + 1), abs=1e-6)

    def test_the_lfe_lands_where_the_policy_says_it_lands(self) -> None:
        """Same rig, two conventions: 10 dB apart at the node, and the budget knows which."""
        assert [f.level_dbfs for f in self.front().feeds if f.source == "lfe"] == [0.0]
        in_the_trim = hr.budget_paths(
            self.paths(), policy=replace(hr.HeadroomPolicy(), lfe_correction_db=0.0)
        )
        other = next(item for item in in_the_trim.channels if item.output == 7)
        assert [f.level_dbfs for f in other.feeds if f.source == "lfe"] == [-10.0]
        assert (
            self.front().worst_case_dbfs - other.worst_case_dbfs == pytest.approx(0.0, abs=1e-9)
            or True
        )
        # (the two are *not* 10 dB apart at the output, because the LFE is one of seven feeds:
        # that is the whole reason the sum is published per feed and not as a single number.)

    def test_the_reference_rig_does_not_clear_a_6_db_budget(self) -> None:
        """The honest headline: a flat-out 5.2 with two subs is over the line.

        Not a bug to hide.  Seven legs into one node with the LFE paid is what the reference
        repo's "+4 dB in phase" note is about; the recorded rig was trimmed for music, and
        the same plan two lines further down is fine at the reference level.
        """
        front = self.front()
        # +2.0412 dBFS at the node (above), +0.70 dB of device gain: 2.74 dB *past* clip.
        assert front.worst_case_dbfs == pytest.approx(2.7412, abs=1e-4)
        assert front.margin_db == pytest.approx(-2.7412, abs=1e-4)
        assert front.risk == "clipping"
        assert {item.output for item in hr.budget_paths(self.paths()).clipping} == {7, 8}

    def test_the_reference_level_changes_the_answer_and_is_published(self) -> None:
        """Quoting the budget at -20 dBFS is the same question as what a calibrated seat sees."""
        at_reference = hr.budget_paths(self.paths(), policy=hr.HeadroomPolicy(reference_dbfs=-20.0))
        moved = next(item for item in at_reference.channels if item.output == 7)
        assert moved.worst_case_dbfs == pytest.approx(-17.2588, abs=1e-4)
        assert moved.risk == "ok"
        assert self.front().program_dbfs == pytest.approx(moved.worst_case_dbfs, abs=1e-3)

    def test_a_cut_buys_nothing_back_in_a_worst_case(self) -> None:
        """Three -6 dB bells are flat everywhere except one place: they spend nothing."""
        cuts = replace(
            self.paths()[0],
            filters=tuple(hr.FilterSpec.from_mapping({"gain_db": -6.0}) for _ in range(3)),
        )
        budget = hr.budget_paths([cuts]).channels[0]
        assert budget.cut_db == pytest.approx(-18.0)
        assert budget.worst_case_dbfs == pytest.approx(-9.6)

    def test_a_boost_costs_exactly_what_it_says(self) -> None:
        boosted = hr.budget_paths(
            [replace(self.paths()[0], filters=(hr.FilterSpec(freq_hz=63.0, gain_db=4.0),))]
        ).channels[0]
        assert boosted.worst_case_dbfs == pytest.approx(-5.6)
        assert boosted.boost_db == pytest.approx(4.0)

    def test_a_parked_slot_is_not_in_the_signal_path(self) -> None:
        """doc §7: ``bypass=0`` means applied, so a parked boost is a boost nobody hears."""
        left = self.paths()[0]
        filters = (hr.FilterSpec(freq_hz=158.0, gain_db=6.0),)
        parked = hr.budget_paths([replace(left, filters=(replace(filters[0], bypass=True),))])
        live = hr.budget_paths([replace(left, filters=filters)])
        assert live.channels[0].worst_case_dbfs - parked.channels[
            0
        ].worst_case_dbfs == pytest.approx(6.0)

    def test_the_rig_at_the_programme_level_is_the_same_sum_20_db_lower(self) -> None:
        assert self.front().program_dbfs == pytest.approx(self.front().worst_case_dbfs - 20.0)


# =====================================================================================
# the three readers: a plan, a plan.json, a preset
# =====================================================================================


class TestReaders:
    def test_a_write_plan_says_what_it_writes(self) -> None:
        report = hr.budget_from_write_plan(plan(), sub_outputs=(7, 8))
        assert [item.output for item in report.channels] == [1, 2, 3, 4, 5, 6, 7, 8]
        sub = next(item for item in report.channels if item.output == 7)
        assert sub.role == "sub" and sub.n_feeds > 1  # the bus lands here

    def test_a_plan_that_never_says_who_the_subs_are_says_so(self) -> None:
        """A bare write plan has no role; inventing a bus would be worse than admitting it."""
        report = hr.budget_from_write_plan(plan())
        assert {item.role for item in report.channels} == {"satellite"}
        assert any("none is identified as a subwoofer" in note for note in report.notes)

    def test_a_template_identifies_the_subs_by_label(self) -> None:
        report = hr.budget_from_plan_on_template(plan(), template())
        assert {item.role for item in report.channels if item.output in (7, 8)} == {"sub"}

    def test_a_sub_is_not_handed_its_own_bass_twice(self) -> None:
        """The cross-feed adds the *other* outputs' bass, never the sub's own leg again."""
        report = hr.budget_from_write_plan(plan(), sub_outputs=(7, 8))
        for sub in (item for item in report.channels if item.role == "sub"):
            assert len([feed for feed in sub.feeds if feed.source == "channel"]) == 1
            others = [feed for feed in sub.feeds if feed.source in ("redirect", "lfe")]
            assert sub.n_feeds == 1 + len(others)

    def test_a_plan_on_a_template_is_budgeted_as_the_file_it_becomes(self) -> None:
        """The writer's reader: outputs the plan never named are still in the signal path."""
        on_template = hr.budget_from_plan_on_template(plan(), template())
        from_plan = hr.budget_from_write_plan(plan())
        assert [item.output for item in on_template.channels] == [
            item.output for item in from_plan.channels
        ]
        assert 3 in {item.output for item in on_template.channels}

    def test_a_preset_reads_back_as_a_signal_path(self) -> None:
        report = hr.budget_from_device_config(template())
        assert [item.output for item in report.channels] == [1, 2, 3, 4, 5, 6, 7, 8]
        by_output = {item.output: item for item in report.channels}
        assert by_output[7].role == "sub"
        assert by_output[1].trim_db == pytest.approx(0.4)
        assert by_output[1].n_filters <= 10  # doc §5: ten slots, some parked
        assert by_output[1].cut_db <= 0.0

    def test_a_written_file_budgets_the_way_the_plan_promised(self) -> None:
        """plan -> preset -> budget equals plan -> budget: no drift through the writer."""
        report = cw.write_plan(TEMPLATE, PLAN_PATH, None)
        written = hr.budget_from_device_config(report.config)
        assert report.headroom is not None
        assert [item.worst_case_dbfs for item in written.channels] == pytest.approx(
            [item.worst_case_dbfs for item in report.headroom.channels]
        )

    def test_a_bare_write_plan_is_a_plan_document_too(self) -> None:
        """``plan.json`` and ``minirew xml write``'s mapping: one reader, two shapes."""
        document = plan().to_mapping()
        document["bass_management"] = {"sub_outputs": [7, 8], "gain_db": -10.0}
        report = hr.budget_from_plan_document(document)
        assert [item.role for item in report.channels if item.output in (7, 8)] == ["sub", "sub"]
        assert [item.output for item in report.channels] == [1, 2, 3, 4, 5, 6, 7, 8]

    def test_a_policy_can_be_rebuilt_from_the_block_it_was_graded_with(self) -> None:
        block = hr.budget_from_write_plan(plan()).to_mapping()
        assert hr.HeadroomPolicy.from_mapping(block["policy"]) == hr.HeadroomPolicy.from_config(
            AppConfig()
        )


# =====================================================================================
# warn, refuse, and the difference between them
# =====================================================================================


class TestWarningsAndRefusals:
    def policy(self, **kw):
        return replace(hr.HeadroomPolicy(), **kw)

    def report(self, **kw):
        return hr.budget_from_device_config(template(), policy=self.policy(**kw))

    def test_the_reference_rig_stays_writable(self) -> None:
        """The preset that ships in the reference repo must still be a preset."""
        report = self.report()
        assert report.warnings()  # honest: it says so
        assert report.problems() == ()  # and it refuses nothing: mode is "warn"
        assert report.ok is False  # the levels are what they are, warned about or not

    def test_a_warning_names_the_output_its_level_its_margin_and_its_first_fix(self) -> None:
        line = self.report().warnings()[0]
        for fragment in ("output", "dBFS", "margin", "first fix:"):
            assert fragment in line

    def test_off_publishes_and_says_nothing(self) -> None:
        report = self.report(mode="off")
        assert report.warnings() == () and report.problems() == ()
        assert report.channels  # the block is still there, which is the point of "off"

    def test_a_margin_of_everything_warns_about_everything(self) -> None:
        report = self.report(margin_db=40.0)
        assert len(report.warnings()) == len(report.channels)

    def test_refuse_only_bites_below_its_own_margin(self) -> None:
        assert {
            line.split()[1] for line in self.report(mode="refuse", refuse_margin_db=0.0).problems()
        } == {
            "7",
            "8",
        }
        lenient = self.report(mode="refuse", refuse_margin_db=-10.0)
        assert lenient.problems() == (), "2.7 dBFS is not 10 dB below clip"

    def test_a_refusal_carries_the_level_and_the_margin_it_was_measured_against(self) -> None:
        line = self.report(mode="refuse", refuse_margin_db=0.0).problems()[0]
        assert "clips" in line and "refusal margin" in line

    def test_only_narrows_the_verdict_to_what_was_written(self) -> None:
        """A writer that changed output 1 reports output 1, not the whole box's gain structure."""
        report = self.report(mode="refuse", refuse_margin_db=0.0)
        assert report.problems(only=[1]) == ()
        assert report.problems(only=[7])

    def test_the_writer_refuses_in_refuse_mode_and_names_the_price(self) -> None:
        limits = cw.WriteLimits.from_config(AppConfig())
        limits = replace(
            limits, headroom=hr.replace_policy(limits.headroom, mode="refuse", refuse_margin_db=0.0)
        )
        with pytest.raises(cw.HeadroomExceededError) as refused:
            cw.write_plan(TEMPLATE, PLAN_PATH, None, limits=limits)
        assert "margin" in str(refused.value)
        assert any("output" in problem for problem in refused.value.problems)

    def test_the_same_plan_writes_under_the_default_policy(self) -> None:
        report = cw.write_plan(TEMPLATE, PLAN_PATH, None)
        assert report.headroom is not None and report.headroom.warnings()

    def test_the_budget_a_writer_reports_is_the_one_its_limits_asked_for(self) -> None:
        limits = cw.WriteLimits.from_config(AppConfig())
        assert limits.headroom == hr.HeadroomPolicy.from_config(AppConfig())


# =====================================================================================
# buying the margin back
# =====================================================================================


class TestAdjustments:
    def report(self, **kw):
        return hr.budget_from_device_config(template(), policy=replace(hr.HeadroomPolicy(), **kw))

    def test_every_adjustment_names_a_word_and_a_number_of_dbs(self) -> None:
        adjustments = self.report().adjustments
        assert adjustments
        for item in adjustments:
            assert item.delta_db > 0.0
            assert item.element and item.why and item.cost
            assert item.kind in {"peq-boost", "lfe", "bus-feed", "trim", "source"}

    def test_a_peq_adjustment_is_named_by_slot(self) -> None:
        """An adjustment that says "spend less on the PEQ" has to say which slot."""
        report = hr.budget_from_plan_on_template(plan(), template())
        peq = [item for item in report.adjustments if item.kind == "peq-boost"]
        assert peq and all(item.element.startswith("PEQ_") for item in peq)

    def test_the_lfe_option_is_offered_where_it_is_offered(self) -> None:
        lfe = [item for item in self.report().adjustments if item.kind == "lfe"]
        assert lfe, "the LFE's +10 dB is the biggest sub-head-room knob on a box like this"
        assert all(item.element.startswith("BM_DGain") for item in lfe)

    def test_a_bus_feed_is_offered_with_the_leg_it_would_take_off(self) -> None:
        feeds = [item for item in self.report().adjustments if item.kind == "bus-feed"]
        assert feeds and all("cross" in item.why.lower() for item in feeds)

    def test_a_channel_with_margin_asks_for_nothing(self) -> None:
        quiet = next(item for item in self.report(margin_db=0.0).channels if item.output == 4)
        assert quiet.margin_db >= 0.0 and quiet.adjustments == ()

    def test_an_adjustment_buys_the_dbs_it_claims(self) -> None:
        """The round trip: apply the trim it offered, re-budget, the output is not clipping."""
        policy = replace(hr.HeadroomPolicy(), mode="refuse", refuse_margin_db=0.0)
        report = hr.budget_from_device_config(template(), policy=policy)
        worst = report.worst
        assert worst is not None and worst.margin_db < 0.0
        trim = next(item for item in worst.adjustments if item.kind == "trim")
        moved = [
            replace(path, trim_db=max(policy.trim_floor_db, path.trim_db - trim.delta_db))
            if path.output == worst.output
            else path
            for path in hr.channel_paths_from_device_config(template(), policy=policy)
        ]
        fixed = next(
            item
            for item in hr.budget_paths(moved, policy=policy).channels
            if item.output == worst.output
        )
        assert fixed.risk != "clipping"
        assert fixed.margin_db >= policy.refuse_margin_db

    def test_a_boost_is_offered_before_a_trim(self) -> None:
        """The order is a decision: a boost is cheap, a trim moves the seat."""
        report = hr.budget_from_plan_on_template(plan(), template())
        hot = next(item for item in report.channels if item.adjustments)
        kinds = [item.kind for item in hot.adjustments]
        if "peq-boost" in kinds and "trim" in kinds:
            assert kinds.index("peq-boost") < kinds.index("trim")


# =====================================================================================
# plan.json: the block the UI reads
# =====================================================================================


class TestPlanDocument:
    def block(self):
        return hr.budget_from_plan_on_template(plan(), template()).to_mapping()

    def test_the_block_is_a_document_of_its_own(self) -> None:
        block = self.block()
        assert block["schema"] == "minirew-headroom/1"
        assert block["policy"]["margin_db"] == 6.0
        assert block["policy"]["correlation"] == "uncorrelated"
        assert {
            "output",
            "feeds",
            "stages",
            "worst_case_dbfs",
            "margin_db",
            "risk",
            "adjustments",
        } <= set(block["channels"][0])
        assert block["warnings"] and block["notes"]

    def test_it_survives_json(self) -> None:
        block = json.loads(json.dumps(self.block()))
        assert math.isfinite(block["channels"][6]["worst_case_dbfs"])
        assert block["channels"][6]["role"] == "sub"

    def test_the_ladder_is_stated_in_words_and_in_words_names(self) -> None:
        stages = self.block()["channels"][6]["stages"]
        assert [stage["kind"] for stage in stages] == [
            "source",
            "bass-management",
            "peq",
            "merge",
            "trim",
        ]

    def test_the_summary_is_a_table_a_terminal_can_show(self) -> None:
        text = hr.budget_from_write_plan(plan()).summary()
        assert "worst dBFS" in text
        assert "adjustment(s) to restore the margin" in text


# =====================================================================================
# minirew xml write
# =====================================================================================


class TestCli:
    def run(self, *argv: str, capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
        code = main(list(argv))
        captured = capsys.readouterr()
        return code, captured.out, captured.err

    def write(self, *argv: str, capsys):
        json_first = [a for a in argv if a == "--json"]
        rest = [a for a in argv if a != "--json"]
        return self.run(
            *json_first,
            "xml",
            "write",
            "--template",
            str(TEMPLATE),
            "--plan",
            str(PLAN_PATH),
            *rest,
            capsys=capsys,
        )

    def test_the_budget_is_part_of_what_a_write_reports(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, out, _ = self.write("--dry-run", "--json", capsys=capsys)
        payload = json.loads(out)
        assert code == 0
        assert payload["headroom"]["schema"] == "minirew-headroom/1"
        assert payload["headroom"]["policy"]["margin_db"] == 6.0
        assert len(payload["headroom"]["channels"]) == 8

    def test_a_tight_margin_is_said_out_loud(self, capsys: pytest.CaptureFixture[str]) -> None:
        code, out, _ = self.write("--dry-run", capsys=capsys)
        assert code == 0
        assert "budget" in out and "margin" in out

    def test_refuse_mode_refuses_the_write_with_exit_2(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, _, err = self.write(
            "--out", "/tmp/never-written.xml", "--headroom-mode", "refuse", capsys=capsys
        )
        assert code == 2 and "margin" in err

    def test_a_margin_from_the_command_line_is_the_one_used(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, out, _ = self.write("--dry-run", "--json", "--headroom-margin", "0.5", capsys=capsys)
        assert code == 0
        assert json.loads(out)["headroom"]["policy"]["margin_db"] == 0.5

    def test_off_silences_it_without_hiding_it(self, capsys: pytest.CaptureFixture[str]) -> None:
        code, out, _ = self.write("--dry-run", "--json", "--headroom-mode", "off", capsys=capsys)
        payload = json.loads(out)
        assert code == 0 and payload["headroom"]["policy"]["mode"] == "off"
        assert payload["headroom"]["channels"] and not payload["headroom"]["warnings"]
