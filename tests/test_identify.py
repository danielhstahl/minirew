"""Output identification tests: probe, assign, confirm (mini-7ys.2)."""

from __future__ import annotations

import json

import pytest

from minirew.errors import MinirewError
from minirew.identify import (
    IdentificationAssistant,
    IdentificationReview,
    identify_outputs,
    nearfield_check,
)
from minirew.rig import ChannelSpec, MicPosition, Rig, reference_rig


def two_position_rig(**overrides) -> Rig:
    """A rig whose mic positions are not equidistant, so delays can tell outputs apart."""
    rig = reference_rig(**overrides)
    rig.positions = [
        MicPosition("mlp", (2.8, 0.0, 1.1)),
        MicPosition("left", (2.2, 0.8, 1.1)),
        MicPosition("right", (2.2, -0.8, 1.1)),
    ]
    return rig


class TestIdentification:
    def test_correct_rig_is_confirmed_by_the_probes(self) -> None:
        rig = two_position_rig()
        report = identify_outputs(rig, "fake")
        assert len(report.assignments) == len(rig.channels)
        assert report.agrees_with_rig, report.summary()
        assert report.mapping[rig.channel("SR").output] == "SR"
        assert report.mapping[rig.channel("SubFront").output] == "SubFront"
        assert report.total_cost >= 0.0
        assert json.dumps(report.to_json_dict())
        for out in ("SR", "SL", "C", "SubFront"):
            assert out in report.table()
        assert "agree" in report.summary()

    def test_swapped_wiring_is_detected_and_reported(self) -> None:
        """L and R are crossed at the amp, which the rig file does not know about."""
        from minirew.fake import fake_backend_for, rooms_for

        rig = two_position_rig()
        backend = fake_backend_for(rig, rooms=rooms_for(rig, swap_channels=("L", "R")))
        report = identify_outputs(rig, backend)
        assert not report.agrees_with_rig
        assert any("rig" in text.lower() for text in report.suggestions)
        l_output = rig.channel("L").output
        assert report.by_output()[l_output].speaker == "R"
        assert not report.by_output()[l_output].matches_rig
        assert "rig disagrees" in report.summary()

    def test_similar_distances_are_flagged_ambiguous(self) -> None:
        """Two speakers 4 cm apart at the MLP cannot be told apart by delay."""
        rig = Rig(
            positions=[MicPosition("mlp", (0.0, 0.0, 1.0))],
            channels=[
                ChannelSpec("A", 1, "satellite", position_m=(2.0, 0.02, 0.9)),
                ChannelSpec("B", 2, "satellite", position_m=(2.0, -0.02, 0.9)),
                ChannelSpec("C", 3, "satellite", position_m=(3.2, -1.6, 0.9)),
            ],
        )
        report = identify_outputs(rig, "fake")
        margins = report.by_output()
        assert margins[1].margin == pytest.approx(0.0, abs=1e-6) and margins[1].confidence == "low"
        assert margins[3].margin > 5.0 and margins[3].confidence == "high"
        assert len(report.ambiguous) == 2 and report.suggestions
        assert any("second" in text or "off-centre" in text for text in report.suggestions)

    def test_subs_are_the_last_to_arrive_and_the_dullest(self) -> None:
        """Delay puts the subs last, the HF gap names them (mini-7ys.2 acceptance)."""
        rig = two_position_rig()
        assistant = IdentificationAssistant(rig, "fake")
        results = assistant.probe()
        report = assistant.solve(results)
        fingerprints = assistant.fingerprint(results)
        output_of = {name: rig.channel(name).output for name in rig.channel_names}
        by_output = {f.output: f for f in fingerprints}

        sub = by_output[output_of["SubFront"]]
        left = by_output[output_of["L"]]
        assert sub.mean_delay_ms() > left.mean_delay_ms(), (
            "the sub sits further back, so it arrives last"
        )
        assert sub.mean_delay_ms() == max(f.mean_delay_ms() for f in fingerprints)

        # The sub cannot play the probe's HF band, which is what names it.
        assert assistant.class_separation_db > 20.0
        assert sub.hf_ratio_db < left.hf_ratio_db - 20.0
        subs = IdentificationAssistant.classify_subs(fingerprints, sub_count=2)
        assert subs == {output_of["SubFront"], output_of["SubBack"]}
        assert {a.speaker for a in report.assignments if a.is_sub} == {"SubFront", "SubBack"}
        # ... and the assistant's own latency estimate explains the common offset.
        assert assistant.latency_estimate_ms > 0.0

    def test_capsule_selection_reaches_the_probe(self) -> None:
        """A stereo UMIK-2 with the right capsule active must still identify."""
        rig = two_position_rig(input_channels=2, mic_capsule="right")
        report = identify_outputs(rig, "fake", seed=7)
        assert report.agrees_with_rig

    def test_too_few_outputs_to_choose_from(self) -> None:
        rig = Rig(
            channels=[ChannelSpec("Only", 1, "satellite")],
            positions=[MicPosition("mlp", (0.0, 0.0, 1.0))],
        )
        with pytest.raises(MinirewError):
            identify_outputs(rig, "fake")


class TestReviewWorkflow:
    def test_confirm_flow_completes_and_can_be_applied(self) -> None:
        rig = two_position_rig()
        report = identify_outputs(rig, "fake")
        review = IdentificationReview(report, rig)
        assert review.completion() == 0.0
        assert set(review.pending()) == {a.output for a in report.assignments}
        for output in list(review.pending()):
            review.confirm(output)
        assert review.completion() == 1.0
        assert review.pending() == []
        mapping = review.apply()
        assert mapping == report.mapping
        assert all(line.confirmed for line in review.lines())
        assert "11/11" in review.summary() or review.summary().endswith("confirmed")

    def test_reassign_swaps_and_undo_restores(self) -> None:
        rig = two_position_rig()
        report = identify_outputs(rig, "fake")
        review = IdentificationReview(report, rig)
        l_out = rig.channel("L").output
        r_out = rig.channel("R").output

        review.confirm(l_out, "R")  # operator insists L's output is really the R speaker
        assert review.mapping[l_out] == "R"
        assert review.mapping[r_out] == "L", "the swap keeps the assignment one-to-one"
        assert l_out in review.reassigned and r_out in review.reassigned
        review.confirm(r_out)
        review.confirm(l_out)
        assert review.completion() < 1.0
        for output in list(review.pending()):
            review.confirm(output)
        assert review.completion() == 1.0
        decisions = review.apply()
        assert decisions[l_out] == "R" and decisions[r_out] == "L"

    def test_undo_unwinds_the_last_decision(self) -> None:
        rig = two_position_rig()
        report = identify_outputs(rig, "fake")
        review = IdentificationReview(report, rig)
        l_out = rig.channel("L").output

        review.confirm(l_out, "R")
        assert review.mapping[l_out] == "R" and review.reassigned == {
            l_out,
            rig.channel("R").output,
        }
        assert review.mapping[rig.channel("R").output] == "L"
        assert review.undo()
        assert review.mapping[l_out] == "L"
        assert l_out not in review.confirmed and review.reassigned == set()
        # An undo of a plain confirmation just re-opens that output.
        review.confirm(l_out)
        assert review.undo()
        assert l_out not in review.confirmed
        assert not IdentificationReview(report, rig).undo()

    def test_incomplete_review_cannot_be_applied(self) -> None:
        review = IdentificationReview(
            identify_outputs(two_position_rig(), "fake"), two_position_rig()
        )
        review.confirm(1)
        with pytest.raises(MinirewError):
            review.apply()

    def test_unknown_speaker_is_rejected(self) -> None:
        rig = two_position_rig()
        review = IdentificationReview(identify_outputs(rig, "fake"), rig)
        with pytest.raises(MinirewError):
            review.confirm(1, "Kitchen")

    def test_apply_rewrites_the_rig_and_saves(self, tmp_path) -> None:
        """Confirming a crossed pair rewrites the rig file, which then self-tests."""
        from minirew.fake import fake_backend_for, rooms_for

        rig = two_position_rig()
        before = (rig.channel("L").output, rig.channel("R").output)
        backend = fake_backend_for(rig, rooms=rooms_for(rig, swap_channels=("L", "R")))
        review = IdentificationReview(identify_outputs(rig, backend), rig)
        for output in list(review.pending()):
            review.confirm(output)
        mapping = review.apply()
        after = (rig.channel("L").output, rig.channel("R").output)
        assert after == tuple(reversed(before)) and mapping[after[0]] == "L"
        path = rig.save(tmp_path / "fixed.toml")
        assert Rig.load(path).channel("L").output == rig.channel("L").output
        # A rig that has just been corrected identifies cleanly against the wiring.
        assert identify_outputs(Rig.load(path), backend).agrees_with_rig

    def test_nearfield_check_reads_off_the_probe(self) -> None:
        from minirew.identify import ProbeResult

        probes = [
            (
                "SubFront",
                ProbeResult(
                    output=9,
                    position="near",
                    spl_db=95.0,
                    delay_ms=1.0,
                    hf_ratio_db=-12.0,
                    snr_db=30.0,
                ),
            ),
            (
                "C",
                ProbeResult(
                    output=5,
                    position="near",
                    spl_db=94.0,
                    delay_ms=0.5,
                    hf_ratio_db=2.0,
                    snr_db=30.0,
                ),
            ),
        ]
        assert nearfield_check(probes) == {"SubFront": 9, "C": 5}
