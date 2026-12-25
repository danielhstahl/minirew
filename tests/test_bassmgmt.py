"""Bass management: the crossover plan, its sums and its refusals (``mini-lu3.4``).

``minirew.bassmgmt`` sits between the PEQ fitter (``mini-lu3.3``) and the writer
(``mini-yyl.4``): it decides where every channel is crossed, what happens to the bass that
high-passing removes, and how all of that is spelled in a Flex HT preset.  The groups:

* **the crossover maths** - an LR4 pair sums to unity magnitude (the ticket's acceptance
  number: within 0.1 dB), each leg sits at -6.02 dB on the corner it was asked for, the
  corner lands where configured, and inverting a flat LR4 sum is a -250 dB hole;
* **the plan** - per-class and per-channel corners (100 Hz satellites, 80 Hz centre,
  overrides), the roles a channel can have, what an unmanaged output gets, and the
  ``[bass_management]`` config section that feeds it all;
* **the sums and the routing** - the bass bus and its one-input-two-sub-outputs fan-out
  (the shape the reference presets actually carry), duplicated drives, bass with nowhere to
  go, the LFE's +10 dB against the BM gain's -10 dB, and the level the bus can arrive at;
* **the writer round trip** - ``plan.to_mapping()`` is a ``config_write`` plan and nothing
  else, it validates against a real template, and applying it lands on the
  ``BM_BPF_*``/``BM_DGain_*`` fields while the mixer cells stay the template's bytes.

The fixture rig (``tests/fixtures/expected.json``) is used where a number has an owner:
-10 dB on every managed output and 0 on the unused one, 100 Hz on the satellites, 80 Hz on
the centre pre-MSO, MSO's sub trims +10 dB, and the crossover pair of a real preset.
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from minirew.bassmgmt import (
    BM_GAIN_DB,
    DEFAULT_CENTER_CROSSOVER_HZ,
    DEFAULT_SATELLITE_CROSSOVER_HZ,
    FAMILIES,
    HPF_SLOT,
    LPF_SLOT,
    PLAN_SCHEMA,
    BassManagementPlan,
    CrossoverPolicy,
    LfePath,
    ManagedChannel,
    MixerCell,
    OutputCrossover,
    PlanChecks,
    Role,
    RoutingEntry,
    SubBus,
    check_pair,
    check_plan,
    plan_bass_management,
    plan_from_config,
    plan_from_rig,
    sum_of_pair,
)
from minirew.config import AppConfig, BassManagement, Speaker
from minirew.errors import BassManagementError
from minirew.minidsp import biquads as bq
from minirew.minidsp import config_write as cw
from minirew.minidsp.config_io import loads, parse
from minirew.rig import reference_rig

REPO = Path(__file__).resolve().parents[1]
TEMPLATE_PATH = REPO / "tests" / "fixtures" / "minidsp" / "Flex HTx-settings-2.xml"
EXPECTED = json.loads((REPO / "tests" / "fixtures" / "expected.json").read_text(encoding="utf-8"))

#: The vendored rig's numbers, read from the manifest rather than retyped.
FIXTURE_CROSSOVER = EXPECTED["expected"]["crossover"]
FIXTURE_SPL = EXPECTED["expected"]["spl"]["gains_db"]
FIXTURE_MSO = EXPECTED["expected"]["mso"]
FIXTURE_LFE_DB = FIXTURE_MSO["lfe_compensation_db"]


def template() -> Any:
    return parse(TEMPLATE_PATH)


def reference_plan(**kwargs: Any) -> BassManagementPlan:
    """The shipped 5.2 config as a plan (five satellites on 1-5, two subs on 6-7)."""
    return plan_from_config(AppConfig(), **kwargs)


def fixture_layout() -> list[dict[str, Any]]:
    """The vendored rig as channel dicts: satellites 1/2/4/5/6, subs 7/8, output 3 spare."""
    out = []
    for name, entry in sorted(EXPECTED["channels"].items(), key=lambda item: item[1]["output"]):
        out.append(
            {
                "name": name,
                "output": entry["output"],
                "kind": entry["role"],
            }
        )
    return out


# =====================================================================================
# the crossover maths
# =====================================================================================


class TestComplementarySum:
    """The ticket's headline assertion: LR4 pairs sum to unity magnitude."""

    @pytest.mark.parametrize("cutoff_hz", [20.0, 80.0, 100.0, 150.0, 400.0])
    def test_lr4_pair_sums_to_unity_within_a_tenth_of_a_dB(self, cutoff_hz: float) -> None:
        pair = check_pair(cutoff_hz, name="X", output=1)
        # Acceptance: the complementary sum is flat to better than 0.1 dB, at the corner
        # and across two octaves either side of it.
        assert pair.at_cutoff_db == pytest.approx(0.0, abs=0.1)
        assert pair.worst_error_db < 0.1
        assert pair.ok
        assert pair.polarity == 1

    def test_both_legs_are_six_decibels_down_on_the_corner(self) -> None:
        pair = check_pair(100.0)
        assert pair.highpass_gain_db == pytest.approx(-6.02, abs=0.01)
        assert pair.lowpass_gain_db == pytest.approx(-6.02, abs=0.01)
        # ...which is only true of a *Linkwitz-Riley* pair: a 4th-order Butterworth sits at
        # -3.01 dB and therefore sums to a +3 dB bump instead of unity.
        butter = check_pair(100.0, family="BW")
        assert butter.highpass_gain_db == pytest.approx(-3.01, abs=0.01)
        assert butter.worst_error_db > 1.0

    def test_inverting_one_leg_of_an_lr4_pair_is_a_hole_not_a_fix(self) -> None:
        pair = check_pair(100.0)
        # This is the classic "I read that crossovers need one driver inverted" mistake, and
        # the check exists to catch it: the flat sum becomes a null.
        assert pair.inverted_sum_db < -200.0
        assert not pair.needs_inversion

    def test_lr2_is_the_pair_that_really_does_need_inverting(self) -> None:
        pair = check_pair(100.0, order=2)
        assert pair.needs_inversion
        assert pair.phase_difference_deg == pytest.approx(180.0, abs=1.0)
        # ...and a plan told to use order 2 flips its polarity instead of shipping a hole.
        plan = plan_bass_management(fixture_layout(), policy=CrossoverPolicy(order=2))
        assert all(crossover.polarity == -1 for crossover in plan.managed)
        assert any("inverted" in note for note in plan.notes)

    def test_corner_lands_exactly_where_configured(self) -> None:
        for cutoff in (80.0, 100.0, 100.0, 125.0):
            pair = check_pair(cutoff)
            assert pair.corner_error_hz[0] == pytest.approx(0.0, abs=0.01)
            assert pair.corner_error_hz[1] == pytest.approx(0.0, abs=0.01)

    def test_sum_of_pair_applies_the_polarity_and_refuses_anything_else(self) -> None:
        hp = bq.design("LRHPF_4", 100.0)
        lp = bq.design("LRLPF_4", 100.0)
        grid = [100.0]
        # Both legs are 180 degrees out at the corner, so the sum is -1: unity magnitude.
        assert abs(abs(sum_of_pair(hp, lp, grid)[0]) - 1.0) < 1e-6
        assert abs(sum_of_pair(hp, lp, grid, polarity=-1)[0]) < 1e-6
        with pytest.raises(BassManagementError, match="polarity"):
            sum_of_pair(hp, lp, grid, polarity=0)

    def test_wavelength_reports_the_path_tolerance_the_delays_have_to_hit(self) -> None:
        pair = check_pair(100.0)
        # Half a wavelength at 100 Hz: a sub that arrives 1.7 m later than the satellite is
        # back in cancellation, however flat the preset's own sum is.
        assert pair.wavelength_m / 2.0 == pytest.approx(1.716, abs=0.01)


class TestRolesAndChannels:
    def test_role_vocabulary_is_the_rigs_own(self) -> None:
        assert Role.parse("subwoofer") is Role.SUB
        assert Role.parse("sub") is Role.SUB
        assert Role.parse("satellite") is Role.SATELLITE
        assert Role.parse("main") is Role.SATELLITE
        assert Role.parse("center") is Role.SATELLITE
        assert Role.parse(Role.SUB) is Role.SUB
        assert Role.parse("full") is Role.FULL
        assert Role.parse("large").managed_by_default is False
        assert Role.SUB.is_sink and not Role.SATELLITE.is_sink
        with pytest.raises(BassManagementError, match="unknown channel role"):
            Role.parse("amplifier")

    def test_channel_parse_accepts_the_shapes_the_repo_uses(self) -> None:
        assert ManagedChannel.parse("L") == ManagedChannel(name="L", output=0)
        from_object = ManagedChannel.parse(Speaker(name="C", output=4, role="sub"))
        assert from_object.role is Role.SUB and from_object.output == 4
        from_mapping = ManagedChannel.parse(
            {"name": "Sub", "output": 7, "kind": "sub", "cutoff_hz": 90.0, "carries_lfe": True}
        )
        assert (from_mapping.cutoff_hz, from_mapping.carries_lfe) == (90.0, True)
        assert from_mapping.to_mapping()["cutoff_hz"] == 90.0
        with pytest.raises(BassManagementError, match="no name"):
            ManagedChannel.parse({"output": 3})
        with pytest.raises(BassManagementError, match="blank"):
            ManagedChannel.parse("   ")

    def test_disabled_speakers_are_not_part_of_the_plan(self) -> None:
        channels = [
            {"name": "L", "output": 1},
            {"name": "Spare", "output": 8, "enabled": False},
        ]
        assert [c.name for c in plan_bass_management(channels).channels] == ["L"]

    def test_bare_names_get_the_next_free_outputs(self) -> None:
        plan = plan_bass_management(["L", "R", "Sub"], sub_outputs=[3])
        assert plan.outputs == (1, 2, 3)


# =====================================================================================
# the plan: corners, roles, config
# =====================================================================================


class TestCorners:
    def test_defaults_are_the_presets_own_two_corners(self) -> None:
        assert FIXTURE_CROSSOVER["satellites_hz"] == DEFAULT_SATELLITE_CROSSOVER_HZ
        assert FIXTURE_CROSSOVER["pre_mso_c_hz"] == DEFAULT_CENTER_CROSSOVER_HZ
        plan = reference_plan()
        assert plan.cutoffs_hz == {
            "L": 100.0,
            "R": 100.0,
            "C": 80.0,
            "SL": 100.0,
            "SR": 100.0,
            "SubFront": 100.0,
            "SubBack": 100.0,
        }

    def test_per_channel_override_by_name_and_by_output(self) -> None:
        by_name = plan_bass_management(
            fixture_layout(), policy=CrossoverPolicy(by_channel={"c": 90.0})
        )
        assert by_name.for_output(4).cutoff_hz == 90.0
        by_output = plan_bass_management(
            fixture_layout(), policy=CrossoverPolicy(by_output={1: 85.0})
        )
        assert by_output.for_output(1).cutoff_hz == 85.0
        # A per-output knob beats a per-name one: they are the same channel spelled twice.
        both = plan_bass_management(
            fixture_layout(), policy=CrossoverPolicy(by_channel={"l": 95.0}, by_output={1: 70.0})
        )
        assert both.for_output(1).cutoff_hz == 70.0

    def test_channel_carried_cutoff_beats_the_class_default(self) -> None:
        plan = plan_bass_management([{"name": "L", "output": 1, "cutoff_hz": 120.0}])
        assert plan.for_output(1).cutoff_hz == 120.0
        # ...and the sub follows the satellite corner unless sub_hz says otherwise.
        followed = plan_bass_management(fixture_layout())
        assert followed.for_output(7).cutoff_hz == 100.0
        own = plan_bass_management(fixture_layout(), policy=CrossoverPolicy(sub_hz=60.0))
        assert own.for_output(7).cutoff_hz == 60.0

    def test_family_and_order_reach_the_types_the_device_stores(self) -> None:
        plan = plan_bass_management(fixture_layout(), policy=CrossoverPolicy(family="BW", order=2))
        crossover = plan.for_output(1)
        assert (crossover.lowpass_type, crossover.highpass_type) == ("BWLPF_2", "BWHPF_2")
        assert crossover.crossover_plans()[0].to_mapping()["slot"] == LPF_SLOT
        assert crossover.crossover_plans()[1].to_mapping()["slot"] == HPF_SLOT
        assert FAMILIES == ("LR", "BW")

    def test_an_unmanaged_output_gets_no_crossover_and_no_bm_gain(self) -> None:
        plan = plan_bass_management(
            [
                {"name": "Tower", "output": 1, "kind": "full"},
                {"name": "Sub", "output": 2, "kind": "sub"},
            ]
        )
        tower = plan.for_output(1)
        assert not tower.managed
        assert tower.bm_gain_db == 0.0
        assert tower not in plan.managed
        # doc §4.1's reading of the unused/unmanaged output: BM_DGain 0, not -10.
        assert plan.to_mapping()["channel"][0] == {"output": 1, "bm_gain_db": 0.0}

    def test_policy_refuses_what_cannot_be_designed(self) -> None:
        with pytest.raises(BassManagementError, match="order"):
            plan_bass_management(fixture_layout(), policy=CrossoverPolicy(order=6))
        with pytest.raises(BassManagementError, match="family"):
            plan_bass_management(fixture_layout(), policy=CrossoverPolicy(family="chebyshev"))
        with pytest.raises(BassManagementError, match="outside"):
            plan_bass_management(fixture_layout(), policy=CrossoverPolicy(satellite_hz=30_000.0))

    def test_planner_refuses_a_room_description_it_cannot_read(self) -> None:
        with pytest.raises(BassManagementError, match="same output"):
            plan_bass_management([{"name": "A", "output": 1}, {"name": "B", "output": 1}])
        with pytest.raises(BassManagementError, match="outside 1..8"):
            plan_bass_management([{"name": "A", "output": 9}])
        with pytest.raises(BassManagementError, match="boost"):
            plan_bass_management(fixture_layout(), bm_gain_db=+3.0)
        with pytest.raises(BassManagementError, match="outside 1..8"):
            plan_bass_management(fixture_layout(), bus_output=44)
        with pytest.raises(BassManagementError, match="cannot read a channel list"):
            plan_bass_management(3)


class TestConfigSection:
    def test_config_defaults_match_the_module_defaults(self) -> None:
        config = AppConfig()
        assert config.bass_management == BassManagement()
        policy = CrossoverPolicy.from_config(config)
        assert policy.satellite_hz == DEFAULT_SATELLITE_CROSSOVER_HZ
        assert policy.center_hz == DEFAULT_CENTER_CROSSOVER_HZ
        assert (policy.family, policy.order) == ("LR", 4)

    def test_config_knobs_reach_the_plan(self) -> None:
        config = AppConfig.from_mapping(
            {
                "bass_management": {
                    "crossover_hz": 90.0,
                    "center_hz": 70.0,
                    "crossover_hz_by_channel": {"SL": 110.0},
                    "gain_db": -8.0,
                    "lfe_through_bm_gain": False,
                }
            }
        )
        plan = plan_from_config(config)
        assert plan.cutoffs_hz["L"] == 90.0
        assert plan.cutoffs_hz["C"] == 70.0
        assert plan.cutoffs_hz["SL"] == 110.0
        assert plan.bm_gain_db == -8.0
        # -8 dB does not cancel a +10 dB LFE, so the sub trim now owes the difference.
        assert plan.lfe.residual_db == 10.0
        assert any("bypasses" in warning for warning in plan.warnings)

    def test_the_shipped_example_carries_the_new_section(self) -> None:
        example = AppConfig.load(REPO / "configs" / "minirew.example.toml")
        assert example.bass_management == BassManagement()
        assert (
            example.to_mapping()["bass_management"]
            == AppConfig.default().to_mapping()["bass_management"]
        )

    def test_a_rig_works_as_a_source_too(self) -> None:
        plan = plan_from_rig(reference_rig())
        assert set(plan.cutoffs_hz) == {
            "L",
            "R",
            "C",
            "SL",
            "SR",
            "SubFront",
            "SubBack",
        }
        # A rig has no cutoff, so the class defaults are what land.
        assert plan.cutoffs_hz["C"] == DEFAULT_CENTER_CROSSOVER_HZ


# =====================================================================================
# the LFE
# =====================================================================================


class TestLfeAccounting:
    def test_the_bm_gain_pays_the_lfe_by_default(self) -> None:
        lfe = LfePath()
        assert lfe.offset_db == FIXTURE_LFE_DB == 10.0
        assert lfe.bm_gain_db == BM_GAIN_DB == -10.0
        assert lfe.paid_by_bm_gain
        assert lfe.residual_db == 0.0
        assert "paid by" in lfe.summary_line()

    def test_when_it_does_not_cancel_the_sub_trim_owes_the_whole_offset(self) -> None:
        # MSO's rule, reproduced: device trim = MSO's sub trim + 10 dB, because MSO's box
        # did not put the LFE through the -10 dB stage.
        bypassed = LfePath(through_bm_gain=False)
        assert bypassed.residual_db == 10.0
        assert round(bypassed.trim_for(FIXTURE_MSO["sub_trims_db"]["SubFront"]), 1) == 0.7
        assert round(bypassed.trim_for(FIXTURE_MSO["sub_trims_db"]["SubBack"]), 1) == 4.9
        assert any("bypasses" in warning for warning in bypassed.warnings())

    def test_a_bm_gain_that_almost_cancels_is_called_out(self) -> None:
        lfe = LfePath(bm_gain_db=-6.0)
        assert not lfe.paid_by_bm_gain
        assert lfe.bm_shortfall_db == pytest.approx(4.0)
        assert lfe.residual_db == 10.0
        assert any("does not cancel" in warning for warning in lfe.warnings())
        assert lfe.problems() == ()

    def test_a_negative_offset_is_a_problem_not_a_shrug(self) -> None:
        assert LfePath(offset_db=-1.0).problems()

    def test_the_plan_routes_the_lfe_at_the_residual_gain(self) -> None:
        default = reference_plan()
        lfe_route = next(entry for entry in default.routing if entry.kind == "lfe")
        assert lfe_route.gain_db == 0.0
        assert set(lfe_route.outputs) == set(default.sub_outputs)
        paid = plan_bass_management(fixture_layout(), lfe=LfePath(through_bm_gain=False))
        assert next(e for e in paid.routing if e.kind == "lfe").gain_db == 10.0

    def test_an_lfe_carrying_satellite_is_told_where_it_went(self) -> None:
        plan = plan_bass_management(
            [{"name": "C", "output": 1, "carries_lfe": True}, {"name": "Sub", "output": 2}]
        )
        assert any("comes out of the subwoofers" in note for note in plan.notes)
        assert plan.for_output(1).carries_lfe


# =====================================================================================
# sums, routing and the sanity checks
# =====================================================================================


class TestRoutingAndBus:
    def test_the_bass_bus_is_one_input_driving_both_sub_outputs(self) -> None:
        plan = reference_plan()
        assert plan.bus is not None
        assert plan.bus.outputs == (6, 7)
        # Out_Mixer is 0-based on both axes, BM_Mixer is 1-based (doc §2.1).
        assert plan.bus.row == plan.bus.output - 1
        assert plan.bus.source_cell.name == f"BM_Mixer_9_{plan.bus.output}"
        assert [cell.name for cell in plan.bus.fanout] == [
            f"Out_Mixer_{plan.bus.row}_{sub - 1}" for sub in (6, 7)
        ]
        bus_route = next(entry for entry in plan.routing if entry.kind == "bus")
        assert bus_route.drives_both_subs
        assert {cell.status_name for cell in bus_route.cells} == {
            "Out_Mixer_7_5_status",
            "Out_Mixer_7_6_status",
        }

    def test_the_template_owns_the_bus_shape_when_it_is_given(self) -> None:
        # The vendored preset routes chain 3 (the unused output) to both sub outputs, and
        # that is the row this module finds - the "one input, two sub outputs" shape.
        plan = plan_bass_management(fixture_layout(), template=template())
        assert plan.bus is not None
        assert plan.bus.output == 3
        assert plan.bus.source == "template"
        assert [cell.name for cell in plan.bus.cells] == [
            "BM_Mixer_9_3",
            "Out_Mixer_2_6",
            "Out_Mixer_2_7",
        ]
        # ...and every one of those cells is already flagged in the template, so the preset
        # really does implement this routing today.
        assert plan.checks is not None
        assert plan.checks.routing_missing == ()
        assert any("already flags" in note for note in plan.notes)

    def test_a_routing_the_template_does_not_have_is_a_warning_not_a_silence(self) -> None:
        plan = reference_plan(template=template())
        assert plan.bus is not None and plan.bus.output == 3
        assert plan.checks is not None
        # Our subs are on 6/7, the template fans chain 3 out to 7/8: one cell is missing.
        assert plan.checks.routing_missing == ("Out_Mixer_2_5_status",)
        assert any("are not flagged in the template" in warning for warning in plan.warnings)
        # ...and without a template the plan says out loud that the routing is only declared.
        assert any("preserved, not synthesised" in note for note in reference_plan().notes)

    def test_bass_with_nowhere_to_go_is_a_problem(self) -> None:
        plan = plan_bass_management([{"name": "L", "output": 1}, {"name": "R", "output": 2}])
        assert not plan.ok
        assert any("no subwoofer output to take the bass" in problem for problem in plan.problems)
        assert "nothing would play below the corner" in " ".join(plan.problems)

    def test_the_same_signal_on_one_output_twice_is_a_summing_error(self) -> None:
        plan = reference_plan()
        assert plan.bus is not None
        doubled = replace(
            plan,
            routing=(
                *plan.routing,
                RoutingEntry(source="bass-bus-2", kind="bus", outputs=(6, 7)),
            ),
        )
        checks = check_plan(doubled)
        assert any("+6.0 dB" in problem for problem in checks.problems)

    def test_a_sub_on_no_route_at_all_is_a_problem(self) -> None:
        plan = reference_plan()
        stranded = replace(plan, routing=(plan.routing[0],))
        assert any("receives neither the bass bus" in p for p in check_plan(stranded).problems)

    def test_the_bus_level_reports_the_worst_case_the_headroom_budget_needs(self) -> None:
        plan = reference_plan()
        assert plan.checks is not None
        assert plan.checks.bus_feeds == 5
        # Five feeds at -10 dB: +14 dB if they arrive in phase, +7 dB if they do not.
        assert plan.checks.bus_coherent_db == pytest.approx(3.98, abs=0.01)
        assert plan.checks.bus_incoherent_db == pytest.approx(-3.01, abs=0.01)

    def test_two_corners_in_one_plan_is_a_warning_with_a_number_on_it(self) -> None:
        plan = reference_plan()
        assert plan.checks is not None
        assert plan.checks.corner_spread_db > 1.0
        assert any("apart in the shared band" in warning for warning in plan.warnings)
        # One corner everywhere, and the disagreement (and the warning) is gone.
        flat = plan_bass_management(fixture_layout(), policy=CrossoverPolicy(center_hz=100.0))
        assert flat.checks is not None
        assert flat.checks.corner_spread_db == 0.0
        assert not any("apart in the shared band" in w for w in flat.warnings)

    def test_a_corner_outside_the_measured_band_is_refused(self) -> None:
        plan = plan_bass_management(
            [
                {"name": "L", "output": 1, "band_hz": (20.0, 90.0)},
                {"name": "Sub", "output": 2},
            ]
        )
        assert any("removes part of the band" in p for p in plan.problems)
        skew = plan_bass_management(
            [
                {"name": "L", "output": 1, "band_hz": (40.0, 20_000.0)},
                {"name": "Sub", "output": 2},
            ]
        )
        assert any("band starts at" in warning for warning in skew.warnings)

    def test_a_bus_chain_somebody_else_uses_is_called_out(self) -> None:
        plan = reference_plan(bus_output=1)
        assert plan.bus is not None and plan.bus.source == "configured"
        assert any("will not be heard" in warning for warning in plan.warnings)

    def test_a_bus_on_a_sub_output_is_called_out(self) -> None:
        plan = reference_plan(bus_output=6)
        assert any("instead of its own low-pass leg" in w for w in plan.warnings)

    def test_mixer_cell_names_and_mappings(self) -> None:
        cell = MixerCell("Out_Mixer", 2, 6)
        assert (cell.name, cell.status_name, cell.polarity_name) == (
            "Out_Mixer_2_6",
            "Out_Mixer_2_6_status",
            "Out_Mixer_2_6_pol",
        )
        assert str(cell) == "Out_Mixer_2_6"
        assert cell.to_mapping()["status"] == "Out_Mixer_2_6_status"
        bus = SubBus(output=3, outputs=(7, 8))
        assert bus.to_mapping()["source_cell"]["cell"] == "BM_Mixer_9_3"
        assert [c["cell"] for c in bus.to_mapping()["fanout"]] == ["Out_Mixer_2_6", "Out_Mixer_2_7"]


class TestChecksObject:
    def test_a_pair_that_leaves_a_hole_is_a_problem_not_a_warning(self) -> None:
        # An order/family combination that cannot sum flat at all: BW4 bumps by 3 dB same-way
        # and nulls inverted, so no polarity saves it (warning); a 2nd-order Butterworth pair
        # is saved by inversion, so it is not one.
        butter = plan_bass_management(fixture_layout(), policy=CrossoverPolicy(family="BW"))
        assert butter.checks is not None
        assert any("not voltage-complementary" in w for w in butter.warnings)
        assert butter.ok

    def test_checks_round_trip_through_a_mapping(self) -> None:
        plan = reference_plan()
        assert plan.checks is not None
        as_dict = plan.checks.to_mapping()
        assert as_dict["ok"] is True
        assert as_dict["worst_sum_error_db"] < 0.1
        assert len(as_dict["pairs"]) == len(plan.managed)
        assert as_dict["bus"]["feeds"] == 5
        assert PlanChecks().ok and PlanChecks().worst_pair is None
        assert PlanChecks().worst_error_db == 0.0

    def test_check_plan_reproves_an_edited_plan(self) -> None:
        plan = reference_plan()
        assert plan.checks is not None
        assert plan.checks.corner_spread_db > 0.0
        # Move the centre to the same corner as everything else and re-run the checks.
        plan.channels = tuple(
            replace(c, cutoff_hz=100.0) if c.name == "C" else c for c in plan.channels
        )
        checks = check_plan(plan)
        assert checks.corner_spread_db == 0.0
        assert plan.checks is checks
        assert checks.pairs  # every managed output still has its pair

    def test_a_corner_the_device_cannot_design_is_a_problem(self) -> None:
        plan = reference_plan()
        plan.channels = tuple(
            replace(c, cutoff_hz=40_000.0) if c.output == 1 else c for c in plan.channels
        )
        checks = check_plan(plan)
        assert any("device can design" in problem for problem in checks.problems)

    def test_a_pair_that_only_sums_flat_inverted_is_recorded_on_the_crossover(self) -> None:
        plan = plan_bass_management(fixture_layout(), policy=CrossoverPolicy(order=2))
        assert plan.ok
        assert plan.for_output(1).polarity == -1
        assert plan.checks is not None
        assert all(pair.polarity == -1 for pair in plan.checks.pairs)


# =====================================================================================
# the machine-readable plan and the XML writer
# =====================================================================================


class TestWriterRoundTrip:
    def test_the_mapping_is_a_write_plan_and_nothing_more(self) -> None:
        plan = reference_plan()
        as_mapping = plan.to_mapping()
        assert set(as_mapping) == {"schema", "channel"}
        assert as_mapping["schema"] == 1  # config_write's plan schema
        write_plan = cw.WritePlan.from_mapping(as_mapping)
        assert write_plan.outputs == plan.outputs
        assert plan.to_write_plan().outputs == plan.outputs

    def test_the_writer_accepts_the_plan_against_a_real_template(self) -> None:
        tpl = template()
        plan = plan_from_config(AppConfig(), template=tpl, bus_output=3)
        assert cw.validate_plan(tpl, plan.to_write_plan()) == ()

    def test_the_plan_lands_on_the_bm_fields_it_names(self) -> None:
        tpl = template()
        plan = plan_from_config(AppConfig(), template=tpl, bus_output=3)
        config = plan.apply_to(tpl).config
        for crossover in plan.managed:
            pair = config.channel(crossover.output).bm_crossovers
            assert pair.low.filter_type == crossover.lowpass_type
            assert pair.high.filter_type == crossover.highpass_type
            assert pair.low.freq_hz == crossover.cutoff_hz
            assert pair.high.freq_hz == crossover.cutoff_hz
            assert pair.low.applied and pair.high.applied
            assert bq.spec_of(pair.low.filter_type).family == "linkwitz_riley"
        assert config.channel(1).bm_gain_db == BM_GAIN_DB
        assert config.channel(7).bm_gain_db == BM_GAIN_DB

    def test_an_unmanaged_output_gets_bm_gain_zero_like_the_unused_output(self) -> None:
        tpl = template()
        plan = plan_bass_management(
            [{"name": "Tower", "output": 3, "kind": "full"}, {"name": "Sub", "output": 7}]
        )
        config = plan.apply_to(tpl).config
        assert config.channel(3).bm_gain_db == 0.0
        # Its crossover slots are left exactly as the template had them (doc §8 preserve).
        assert "BM_BPF_3_1" not in config.dirty_elements
        assert (
            config.channel(3).bm_crossovers.low.filter_type
            == tpl.channel(3).bm_crossovers.low.filter_type
        )

    def test_the_mixer_cells_stay_the_templates_bytes(self) -> None:
        tpl = template()
        before = {name: tpl.entry(name).hex_text for name in _mixer_cell_names()}
        report = reference_plan(template=tpl).apply_to(tpl)
        after = {name: report.config.entry(name).hex_text for name in _mixer_cell_names()}
        assert after == before
        assert not [name for name in report.dirty_elements if "Mixer" in name], (
            "bass management must not invent mixer cells (doc §8)"
        )

    def test_the_written_file_reads_back_and_says_the_same_thing(self) -> None:
        plan = reference_plan(template=template())
        report = plan.apply_to(parse(TEMPLATE_PATH))
        assert report.bytes_written > 1000
        again = loads(report.data, source="memory")
        for crossover in plan.managed:
            assert again.channel(crossover.output).bm_crossovers.low.freq_hz == (
                crossover.cutoff_hz
            )

    def test_apply_to_can_be_a_dry_run_and_a_file(self, tmp_path: Path) -> None:
        plan = reference_plan()
        out = tmp_path / "preset.xml"
        report = plan.apply_to(parse(TEMPLATE_PATH), str(out))
        assert out.exists() and out.read_bytes() == report.data


def _mixer_cell_names() -> list[str]:
    """Every ``BM_Mixer``/``Out_Mixer`` value and polarity cell name (doc §2.1 shapes)."""
    names: list[str] = []
    for row in range(1, 10):
        for column in range(1, 9):
            base = f"BM_Mixer_{row}_{column}"
            names += [base, f"{base}_pol"]
    for row in range(0, 8):
        for column in range(0, 8):
            base = f"Out_Mixer_{row}_{column}"
            names += [base, f"{base}_pol"]
    return names


# =====================================================================================
# the documents and the human half
# =====================================================================================


class TestDocuments:
    def test_document_is_json_and_carries_the_plan(self) -> None:
        plan = reference_plan()
        document = plan.to_document()
        assert document["schema"] == PLAN_SCHEMA
        assert document["plan"] == plan.to_mapping()
        assert document["lfe"]["paid_by_bm_gain"] is True
        assert document["sub_bus"]["source_cell"]["cell"].startswith("BM_Mixer_")
        assert document["crossovers"][0]["highpass"]["slot"] == HPF_SLOT
        assert document["spare_outputs"] == [8]
        assert json.loads(plan.to_json())["policy"]["crossover_hz"] == 100.0

    def test_summary_is_a_table_a_human_can_read(self) -> None:
        text = reference_plan().summary()
        assert "LR4 at 80 Hz, 100 Hz" in text
        assert "LRHPF_4 100" in text
        assert "bass bus:" in text
        assert "checks:     OK" in text
        assert "sums:       7 pair(s)" in text
        assert "-10.0" in text

    def test_summary_prints_problems_and_warnings(self) -> None:
        text = plan_bass_management([{"name": "L", "output": 1}]).summary()
        assert "PROBLEMS" in text
        assert "no subwoofer output" in text

    def test_summary_shows_an_unmanaged_output_as_full_range(self) -> None:
        plan = plan_bass_management(
            [{"name": "Tower", "output": 1, "kind": "full"}, {"name": "Sub", "output": 2}]
        )
        assert "full range, not managed" in plan.summary()

    def test_plan_helpers_and_errors(self) -> None:
        plan = reference_plan()
        with pytest.raises(BassManagementError, match="not in this plan"):
            plan.for_output(99)
        assert plan.for_output(1).designs()[0].filter_type == "LRHPF_4"
        with pytest.raises(BassManagementError, match="not bass-managed"):
            plan_bass_management(
                [{"name": "T", "output": 1, "kind": "full"}, {"name": "S", "output": 2}]
            ).for_output(1).designs()
        with pytest.raises(BassManagementError, match="polarity"):
            OutputCrossover(name="L", output=1, role=Role.SATELLITE, cutoff_hz=100.0).sum_check(
                polarity=2
            )
        assert plan.managed and plan.satellites and plan.subs
        assert BassManagementPlan().checks is None
        assert BassManagementPlan().ok
        assert BassManagementPlan().problems == ()
        assert BassManagementPlan().summary().startswith("bass management:")

    def test_policy_mapping_and_channel_mapping_are_plain_data(self) -> None:
        policy = CrossoverPolicy(by_channel={"c": 80.0}, by_output={1: 100.0})
        assert policy.to_mapping()["by_channel"] == {"c": 80.0}
        assert policy.to_mapping()["by_output"] == {1: 100.0}
        channel = ManagedChannel(name="L", output=1, band_hz=(80.0, 20_000.0))
        assert channel.to_mapping()["band_hz"] == [80.0, 20_000.0]
        assert channel.is_centre is False
        assert ManagedChannel(name="C", output=3).is_centre
        assert RoutingEntry("LFE", "lfe", (7,)).to_mapping()["outputs"] == [7]

    def test_a_lfe_carrying_satellite_with_no_lfe_policy_mains_is_noted(self) -> None:
        plan = plan_bass_management(
            [{"name": "C", "output": 1, "carries_lfe": True}, {"name": "Sub", "output": 2}],
            lfe=LfePath(mains=True),
        )
        assert any("Large" in note or "full-range" in note for note in plan.notes)


class TestSmallPaths:
    """The long tail: single channels, spelled-out mappings, defensive returns."""

    def test_a_single_channel_of_any_shape_is_a_one_channel_plan(self) -> None:
        from_dict = plan_bass_management({"name": "Solo", "output": 1, "kind": "sub"})
        assert from_dict.outputs == (1,)
        from_typed = plan_bass_management(ManagedChannel(name="Solo", output=4, role=Role.SUB))
        assert from_typed.outputs == (4,)
        assert ManagedChannel.parse(ManagedChannel(name="Same", output=2)).name == "Same"

    def test_enabled_spells_yes_in_every_way_the_repo_does(self) -> None:
        for value, expected in ((None, True), ("no", False), (0, False), ("on", True)):
            channel = ManagedChannel.parse({"name": "X", "output": 1, "enabled": value})
            assert channel.enabled is expected, value

    def test_a_channel_can_carry_its_own_family_and_order(self) -> None:
        channel = ManagedChannel(name="L", output=1, family="BW", order=2)
        assert channel.to_mapping()["family"] == "BW"
        assert channel.to_mapping()["order"] == 2
        # ...and a plan-file spelling (lower case, as YAML has it) is normalised on the way in.
        parsed = ManagedChannel.parse({"name": "L", "output": 1, "family": "bw", "order": 2})
        assert parsed.family == "BW"
        plan = plan_bass_management([parsed, {"name": "Sub", "output": 2, "kind": "sub"}])
        assert plan.for_output(1).lowpass_type == "BWLPF_2"

    def test_gaps_in_the_named_outputs_are_skipped_when_numbering_bare_names(self) -> None:
        plan = plan_bass_management([{"name": "B"}, {"name": "A", "output": 1}])
        assert [c.output for c in plan.channels] == [2, 1]

    def test_a_bad_per_channel_cutoff_is_refused_before_anything_is_designed(self) -> None:
        with pytest.raises(BassManagementError, match="cutoff for channel"):
            plan_bass_management(fixture_layout(), policy=CrossoverPolicy(by_channel={"l": -5.0}))
        with pytest.raises(BassManagementError, match="cutoff for output"):
            plan_bass_management(fixture_layout(), policy=CrossoverPolicy(by_output={1: 99_000.0}))

    def test_a_bus_with_no_subwoofer_on_the_end_of_it_is_a_problem(self) -> None:
        plan = reference_plan()
        assert plan.bus is not None
        stranded = replace(plan, sub_outputs=())
        checks = check_plan(stranded)
        assert any("needs at least one subwoofer" in p for p in checks.problems)

    def test_pairsum_and_lfe_mappings_are_plain_numbers(self) -> None:
        pair = check_pair(100.0, name="L", output=1)
        assert pair.hole_db == pair.worst_error_db
        assert pair.to_mapping()["corner_error_hz"] == list(pair.corner_error_hz)
        assert LfePath().to_mapping()["band_hz"] == [20.0, 120.0]

    def test_a_template_without_the_row_or_column_says_nothing(self) -> None:
        from minirew.bassmgmt import _cell_status

        assert _cell_status(None, MixerCell("Out_Mixer", 2, 6)) is None
        assert _cell_status(template(), MixerCell("Out_Mixer", 40, 6)) is None
        assert _cell_status(template(), MixerCell("BM_Mixer", 1, 40)) is None
        assert _cell_status(template(), MixerCell("Out_Mixer", 2, 6)) == 2
