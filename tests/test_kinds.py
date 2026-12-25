"""The shared measurement-kind vocabulary (``mini-pep.6``: one word for one measurement).

The API took ``kind: ["ir"]``; the CLI said ``minirew measure ir``.  Both names for the same
thing is fine, two *rules* for what a kind means is not: the sweep a level reading uses, the
order the kinds run in, and the spelling a client may send must be decided in one place or
the CLI and the API will drift into measuring different things under the same word.

That place is :mod:`minirew.kinds`, and this file pins:

* the canonical order and the accepted aliases (``spl`` is a level reading, not a fourth kind);
* that a bad kind is a refusal naming the ones that exist, from both spellings;
* that a level-only rig gets the short probe sweep and nothing else changes - the reason
  ``minirew measure spl`` is a fast command rather than six full sweeps;
* that a run's manifest records the kinds it actually ran, so a re-plan does not guess.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from conftest import api_rig_document
from minirew.errors import ConfigError
from minirew.kinds import (
    DEFAULT_KINDS,
    LEVEL_PROBE_S,
    MEASUREMENT_KINDS,
    cli_kinds,
    kinds_of_manifest,
    resolve_kinds,
    rig_for_kinds,
)
from minirew.rig import Rig


@pytest.fixture
def rig() -> Rig:
    return Rig.from_mapping(api_rig_document())


@pytest.fixture
def long_sweep_rig(rig: Rig) -> Rig:
    """The fixture rig with the multi-second sweep an actual room gets played for."""
    return replace(
        rig,
        channels=[
            replace(channel, sweep=replace(channel.default_sweep(), duration_s=8.0))
            for channel in rig.channels
        ],
    )


class TestSpelling:
    def test_the_canonical_order_is_the_order_a_run_uses(self) -> None:
        assert MEASUREMENT_KINDS == ("level", "sweep", "ir")
        # A request in a silly order still runs in the pipeline's order.
        assert resolve_kinds(["ir", "level", "sweep"]) == MEASUREMENT_KINDS

    def test_spl_is_a_level_reading_not_a_fourth_kind(self) -> None:
        assert cli_kinds(["spl"]) == ("level",)
        assert cli_kinds(["SPL", "level"]) == ("level",)
        # ...but it is the CLI's word: the API's vocabulary stays the three canonical kinds,
        # so a client that sends "spl" gets the same refusal it would have got before.
        assert resolve_kinds(["level"]) == ("level",)
        with pytest.raises(ValueError, match="unknown measurement kind 'spl'"):
            resolve_kinds(["spl"])

    def test_nothing_asked_is_the_full_chain(self) -> None:
        assert resolve_kinds([]) == DEFAULT_KINDS == ("ir",)
        assert resolve_kinds(None) == ("ir",)
        assert resolve_kinds(["", " "]) == ("ir",)
        assert cli_kinds([]) == ("ir",), "the CLI's bare `measure` is still an IR run"

    def test_a_bad_kind_names_the_ones_that_exist(self) -> None:
        with pytest.raises(ValueError, match="unknown measurement kind 'wobble'"):
            resolve_kinds(["wobble"])
        with pytest.raises(ConfigError, match="unknown measurement kind 'wobble'"):
            cli_kinds(["wobble"])
        # The CLI's hint is the one an operator reads, so it has to mention its own spellings.
        with pytest.raises(ConfigError, match="'spl'"):
            cli_kinds(["wobble"])
        with pytest.raises(ValueError, match="unknown measurement kind '3'"):
            resolve_kinds([3])


class TestSweepForKinds:
    def test_a_level_only_rig_measures_with_the_probe(self, long_sweep_rig: Rig) -> None:
        rig = long_sweep_rig
        assert rig.channels[0].default_sweep().duration_s > LEVEL_PROBE_S
        probe = rig_for_kinds(rig, ("level",))
        for channel in probe.channels:
            original = rig.channel(channel.name).default_sweep().duration_s
            assert channel.default_sweep().duration_s == min(original, LEVEL_PROBE_S)
        assert probe.channels[0].default_sweep().duration_s == LEVEL_PROBE_S

    def test_a_rig_whose_sweep_is_already_a_probe_is_left_alone(self, rig: Rig) -> None:
        assert rig.channels[0].default_sweep().duration_s <= LEVEL_PROBE_S
        probe = rig_for_kinds(rig, ("level",))
        assert [c.default_sweep().duration_s for c in probe.channels] == [
            c.default_sweep().duration_s for c in rig.channels
        ]

    def test_anything_beyond_a_level_reading_keeps_the_full_sweep(self, rig: Rig) -> None:
        assert rig_for_kinds(rig, ("ir",)) is rig
        assert rig_for_kinds(rig, ("sweep",)) is rig
        assert rig_for_kinds(rig, ("level", "ir")) is rig
        assert rig_for_kinds(rig, ()) is rig

    def test_the_original_rig_is_not_mutated(self, rig: Rig) -> None:
        before = rig.channels[0].default_sweep().duration_s
        rig_for_kinds(rig, ("level",))
        assert rig.channels[0].default_sweep().duration_s == before


class TestManifest:
    def test_a_manifest_says_what_it_ran(self) -> None:
        assert kinds_of_manifest({"kinds": ["ir", "level"]}) == ("level", "ir")
        assert kinds_of_manifest({}) == ("ir",), "a manifest from before kinds ran IRs"
        assert kinds_of_manifest({"kinds": "nonsense"}) == ("ir",)

    def test_the_kinds_a_run_asked_for_survive_a_round_trip(self, rig: Rig) -> None:
        document: dict[str, Any] = {"kinds": list(resolve_kinds(["sweep", "level"]))}
        assert kinds_of_manifest(document) == ("level", "sweep")
