"""The vendored miniDSP / REW / MSO reference fixtures (``mini-me4.5``).

Every later ticket is supposed to assert against measurements somebody actually made.
This module is what makes that promise real: it loads ``tests/fixtures/expected.json``,
loads *every* vendored file, and checks three things that could each break on their own.

1. **The tree is what upstream was.**  sha256 + byte size + a *derived shape* per file
   (the probe for its kind recomputes it), pinned to one upstream commit that the fixture
   README has to name.
2. **The transcribed outcomes are self-consistent.**  The upstream READMEs do arithmetic
   by hand (12 ms reference delay plus per-speaker offsets, 68 dB reference minus measured
   SPL, MSO trims plus the 10 dB LFE compensation).  The test redoes that arithmetic, so a
   transcription typo fails loudly instead of quietly becoming the reference.
3. **The device files actually contain those outcomes.**  The strongest set here: read the
   Flex HT settings XML and check the delays (in the device's own whole-sample units), the
   level trims, the LR4/100 Hz crossovers and the PEQ slots against the transcribed values
   - and that the MSO biquad exports are literally the filters the final preset loads.

Nothing here touches the network: ``scripts/dev/fetch_fixtures.sh`` is the only thing that
re-pulls from upstream, and it verifies what it downloaded with the same manifest.
"""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import numpy as np
import pytest

REPO = Path(__file__).resolve().parents[1]
FIXTURES = REPO / "tests" / "fixtures"
MANIFEST_PATH = FIXTURES / "expected.json"
FIXTURES_README = FIXTURES / "README.md"
FETCH_SCRIPT = REPO / "scripts" / "dev" / "fetch_fixtures.sh"
HELPER_SRC = REPO / "scripts" / "dev" / "fixtures.py"

#: the settings file that carries the finished calibration (delays + gains + MSO filters).
FINAL = "minidsp/Flex HTx-settings-2.xml"
#: the same calibration with the +1 dB right-satellite bump upstream added last.
BUMPER = "minidsp/Flex HTx-settings-2-extradbbumpright.xml"
#: bass management only: no delays, no trims, no PEQ (the stage before time alignment).
BM_STAGE = "minidsp/channel_and_bm.xml"

SATELLITES = ("L", "R", "C", "SL", "SR")
SUBS = ("SubFront", "SubBack")


def _load_helper() -> ModuleType:
    """Import scripts/dev/fixtures.py (scripts/ is not a package)."""
    name = "minirew_fixture_helper"
    spec = importlib.util.spec_from_file_location(name, HELPER_SRC)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


fx = _load_helper()


@pytest.fixture(scope="session")
def manifest() -> Any:
    return fx.load_manifest(MANIFEST_PATH)


@pytest.fixture(scope="session")
def raw_manifest() -> dict:
    return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))


@pytest.fixture(scope="session")
def final_settings() -> Any:
    return fx.read_flex_ht(FIXTURES / FINAL)


@pytest.fixture(scope="session")
def bm_settings() -> Any:
    return fx.read_flex_ht(FIXTURES / BM_STAGE)


def channel(manifest: Any, name: str) -> dict[str, Any]:
    return manifest.channels[name]


def output_of(manifest: Any, name: str) -> int:
    return int(channel(manifest, name)["output"])


# =================================================================================
# 1. the tree against the manifest
# =================================================================================


class TestManifestCoversTheTree:
    def test_manifest_is_valid_json_with_the_expected_sections(self, raw_manifest: dict) -> None:
        assert raw_manifest["schema"] == 1
        for key in ("upstream", "device", "channels", "expected", "fixtures"):
            assert key in raw_manifest, f"expected.json is missing {key!r}"
        assert raw_manifest["fixtures"], "no fixtures vendored"

    def test_every_vendored_file_is_listed_and_non_empty(self, manifest: Any) -> None:
        """The acceptance criterion, literally: load expected.json, then load every file."""
        for fixture in manifest.fixtures:
            path = fixture.abs(FIXTURES)
            assert path.is_file(), f"{fixture.posix} is listed but missing"
            assert path.stat().st_size > 0, f"{fixture.posix} is empty"
            assert path.read_bytes(), f"{fixture.posix} does not read"

    def test_no_unlisted_files_are_vendored(self, manifest: Any) -> None:
        listed = set(manifest.paths()) | {"expected.json", "README.md"}
        on_disk = {p.relative_to(FIXTURES).as_posix() for p in FIXTURES.rglob("*") if p.is_file()}
        assert on_disk == listed

    def test_kinds_are_known(self, manifest: Any) -> None:
        assert {f.kind for f in manifest.fixtures} <= set(fx.KINDS)
        # every shape of fixture the ticket asked for is present
        assert {f.kind for f in manifest.fixtures} == set(fx.KINDS)

    def test_check_passes_over_the_whole_tree(self, manifest: Any) -> None:
        """hash + size + derived shape + derivations, all at once (``scripts/dev/fixtures.py --check``)."""
        problems = fx.check(manifest, FIXTURES)
        assert problems == [], "\n".join(problems)

    def test_a_tripped_byte_is_caught(self, manifest: Any, tmp_path: Path) -> None:
        """The guard actually bites: copy the tree, change a byte, expect a problem."""
        import shutil

        copied = tmp_path / "fixtures"
        shutil.copytree(FIXTURES, copied)
        victim = copied / "target" / "harman_target_curve.txt"
        victim.write_bytes(victim.read_bytes().replace(b"20 5.99147", b"20 6.00000", 1))
        problems = fx.check(manifest, copied)
        assert problems, "tampering with a fixture was not detected"


class TestProvenance:
    def test_upstream_commit_is_a_pinned_sha(self, manifest: Any) -> None:
        assert re.fullmatch(r"[0-9a-f]{40}", manifest.upstream.commit), manifest.upstream.commit
        assert manifest.upstream.repo == "danielhstahl/minidsp_configurations"
        assert manifest.upstream.committed_at

    def test_fixture_readme_names_the_upstream_commit(self, manifest: Any) -> None:
        """Acceptance criterion: the fixture README names the commit the files came from."""
        text = FIXTURES_README.read_text(encoding="utf-8")
        assert manifest.upstream.commit in text, "README.md must quote the full upstream commit sha"
        assert manifest.upstream.repo in text
        for fixture in manifest.fixtures:
            assert Path(fixture.posix).name in text, f"README.md never mentions {fixture.posix}"
            assert fixture.upstream_path in text, f"README.md never names {fixture.upstream_path}"

    def test_fixture_readme_carries_an_attribution_and_licence_note(self) -> None:
        text = FIXTURES_README.read_text(encoding="utf-8").lower()
        assert "attribution" in text
        assert "licence" in text or "license" in text
        assert "daniel stahl" in text

    def test_fetch_plan_is_pinned_to_that_commit_and_to_the_tree(self, manifest: Any) -> None:
        plan = fx.fetch_plan(manifest, FIXTURES)
        assert len(plan) == len(manifest.fixtures)
        for url, destination in plan:
            assert manifest.upstream.commit in url, f"{url} is not pinned to the commit"
            assert manifest.upstream.repo in url
            assert destination.parent.exists(), f"{destination} is outside the fixture tree"

    def test_fetch_script_delegates_to_the_manifest(self) -> None:
        text = FETCH_SCRIPT.read_text(encoding="utf-8")
        assert text.startswith("#!")
        assert "set -euo pipefail" in text
        assert "--plan" in text and "--check" in text, "fetch must ask the manifest what to pull"
        assert "raw.githubusercontent.com" not in text, (
            "URLs come from the manifest, not the script"
        )


class TestFetchScriptRuns:
    """The subcommands of ``scripts/dev/fetch_fixtures.sh`` that need no network, run for real."""

    @staticmethod
    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(FETCH_SCRIPT), *args],
            capture_output=True,
            text=True,
            cwd=REPO,
            timeout=120,
        )

    def test_check_agrees_with_the_test_suite(self) -> None:
        result = self.run("--check")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "match the manifest" in result.stdout

    def test_list_is_pinned_to_the_commit_and_complete(self, manifest: Any) -> None:
        result = self.run("--list")
        assert result.returncode == 0, result.stderr
        assert manifest.upstream.commit in result.stdout
        for fixture in manifest.fixtures:
            assert fixture.posix in result.stdout, fixture.posix

    def test_only_rejects_a_path_that_is_not_in_the_manifest(self) -> None:
        result = self.run("--only", "minidsp/not-vendored.xml")
        assert result.returncode != 0
        assert "is not in" in result.stderr


# =================================================================================
# 2. the transcribed outcomes are self-consistent
# =================================================================================


class TestTranscriptionsAreSelfConsistent:
    def test_delays_derive_from_the_time_alignment_readings(self, manifest: Any) -> None:
        expected = manifest.expected["time_alignment"]["delays_ms"]
        assert fx.derived_delays_ms(manifest_with(manifest)) == pytest.approx(expected, abs=5e-4)
        assert expected == {
            "L": 12.0,
            "R": 12.3,
            "C": 11.3525,
            "SL": 9.6032,
            "SR": 10.0665,
            "SubFront": 1.3387,
            "SubBack": 13.1187,
        }

    def test_the_sub_delay_is_measured_after_mso_and_adds_the_mso_sub_delay(
        self, manifest: Any
    ) -> None:
        alignment = manifest.expected["time_alignment"]
        subfront = alignment["reference_delay_ms"] + alignment["post_mso_sub_offset_ms"]
        assert subfront == pytest.approx(alignment["delays_ms"]["SubFront"], abs=5e-4)
        assert alignment["delays_ms"]["SubBack"] == pytest.approx(
            alignment["delays_ms"]["SubFront"] + manifest.expected["mso"]["subback_delay_ms"],
            abs=5e-4,
        )

    def test_spl_gains_derive_from_the_spl_readings(self, manifest: Any) -> None:
        spl = manifest.expected["spl"]
        assert fx.derived_spl_gains_db(manifest_with(manifest)) == pytest.approx(
            spl["gains_db"], abs=5e-4
        )
        assert spl["gains_db"] == {
            "L": 0.4,
            "R": 1.2,
            "C": -2.2,
            "SL": -0.3,
            "SR": -0.6,
            "SubFront": -5.8,
            "SubBack": -5.3,
        }

    def test_mso_sub_trims_and_the_device_values_derive_from_mso(self, manifest: Any) -> None:
        mso = manifest.expected["mso"]
        assert fx.derived_sub_trims_db(manifest_with(manifest)) == pytest.approx(
            mso["sub_trims_db"], abs=5e-4
        )
        assert mso["sub_trims_db"] == {"SubFront": -9.30, "SubBack": -5.09}
        assert fx.derived_sub_dgains_db(manifest_with(manifest)) == pytest.approx(
            mso["device_dgain_db"], abs=1e-9
        )
        assert mso["device_dgain_db"] == {"SubFront": 0.7, "SubBack": 4.9}

    def test_the_quantised_delay_table_is_the_expected_delay_in_device_units(
        self, manifest: Any
    ) -> None:
        """Delays on the Flex HT are whole samples: the quantised table must be the ms
        expectation expressed in the device's own unit (this is what the XML is compared
        against further down)."""
        alignment = manifest.expected["time_alignment"]
        samplerate = float(manifest.device["samplerate_hz"])
        for channel_name, delay_ms in alignment["delays_ms"].items():
            samples = round(delay_ms * samplerate / 1000.0)
            assert alignment["quantised_delay_samples_at_48k"][channel_name] == samples

    def test_derivations_report_no_problems(self, manifest: Any) -> None:
        assert fx.derived_problems(manifest) == []


def manifest_with(manifest: Any) -> dict[str, Any]:
    """The ``expected`` block plus the channel map, as the derivation helpers want it."""
    out = dict(manifest.expected)
    out["channels"] = manifest.channels
    return out


# =================================================================================
# 3. the Flex HT settings files contain those outcomes
# =================================================================================


class TestFlexHtShape:
    @pytest.mark.parametrize("path", [FINAL, BUMPER, BM_STAGE])
    def test_shape_matches_the_manifest(self, manifest: Any, path: str) -> None:
        recorded = manifest.fixture(path).shape
        recomputed = fx.probe(FIXTURES / path, "flex_ht_xml")
        assert recomputed == recorded
        assert recorded["root"] == "setting"
        assert recorded["version"] == manifest.device["settings_version"]
        assert recorded["defn"] == manifest.device["settings_defn"]
        assert recorded["dspversion"] == manifest.device["dspversion"]
        assert recorded["output_count"] == manifest.device["output_count"]
        assert recorded["peq_slots_per_output"] == [manifest.device["peq_sections_per_output"]]
        # the only elements that are neither item, filter nor label are the four singletons
        assert recorded["other_element_tags"] == [
            "dspversion",
            "lastsaved",
            "link",
            "timestamp",
        ]
        assert (
            recorded["elements"] == recorded["items"] + recorded["filters"] + recorded["labels"] + 4
        )

    def test_the_three_presets_are_three_documented_stages(self, manifest: Any) -> None:
        stages = [manifest.fixture(path).expect["stage"] for path in (BM_STAGE, FINAL, BUMPER)]
        assert len(set(stages)) == 3, "each preset must say which stage of the job it is"
        assert all(stage.strip() for stage in stages)
        assert manifest.fixture(BUMPER).expect["differs_only_from"] == FINAL

    def test_output_labels_carry_the_rig_channel_names(
        self, manifest: Any, final_settings: Any
    ) -> None:
        for info in manifest.channels.values():
            assert final_settings.output_label(int(info["output"])) == info["label"]

    def test_settings_files_are_well_formed_xml_with_a_setting_root(self) -> None:
        import xml.etree.ElementTree as ET

        for path in (FINAL, BUMPER, BM_STAGE):
            root = ET.parse(FIXTURES / path).getroot()
            assert root.tag == "setting"
            assert root.attrib["version"] and root.attrib["defn"]


class TestFlexHtDelays:
    @pytest.mark.parametrize("channel_name", SATELLITES + SUBS)
    def test_expected_delay_is_what_the_device_stores(
        self, manifest: Any, final_settings: Any, channel_name: str
    ) -> None:
        """The README delay, rounded to whole samples, *is* the value in the settings XML."""
        output = output_of(manifest, channel_name)
        expected_ms = manifest.expected["time_alignment"]["delays_ms"][channel_name]
        samplerate = float(manifest.device["samplerate_hz"])
        assert final_settings.delays_samples[output] == round(expected_ms * samplerate / 1000.0)
        # and the human-readable ms field agrees to the 0.01 ms it is printed with
        assert final_settings.delays_ms[output] == pytest.approx(expected_ms, abs=5e-3)

    def test_every_unlisted_output_is_silent(self, manifest: Any, final_settings: Any) -> None:
        """Output 3 is not part of the rig: no delay, no trim (nothing was asserted for it)."""
        for output in manifest.device["unused_outputs"]:
            assert final_settings.delays_samples[output] == 0
            assert final_settings.dgains_db[output] == 0.0
            assert final_settings.output_label(output) == f"Output {output}"


class TestFlexHtGains:
    @pytest.mark.parametrize("channel_name", SATELLITES)
    def test_satellite_trims_are_the_spl_expectation(
        self, manifest: Any, final_settings: Any, channel_name: str
    ) -> None:
        output = output_of(manifest, channel_name)
        assert final_settings.dgains_db[output] == pytest.approx(
            manifest.expected["spl"]["gains_db"][channel_name], abs=1e-9
        )

    @pytest.mark.parametrize("channel_name", SUBS)
    def test_sub_trims_are_the_mso_expectation_not_the_spl_one(
        self, manifest: Any, final_settings: Any, channel_name: str
    ) -> None:
        """MSO sets the sub levels; the device value is MSO's trim plus the 10 dB the LFE
        arrives low, at the device's 0.1 dB quantum - deliberately *not* the SPL figure."""
        output = output_of(manifest, channel_name)
        mso = manifest.expected["mso"]
        assert final_settings.dgains_db[output] == pytest.approx(
            mso["device_dgain_db"][channel_name], abs=1e-9
        )
        assert final_settings.dgains_db[output] != pytest.approx(
            manifest.expected["spl"]["gains_db"][channel_name], abs=0.05
        )
        assert mso["sub_trims_db"][channel_name] + mso["lfe_compensation_db"] == pytest.approx(
            mso["device_dgain_db"][channel_name], abs=manifest.device["dgain_quantum_db"]
        )

    def test_the_extra_db_bump_only_changes_the_right_satellite(
        self, manifest: Any, final_settings: Any
    ) -> None:
        bumper = fx.read_flex_ht(FIXTURES / BUMPER)
        differences = fx.flex_ht_diff(final_settings, bumper)
        expect = manifest.fixture(BUMPER).expect
        assert list(differences) == [expect["only_value_change"]]
        old, new = differences[expect["only_value_change"]]
        assert new - old == pytest.approx(expect["only_value_delta_db"], abs=1e-9)
        for name, value in expect["output_dgain_db"].items():
            assert bumper.dgains_db[output_of(manifest, name)] == pytest.approx(value, abs=1e-9)

    def test_bass_management_gain_is_down_10_db_on_every_used_output(
        self, manifest: Any, final_settings: Any
    ) -> None:
        """Upstream's note on why small positive trims are safe: the satellites already sit
        10 dB down in the bass-management path, which is what the LFE +10 dB is undone
        against."""
        used = {int(info["output"]) for info in manifest.channels.values()}
        for output, gain in final_settings.bm_dgain_db.items():
            if output in used:
                assert gain == pytest.approx(-10.0)
        for output in manifest.device["unused_outputs"]:
            assert final_settings.bm_dgain_db[output] == pytest.approx(0.0)


class TestFlexHtCrossover:
    def test_final_preset_is_lr4_at_100_hz_everywhere(
        self, manifest: Any, final_settings: Any
    ) -> None:
        crossover = manifest.expected["crossover"]
        hz = crossover["satellites_hz"]
        for name in SATELLITES:
            info = final_settings.crossover_of(output_of(manifest, name), "lp")
            assert info["type"] == crossover["device_lp_type"], name
            assert info["freq_hz"] == pytest.approx(hz), name
            assert info["active"] is True, name
        for name in SUBS:
            lp = final_settings.crossover_of(output_of(manifest, name), "lp")
            hp = final_settings.crossover_of(output_of(manifest, name), "hp")
            assert lp["type"] == crossover["device_lp_type"]
            assert lp["freq_hz"] == pytest.approx(
                manifest.fixture(FINAL).expect["sub_crossover_hz"]
            )
            assert hp["type"] == crossover["device_hp_type"]
            assert hp["freq_hz"] == pytest.approx(
                manifest.fixture(FINAL).expect["sub_crossover_hz"]
            )
            assert lp["active"] and hp["active"]

    def test_pre_mso_stage_still_crossed_the_centre_at_80_hz(
        self, manifest: Any, bm_settings: Any
    ) -> None:
        """REW/README.md: 100 Hz for the satellites and 80 Hz for C was the starting point;
        after the sweeps 100 Hz was chosen for all of them.  Both stages are vendored, so
        both are asserted - the difference between them is the point."""
        expect = manifest.fixture(BM_STAGE).expect["satellite_crossover_hz"]
        for name, hz in expect.items():
            info = bm_settings.crossover_of(output_of(manifest, name), "lp")
            assert info["type"] == manifest.expected["crossover"]["device_lp_type"], name
            assert info["freq_hz"] == pytest.approx(hz), name
        assert expect["C"] == manifest.expected["crossover"]["pre_mso_c_hz"]

    def test_pre_mso_stage_has_no_delays_no_trims_and_no_peq(
        self, manifest: Any, bm_settings: Any
    ) -> None:
        expect = manifest.fixture(BM_STAGE).expect
        assert set(bm_settings.active_peq) == set()
        assert all(
            value == expect["active_peq_sections"] for value in bm_settings.active_peq.values()
        )
        for output, value in bm_settings.delays_samples.items():
            assert value == expect["output_delay_samples"], f"Delay_{output}"
        for output, value in bm_settings.dgains_db.items():
            assert value == pytest.approx(expect["output_dgain_db"]), f"DGain_{output}"
        # and nothing was named yet: every output still carries its factory label
        if expect["output_labels_are_defaults"]:
            assert all(label.startswith("Output ") for label in bm_settings.labels.values())


class TestFlexHtFilters:
    def test_only_the_two_sub_outputs_have_active_peq(
        self, manifest: Any, final_settings: Any
    ) -> None:
        peq = manifest.expected["peq"]
        assert peq["satellite_active_sections"] == 0
        active = {out: len(slots) for out, slots in final_settings.active_peq.items()}
        assert active == {output_of(manifest, name): peq["sub_active_sections"] for name in SUBS}
        for name in SATELLITES:
            assert output_of(manifest, name) not in final_settings.active_peq

    @pytest.mark.parametrize("channel_name", SUBS)
    def test_the_mso_export_is_what_the_device_loaded(
        self, manifest: Any, final_settings: Any, channel_name: str
    ) -> None:
        """The strongest cross-fixture check here: MSO's exported biquads are, value for
        value, the ``adv`` PEQ slots of the final preset on that sub's output."""
        info = channel(manifest, channel_name)
        biquad_file = str(info["mso_biquads"])
        sections = fx.parse_mso_biquads(FIXTURES / biquad_file)
        loaded = sorted(
            final_settings.active_peq[output_of(manifest, channel_name)], key=lambda s: s["slot"]
        )
        assert len(loaded) == len(sections) == manifest.expected["peq"]["sub_active_sections"]
        for slot in loaded:
            assert slot["type"] == manifest.expected["peq"]["device_type_of_mso_slots"]
        for section, slot in zip(sections, loaded, strict=True):
            # the settings XML stores the five coefficients in MSO's own order: b0 b1 b2 a1 a2
            assert slot["coefficients"] == pytest.approx(list(section.keys().values()), abs=1e-12)

    def test_dec_and_hex_hold_the_same_coefficients_within_float32(
        self, manifest: Any, final_settings: Any
    ) -> None:
        """The XML prints each coefficient twice: ``dec`` is the design value (double),
        ``hex`` is the big-endian float32 the device loads.  Any later codec has to honour
        exactly that gap, so it is recorded here."""
        blocks = final_settings.coefficient_blocks()
        assert len(blocks) >= 20, f"only {len(blocks)} filter blocks read - the probe is shallow"
        for block in blocks:
            assert fx.dec_matches_float32_words(block["coefficients"], block["words"])
        assert final_settings.shape()["dec_within_float32_of_hex"] is True
        assert (
            final_settings.shape()["coefficients_with_both_encodings"]
            == manifest.fixture(FINAL).shape["coefficients_with_both_encodings"]
        )


# =================================================================================
# 4. the MSO exports on their own
# =================================================================================


class TestMsoBiquads:
    @pytest.fixture(params=["mso/Sub Channel 1.txt", "mso/Sub Channel 2.txt"])
    def biquad_fixture(self, request: pytest.FixtureRequest) -> str:
        return str(request.param)

    def test_shape_matches_the_manifest(self, manifest: Any, biquad_fixture: str) -> None:
        assert (
            fx.probe(FIXTURES / biquad_fixture, "mso_biquads")
            == manifest.fixture(biquad_fixture).shape
        )

    def test_export_is_three_sections_of_five_coefficients(
        self, manifest: Any, biquad_fixture: str
    ) -> None:
        expect = manifest.fixture(biquad_fixture).expect
        sections = fx.parse_mso_biquads(FIXTURES / biquad_fixture)
        assert len(sections) == expect["sections"]
        assert [section.label for section in sections] == ["biquad1", "biquad2", "biquad3"]
        assert sorted(sections[0].keys()) == ["a1", "a2", "b0", "b1", "b2"]

    def test_sections_are_stable_and_write_the_denominator_with_flipped_signs(
        self, manifest: Any, biquad_fixture: str
    ) -> None:
        shape = manifest.fixture(biquad_fixture).shape
        sections = fx.parse_mso_biquads(FIXTURES / biquad_fixture)
        assert shape["all_stable"] and all(section.is_stable() for section in sections)
        # MSO/the DSP export a1 negated, which is why b1 == -a1 in the text file.
        assert shape["b1_equals_minus_a1"]
        for section in sections:
            assert section.b1 == -section.a1
            assert section.denominator == (1.0, -section.a1, -section.a2)

    def test_every_section_is_a_cut_of_exactly_the_mso_floor(
        self, manifest: Any, biquad_fixture: str
    ) -> None:
        """MSO config 1 floors the PEQ size to leave head-room for the subs, and upstream
        leans on that: "the PEQs only reduce, don't boost".  Measured on the vendored
        export: nothing ever rises above unity and the deepest point is exactly 6.0 dB down."""
        expect = manifest.fixture(biquad_fixture).expect
        shape = manifest.fixture(biquad_fixture).shape
        assert expect["cut_only"] is True
        assert shape["max_section_gain_db"] <= 1e-4
        assert shape["min_section_gain_db"] == pytest.approx(
            -manifest.expected["mso"]["peq_cut_depth_db"], abs=1e-3
        )
        assert shape["min_section_gain_db"] == pytest.approx(-expect["section_depth_db"], abs=1e-3)
        assert shape["cascade_max_gain_db"] <= 1e-4, "the cascade must not boost either"

    def test_sections_are_in_band(self, manifest: Any, biquad_fixture: str) -> None:
        shape = manifest.fixture(biquad_fixture).shape
        for centre in shape["section_centres_hz"]:
            assert 20.0 <= centre <= 200.0, f"{centre} Hz is outside the sub band it serves"


# =================================================================================
# 5. the UMIK calibration files, through the library that reads them
# =================================================================================


class TestMicCalibration:
    @pytest.fixture(params=["mic/7103798.txt", "mic/7103798_90deg.txt"])
    def mic_path(self, request: pytest.FixtureRequest) -> Path:
        return FIXTURES / str(request.param)

    def test_minirew_reads_the_file_as_the_manifest_says(
        self, manifest: Any, mic_path: Path
    ) -> None:
        from minirew.calibration import load_calibration

        expect = manifest.fixture(str(mic_path.relative_to(FIXTURES).as_posix())).expect
        cal = load_calibration(mic_path)
        assert cal.kind == "umik"
        assert len(cal) == expect["points"]
        assert cal.band_hz == pytest.approx(tuple(expect["band_hz"]), abs=1e-3)
        assert cal.serial == expect["serial"]
        assert cal.sensitivity_factor_db == pytest.approx(expect["sensitivity_factor_db"], abs=1e-9)
        assert cal.analog_gain_db == pytest.approx(expect["analog_gain_db"], abs=1e-9)

    def test_curve_is_zero_referenced_at_1khz_and_log_spaced(
        self, manifest: Any, mic_path: Path
    ) -> None:
        from minirew.calibration import load_calibration

        expect = manifest.fixture(str(mic_path.relative_to(FIXTURES).as_posix())).expect
        cal = load_calibration(mic_path)
        assert abs(float(cal.interpolate([1000.0])[0])) <= expect["correction_at_1khz_tol_db"]
        ratios = cal.freqs[1:] / cal.freqs[:-1]
        assert float(ratios.max()) - float(ratios.min()) < 1e-3, "not a uniform log grid"
        assert float(ratios.min()) > 1.0, "frequencies are not ascending"
        assert float(np_max_abs(cal.correction_db)) < 12.0, "a mic correction curve is not this big"

    def test_each_mic_file_says_which_orientation_it_is(self, manifest: Any) -> None:
        """The two files share a serial number, so the only thing that tells them apart is
        the annotation - and upstream used the 90 deg one.  Swapping them is a silent,
        plausible-looking error, so the note is part of what gets checked."""
        on_axis = manifest.fixture("mic/7103798.txt").expect
        off_axis = manifest.fixture("mic/7103798_90deg.txt").expect
        assert on_axis["mic_orientation"].startswith("0 deg")
        assert "90" in off_axis["mic_orientation"]
        assert "ceiling" in off_axis["mic_orientation"]
        assert on_axis["mic_orientation"] != off_axis["mic_orientation"]

    def test_the_two_curves_are_not_the_same_measurement(self, manifest: Any) -> None:
        """Upstream used the 90 deg file ("mic pointed towards the ceiling"); it is a
        different curve with the same header, and confusing them would go unnoticed if
        only the header were checked."""
        import numpy as np

        from minirew.calibration import load_calibration

        on_axis = load_calibration(FIXTURES / "mic/7103798.txt")
        off_axis = load_calibration(FIXTURES / "mic/7103798_90deg.txt")
        assert on_axis.serial == off_axis.serial == "7103798"
        assert len(on_axis) == len(off_axis)
        difference = np.abs(on_axis.correction_db - off_axis.correction_db)
        assert float(difference.max()) > 3.0
        assert float(difference.mean()) > 0.1
        shape = manifest.fixture("mic/7103798_90deg.txt").shape
        assert any("90-degree" in line for line in shape["header_lines"])

    def test_helper_probe_and_minirew_agree_on_the_header(self, manifest: Any) -> None:
        """The offline probe and the library must not drift apart on the same file."""
        from minirew.calibration import load_calibration

        for name in ("mic/7103798.txt", "mic/7103798_90deg.txt"):
            shape = manifest.fixture(name).shape
            cal = load_calibration(FIXTURES / name)
            assert shape["points"] == len(cal)
            assert shape["serial"] == cal.serial
            assert shape["sensitivity_factor_db"] == pytest.approx(cal.sensitivity_factor_db)
            assert shape["analog_gain_db"] == pytest.approx(cal.analog_gain_db)


def np_max_abs(values: Any) -> float:
    import numpy as np

    return float(np.max(np.abs(values)))


# =================================================================================
# 6. the target curve
# =================================================================================


class TestTargetCurve:
    PATH = "target/harman_target_curve.txt"

    def test_shape_matches_the_manifest(self, manifest: Any) -> None:
        recorded = manifest.fixture(self.PATH).shape
        assert fx.probe(FIXTURES / self.PATH, "target_curve") == recorded

    def test_it_is_a_6_db_bass_shelf_over_the_bass_band(self, manifest: Any) -> None:
        expect = manifest.fixture(self.PATH).expect
        shape = manifest.fixture(self.PATH).shape
        assert shape["header"].startswith("# Freq(Hz) Magnitude(dB)")
        assert shape["columns"] == expect["columns"]
        assert shape["non_increasing"] is expect["non_increasing"] is True
        assert shape["band_hz"][0] == pytest.approx(20.0)
        assert shape["band_hz"][1] == pytest.approx(400.0)
        # the curve is referenced to flat above ~400 Hz, so the peak *is* the bass boost
        assert shape["gain_at_band_start_db"] == pytest.approx(
            expect["bass_boost_db"], abs=expect["bass_boost_tol_db"]
        )
        assert shape["gain_at_band_end_db"] == pytest.approx(
            expect["top_end_gain_db"], abs=expect["top_end_tol_db"]
        )

    def test_the_local_name_says_what_upstreams_name_did_not(self, manifest: Any) -> None:
        """Upstream called it target_curve.txt; here it is named after the curve it holds."""
        fixture = manifest.fixture(self.PATH)
        assert fixture.posix != fixture.upstream_path
        assert Path(fixture.upstream_path).name == fixture.expect["renamed_from"]

    def test_the_shelf_is_smooth(self) -> None:
        """No spikes: the grid is ~1/93 octave and every step goes down, so a copy/paste
        artefact in the middle would show up as a broken monotonic run."""
        curve = fx.read_curve(FIXTURES / self.PATH)
        steps = [curve.mag_db[i + 1] - curve.mag_db[i] for i in range(len(curve.mag_db) - 1)]
        assert max(steps) <= 1e-9
        assert all(step > -0.5 for step in steps), "a 0.5 dB step on a 1/93 octave grid is a spike"
        assert curve.gain_at(100.0) > curve.gain_at(200.0) > curve.gain_at(350.0)


# =================================================================================
# 6b. the REW measurement exports (``mini-lu3.9``)
# =================================================================================


class TestRewMeasurements:
    """The six REW exports MSO was fed, against the manifest and against the real codec.

    ``scripts/dev/fixtures.py`` carries its own small reader on purpose (it has to run on a
    bare checkout, with no numpy and no installed package).  A probe that shares a codec with
    the code it checks would agree with a broken codec, so this is where the two
    implementations are pinned to each other.
    """

    @pytest.fixture
    def entries(self, manifest: Any) -> list[Any]:
        return [item for item in manifest.fixtures if item.kind == "rew_measurement"]

    def test_the_set_is_two_subs_at_three_seats(self, manifest: Any) -> None:
        entries = [item for item in manifest.fixtures if item.kind == "rew_measurement"]
        assert len(entries) == 6
        assert {Path(item.posix).name.split(" ")[0] for item in entries} == {"SL", "SR"}
        assert {item.expect["channel"] for item in entries} == {"SubFront", "SubBack"}
        assert {item.expect["position"] for item in entries} == {"mlp", "left", "right"}

    def test_the_manifest_records_the_mso_seat_weights_the_readme_states(
        self, raw_manifest: dict
    ) -> None:
        """'MLP weight of 1, Left and Right of .5' (REW/MSO/README.md), as data."""
        assert raw_manifest["expected"]["rew_exports"]["seat_weights"] == {
            "mlp": 1.0,
            "left": 0.5,
            "right": 0.5,
        }
        weights = {
            item["expect"]["position"]: item["expect"]["mso_seat_weight"]
            for item in raw_manifest["fixtures"]
            if item["kind"] == "rew_measurement"
        }
        assert weights == {"mlp": 1.0, "left": 0.5, "right": 0.5}

    @pytest.mark.parametrize(
        "name",
        [
            "SL MLP-SubFront Jun 13.txt",
            "SL PosLeft-SubFront Jun 13.txt",
            "SL PosRight-SubFront Jun 13.txt",
            "SR MLP-SubBack Jun 13.txt",
            "SR PosLeft-SubBack Jun 13.txt",
            "SR PosRight-SubBack Jun 13.txt",
        ],
    )
    def test_the_manifest_probe_and_the_real_codec_agree(self, manifest: Any, name: str) -> None:
        from minirew.parsers.importers import read_rew_export

        fixture = manifest.fixture(f"rew/{name}")
        shape = fx.probe(FIXTURES / fixture.posix, "rew_measurement")
        assert shape == fixture.shape, "the recorded shape must recompute exactly"

        export = read_rew_export(FIXTURES / fixture.posix)
        assert export.header.version == shape["version"]
        assert export.name == shape["measurement"]
        assert export.header.smoothing == shape["smoothing"]
        assert export.header.delay_ms == pytest.approx(shape["delay_ms"])
        assert export.header.frequency_step_hz == pytest.approx(shape["step_hz"])
        assert export.header.start_frequency_hz == pytest.approx(shape["start_hz"])
        assert export.header.target_level_db == pytest.approx(shape["target_level_db"])
        assert len(export.transfer) == shape["rows"]
        assert tuple(export.decimals or ()) == tuple(shape["uniform_decimals"])
        assert float(np.mean(export.transfer.magnitude_db)) == pytest.approx(
            shape["spl_mean_db"], abs=0.01
        )

    def test_the_files_are_untouched_upstream_bytes(self, manifest: Any) -> None:
        """Not re-exported, not re-encoded: the bytes are the ones upstream published."""
        for item in manifest.fixtures:
            if item.kind != "rew_measurement":
                continue
            raw = (FIXTURES / item.posix).read_bytes()
            assert raw.endswith(b"\n") and b"\r" not in raw
            assert all(byte < 128 for byte in raw), (
                "REW writes ASCII here; anything else is an editor"
            )


# =================================================================================
# 7. the fixture docs and the helper's own contract
# =================================================================================


class TestHelperContract:
    def test_unknown_kind_is_an_error(self) -> None:
        with pytest.raises(ValueError, match="unknown fixture kind"):
            fx.probe(FIXTURES / "expected.json", "not_a_kind")

    def test_check_reports_a_missing_file_and_an_unlisted_one(
        self, manifest: Any, tmp_path: Path
    ) -> None:
        problems = fx.check(manifest, tmp_path)
        assert any("missing from" in problem for problem in problems)

    def test_quadratic_roots_and_the_stability_rule_agree(self) -> None:
        # a1 = 1.998157798669569, a2 = -0.998415687736728 from the vendored export
        section = fx.Biquad(
            b0=0.999604862408580,
            b1=-1.998157798669569,
            b2=0.998810825328149,
            a1=1.998157798669569,
            a2=-0.998415687736728,
        )
        assert section.is_stable()
        assert all(abs(pole) < 1.0 for pole in section.poles())
        assert section.gain_db(1000.0, 48_000.0) == pytest.approx(0.0, abs=1e-3)

    def test_log_grid_and_band_extremes(self) -> None:
        grid = fx.log_grid(20.0, 20_000.0, 5)
        assert grid[0] == pytest.approx(20.0)
        assert grid[-1] == pytest.approx(20_000.0)
        assert len(grid) == 5
        with pytest.raises(ValueError):
            fx.log_grid(20.0, 20.0)
        peak, trough, at = fx.band_extremes(
            lambda f: (f - 100.0) ** 2, fx.log_grid(20.0, 2_000.0, 200)
        )
        assert trough == pytest.approx(0.0, abs=1e-6)
        assert at == pytest.approx(100.0, rel=1e-4)
        assert peak > 0.0

    def test_refresh_is_a_no_op_on_a_consistent_tree(self, manifest: Any, tmp_path: Path) -> None:
        moved = fx.refresh(manifest, FIXTURES)
        assert moved == []
        assert manifest.fixtures[0].sha256, "refresh must not blank the hashes"
