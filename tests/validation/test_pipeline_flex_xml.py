"""Whole-pipeline acceptance: synthetic room -> plan -> Flex HT XML (``mini-lu3.7``.

The last piece the ticket asks for: one end-to-end run - measure the corpus room
on the fake backend, plan it, write every artefact through the report layer's
``write_artifacts`` (the same call ``minirew optimize`` makes), and then *read
the preset back* and diff its PEQ, delay and gain content against expectations
derived from the user's reference config:

* the PEQ per output equals the plan's filter list (same count, same frequency/
  Q/gain within the file's own quantization) and every filter sits inside the
  ``[optimizer]`` frequency/Q/gain ranges with the summed-boost budget intact;
* the output trim (``DGain``) equals the plan's published gain;
* the output delay (``Delay``) equals the plan's whole-sample delay;
* the bass management written into the preset is the one ``[bass_management]``
  prescribes: an LR4 corner at the config's crossover per channel class (the
  centre at ``center_hz``, the satellites at ``crossover_hz``) and the
  ``gain_db`` bass-management gain on managed outputs, none on the subs.

If any of those drifts - the optimiser designs something the writer would clamp,
the writer renames a slot, a plan value gets rounded twice - this test fails
with the diff in its message.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.append(str(_HERE))  # append, never insert: must not shadow tests/conftest.py

import corpus  # noqa: E402

from minirew.bassmgmt import CrossoverPolicy, plan_from_rig  # noqa: E402
from minirew.minidsp import config_io  # noqa: E402
from minirew.report import validate_artifacts, write_artifacts  # noqa: E402

#: quantization of the XML's own decimal text: the writer rounds PEQ gains and
#: trims to one decimal (config_io.GAIN_DECIMALS), so "matches the plan" means
#: "the plan, quantised to the grid the file can carry".
FREQ_TOL_HZ = 0.02
Q_TOL = 0.002
GAIN_TOL_DB = 0.051


@pytest.fixture(scope="module")
def pipeline_plan(pipeline_bundle):
    """The plan exactly as published: a ``plan.json`` round trip, like any reader sees.

    The XML and the REW text are written from published numbers; comparing the
    preset against the unpublished full-precision floats would test rounding,
    not the pipeline.
    """
    from minirew.report import OptimizerPlan

    return OptimizerPlan.from_json_dict(pipeline_bundle.plan.to_json_dict())


@pytest.fixture(scope="module")
def artifacts(pipeline_plan, pipeline_bundle, tmp_path_factory):
    """Write every artefact from the pipeline room's plan, once."""
    out = tmp_path_factory.mktemp("flex-pipeline")
    result = write_artifacts(
        pipeline_plan,
        out,
        template=corpus.REFERENCE_PRESET,
        plots=False,
        config=corpus.reference_config(),
    )
    assert result.xml is not None and result.xml.is_file(), "no Flex HT XML was written"
    # The vendored template carries two imported MSO (``adv``) slots on output 7; the
    # writer warns when it replaces them with designed filters. That is the template
    # being overwritten, not the plan being adjusted: nothing may be clamped or parked.
    adjusting = [w for w in result.xml_warnings if "held imported coefficients" not in w]
    assert not adjusting, f"the writer had to adjust the plan: {adjusting}"
    return result


def test_pipeline_artifacts_all_exist(artifacts):
    assert artifacts.plan.is_file()
    assert artifacts.markdown is not None and artifacts.markdown.is_file()
    assert artifacts.html is not None and artifacts.html.is_file()
    assert artifacts.rew, "no REW text written"


def test_pipeline_artifact_set_validates(artifacts):
    """The report layer's own ``--check`` verdict on what the pipeline wrote."""
    report = validate_artifacts(artifacts.out)
    failed = [c for c in report.checks if not c.ok]
    assert not failed, "; ".join(f"{c.name}: {c.detail}" for c in failed)


def test_written_preset_peq_matches_the_plan(pipeline_plan, artifacts):
    """Every output's PEQ in the XML is exactly the plan's filter list, no more."""
    device = config_io.loads(artifacts.xml.read_bytes(), source="pipeline")
    opt = corpus.reference_config().optimizer
    problems: list[str] = []
    for entry in pipeline_plan.channels:
        slots = device.channel(entry.output).active_peq
        if len(slots) != entry.n_filters:
            problems.append(
                f"{entry.channel}: {len(slots)} applied PEQ slots in the preset, plan has {entry.n_filters}"
            )
            continue
        for slot, want in zip(slots, entry.filters, strict=True):
            if not slot.metadata_is_authoritative:
                problems.append(f"{entry.channel}: slot {slot.name} is 'adv' metadata, not design")
                continue
            if abs(slot.freq_hz - want.freq_hz) > FREQ_TOL_HZ:
                problems.append(
                    f"{entry.channel}: filter at {slot.freq_hz} Hz, plan says {want.freq_hz}"
                )
            if abs(slot.q - want.q) > Q_TOL:
                problems.append(f"{entry.channel}: filter Q {slot.q}, plan says {want.q}")
            if abs(slot.boost_db - want.gain_db) > GAIN_TOL_DB:
                problems.append(
                    f"{entry.channel}: filter gain {slot.boost_db} dB, plan says {want.gain_db}"
                )
            # ... and each one obeys the reference config's bounds (that is the "derived
            # from the user's reference config" half of this test).
            if not opt.min_frequency_hz <= slot.freq_hz <= opt.max_frequency_hz:
                problems.append(f"{entry.channel}: {slot.freq_hz} Hz outside [optimizer] range")
            if not opt.min_q <= slot.q <= opt.max_q:
                problems.append(f"{entry.channel}: Q {slot.q} outside [optimizer] range")
            if not opt.min_gain_db <= slot.boost_db <= opt.max_gain_db:
                problems.append(
                    f"{entry.channel}: gain {slot.boost_db} dB outside [optimizer] range"
                )
            if opt.cut_only and slot.boost_db > 1e-6:
                problems.append(
                    f"{entry.channel}: boost {slot.boost_db} dB against a cut-only policy"
                )
        boost = sum(max(0.0, slot.boost_db) for slot in slots)
        if boost > opt.max_total_gain_db + 1e-6:
            problems.append(f"{entry.channel}: {boost:.2f} dB of boost over the headroom budget")
    assert not problems, "written preset disagrees with plan/config:\n  " + "\n  ".join(problems)


def test_written_preset_gains_and_delays_match_the_plan(pipeline_plan, artifacts):
    """DGain and Delay per output are the plan's published trim and delay."""
    device = config_io.loads(artifacts.xml.read_bytes(), source="pipeline")
    problems: list[str] = []
    for entry in pipeline_plan.channels:
        channel = device.channel(entry.output)
        if entry.gain_db is not None and abs(channel.gain_db - entry.gain_db) > GAIN_TOL_DB:
            problems.append(
                f"{entry.channel}: DGain {channel.gain_db:.4f} dB, plan published {entry.gain_db}"
            )
        if entry.delay_samples is not None and abs(channel.delay_samples - entry.delay_samples) > 1:
            problems.append(
                f"{entry.channel}: delay {channel.delay_samples} samples, "
                f"plan published {entry.delay_samples}"
            )
    assert not problems, "preset level/timing disagrees with the plan:\n  " + "\n  ".join(problems)


def test_written_preset_bass_management_follows_the_reference_config(
    pipeline_plan, pipeline_bundle, artifacts
):
    """The LR4 corners and BM gains in the preset are the reference config's numbers."""
    config = corpus.reference_config()
    policy = CrossoverPolicy.from_config(config)
    bm_plan = plan_from_rig(pipeline_bundle.rig, policy=policy)
    expected_corner = dict(bm_plan.cutoffs_hz)  # channel name -> corner (Hz)

    device = config_io.loads(artifacts.xml.read_bytes(), source="pipeline")
    problems: list[str] = []
    for entry in pipeline_plan.channels:
        channel = device.channel(entry.output)
        managed = bool(entry.crossover.get("managed", False))
        want_bm = float(config.bass_management.gain_db) if managed else 0.0
        if abs(channel.bm_gain_db - want_bm) > 0.05:
            problems.append(
                f"{entry.channel}: BM_DGain {channel.bm_gain_db:+.2f} dB, reference config says "
                f"{want_bm:+.2f} (managed={managed})"
            )
        if managed:
            corner = expected_corner.get(entry.channel)
            assert corner is not None, f"{entry.channel}: managed but the BM plan has no corner"
            for slot in channel.bm_crossovers.applied:
                if abs(slot.freq_hz - float(corner)) > FREQ_TOL_HZ:
                    problems.append(
                        f"{entry.channel}: BM crossover at {slot.freq_hz} Hz, reference config "
                        f"puts the corner at {corner} Hz"
                    )
            if not channel.bm_crossovers.applied:
                problems.append(f"{entry.channel}: managed but no BM crossover slot is applied")
    # the config's own numbers really are what we claim (a silent config change trips here)
    assert policy.satellite_hz == pytest.approx(float(config.bass_management.crossover_hz))
    assert policy.center_hz == pytest.approx(float(config.bass_management.center_hz))
    assert not problems, (
        "preset bass management disagrees with the reference config:\n  " + "\n  ".join(problems)
    )
