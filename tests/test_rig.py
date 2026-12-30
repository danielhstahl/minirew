"""Rig definition tests: the reference 5.2 rig, TOML/JSON round trip, validation."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from minirew.errors import ConfigError, PlanningError
from minirew.rig import ChannelSpec, Rig, reference_positions, reference_rig
from minirew.signals import place_in_channels

ROOT = Path(__file__).resolve().parents[1]
RIG_FILE = ROOT / "rigs" / "ht52.toml"


def test_reference_rig_is_the_documented_5_2_setup() -> None:
    rig = reference_rig()
    assert rig.name
    assert rig.samplerate == 48_000
    assert rig.input_device.upper().startswith("UMIK")
    assert "Flex" in rig.output_device
    names = [c.name for c in rig.channels]
    assert names == ["L", "R", "C", "SL", "SR", "SubFront", "SubBack"]
    assert sum(1 for c in rig.channels if c.is_sub) == 2
    assert sum(1 for c in rig.channels if not c.is_sub) == 5
    # Outputs are one-based, unique and cover 1..7.
    assert sorted(c.output for c in rig.channels) == [1, 2, 3, 4, 5, 6, 7]
    assert rig.output_channel_count() == 7


def test_levels_follow_the_workflow_of_record() -> None:
    rig = reference_rig()
    for channel in rig.channels:
        assert channel.spl_target_db == pytest.approx(75.0)
        spec = rig.sweep_for(channel)
        assert spec.level_dbfs == pytest.approx(-20.0)
        if channel.is_sub:
            assert (spec.low_hz, spec.high_hz) == pytest.approx((10.0, 150.0))
        else:
            assert (spec.low_hz, spec.high_hz) == pytest.approx((100.0, 20_000.0))


def test_geometry_is_sane() -> None:
    rig = reference_rig()
    mlp = rig.position("mlp")
    for channel in rig.channels:
        assert channel.position_m is not None
        distance = mlp.distance_to(channel.position_m)
        assert 0.3 < distance < 12.0, f"{channel.name} is {distance:.2f} m from the MLP"
    # Front speakers in front, surrounds behind, left right of centre.
    assert rig.channel("L").position_m[1] > 0 and rig.channel("SL").position_m[1] < 0
    assert rig.channel("L").position_m[0] < 0 < rig.channel("R").position_m[0]


def test_positions_selectable() -> None:
    rig = reference_rig()
    assert [p.name for p in rig.positions] == ["mlp", "left", "right"]
    assert [p.name for p in rig.select_positions(["right"])] == ["right"]
    with pytest.raises(PlanningError):
        rig.select_positions(["nowhere"])
    with pytest.raises(PlanningError):
        rig.select_channels(["L", "ghost"])


def test_selection_by_name_and_group() -> None:
    rig = reference_rig()
    assert [c.name for c in rig.select_channels(["L", "C"])] == ["L", "C"]
    assert [c.name for c in rig.select_channels(["L,C"])] == ["L", "C"]
    assert [c.name for c in rig.select_channels(["all"])] == [c.name for c in rig.enabled_channels]
    subs = [c.name for c in rig.enabled_channels if c.is_sub]
    assert subs == ["SubFront", "SubBack"]
    assert rig.channel("L").group == "mains"
    with pytest.raises(PlanningError):
        rig.channel("nope")


def test_disabled_channels_are_not_measured() -> None:
    rig = reference_rig()
    rig.channel("SR").enabled = False
    assert [c.name for c in rig.enabled_channels] == ["L", "R", "C", "SL", "SubFront", "SubBack"]
    with pytest.raises(PlanningError):
        rig.select_channels(["SR"])


def test_targets_drive_the_trim_solver() -> None:
    rig = reference_rig()
    targets = rig.targets()
    assert len(targets) == 7
    assert all(t.target_spl_db == pytest.approx(75.0) for t in targets)


def test_duplicate_output_rejected() -> None:
    rig = Rig(
        name="dupe",
        channels=[
            ChannelSpec("A", 1, "satellite"),
            ChannelSpec("B", 1, "satellite"),
        ],
    )
    with pytest.raises(ConfigError):
        rig.validate()


def test_a_partial_sweep_table_edits_the_kind_reference() -> None:
    """`sweep = { level_dbfs = -30 }` edits the kind's reference sweep; it does not replace it.

    Naming only a level is how a rig with a hot amp measures the room quieter (docs/quickstart.md
    §5.1). It used to inherit the bare `SweepSpec()` defaults, which silently retuned a sub from
    its 10-150 Hz band to the satellite's 100 Hz-20 kHz - a rig file that reads fine and measures
    nothing useful.
    """
    rig = Rig.from_mapping(
        {
            "name": "quiet",
            "channels": [
                {"name": "L", "output": 1, "sweep": {"level_dbfs": -30}},
                {"name": "SubFront", "output": 6, "kind": "sub", "sweep": {"level_dbfs": -30}},
            ],
        }
    )
    sub = rig.channel("SubFront").default_sweep()
    assert (sub.low_hz, sub.high_hz) == pytest.approx((10.0, 150.0))
    assert sub.duration_s == pytest.approx(8.0)
    assert sub.level_dbfs == pytest.approx(-30.0)
    main = rig.channel("L").default_sweep()
    assert (main.low_hz, main.high_hz) == pytest.approx((100.0, 20_000.0))
    assert main.duration_s == pytest.approx(6.0)
    assert main.level_dbfs == pytest.approx(-30.0)


def test_an_unknown_mic_model_is_a_config_error_at_load(tmp_path: Path) -> None:
    """`mic_model` is the dBFS-to-dB-SPL scale, so a typo must not ride silently into a measurement.

    Before this it loaded happily, was ignored entirely by the simulated backend, and surfaced as a
    bare `ValueError` from inside the calibration path on real hardware.
    """
    rig = reference_rig()
    rig.mic_model = "umik3"
    with pytest.raises(ConfigError, match=r"mic_model must be one of"):
        rig.validate()


def test_mic_model_aliases_are_normalised_on_load(tmp_path: Path) -> None:
    """`UMIK-1` in the file and `umik1` in the manifest are the same mic."""
    rig = reference_rig()
    rig.mic_model = "UMIK-1"
    path = tmp_path / "mic.toml"
    rig.save(path)
    assert Rig.load(path).mic_model == "umik1"


def test_a_full_sweep_table_still_overrides_everything() -> None:
    """The other half: naming the band must win over the kind's reference, as before."""
    rig = Rig.from_mapping(
        {
            "name": "explicit",
            "channels": [
                {
                    "name": "SubFront",
                    "output": 6,
                    "kind": "sub",
                    "sweep": {"fstart": 20.0, "fend": 120.0, "duration_s": 4.0},
                }
            ],
        }
    )
    spec = rig.channel("SubFront").default_sweep()
    assert (spec.low_hz, spec.high_hz) == pytest.approx((20.0, 120.0))
    assert spec.duration_s == pytest.approx(4.0)
    assert spec.level_dbfs == pytest.approx(-20.0)


def test_an_unknown_kind_reports_the_rig_error_even_with_a_sweep_table() -> None:
    """The kind is checked before the sweep, so the message stays the useful one."""
    with pytest.raises(ConfigError, match="kind must be one of"):
        ChannelSpec.from_mapping(
            {"name": "X", "output": 1, "kind": "satelite", "sweep": {"level_dbfs": -30}}
        )


def test_toml_round_trip(tmp_path: Path) -> None:
    rig = reference_rig()
    rig.spl_weighting = "a"
    rig.smoothing = ["1/6", "1/3"]
    path = tmp_path / "roundtrip.toml"
    rig.save(path)
    text = path.read_text(encoding="utf-8")
    assert "[[channels]]" in text and "[[positions]]" in text
    loaded = Rig.load(path)
    assert loaded.to_json_dict() == rig.to_json_dict()
    assert loaded.spl_weighting == "a"
    assert loaded.channel("C").name == "C"


def test_json_round_trip(tmp_path: Path) -> None:
    rig = reference_rig()
    path = tmp_path / "rig.json"
    rig.save(path)
    assert json.loads(path.read_text(encoding="utf-8"))["channels"][0]["output"] == 1
    assert Rig.load(path).to_json_dict() == rig.to_json_dict()


def test_shipped_rig_file_parses_and_matches_the_reference() -> None:
    """The rig file the operator edits must stay valid and complete."""
    if not RIG_FILE.is_file():
        pytest.skip("rigs/ht52.toml not shipped")
    rig = Rig.load(RIG_FILE)
    assert len(rig.enabled_channels) == 7
    assert rig.input_device and rig.output_device
    assert len(rig.positions) >= 3
    for channel in rig.enabled_channels:
        spec = rig.sweep_for(channel)
        assert spec.level_dbfs == pytest.approx(-20.0)
        assert spec.low_hz < spec.high_hz


def test_bad_rig_file_reports_the_problem(tmp_path: Path) -> None:
    bad = tmp_path / "bad.toml"
    bad.write_text(
        'name = "x"\n[[channels]]\nname = "L"\noutput = 0\nkind = "satellite"\n', encoding="utf-8"
    )
    with pytest.raises(ConfigError):
        Rig.load(bad)
    worse = tmp_path / "worse.toml"
    worse.write_text(
        'name = "x"\n[[channels]]\nname = "Q"\noutput = 1\nkind = "fluxcapacitor"\n',
        encoding="utf-8",
    )
    with pytest.raises(ConfigError):
        Rig.load(worse)


def test_bad_weighting_is_rejected() -> None:
    rig = reference_rig()
    rig.spl_weighting = "q"
    with pytest.raises(ConfigError):
        rig.validate()


def test_summary_lists_the_load() -> None:
    text = reference_rig().summary()
    assert "5 satellite" in text and "2 sub" in text


def test_reference_positions_cover_the_documented_three() -> None:
    assert [p.name for p in reference_positions()] == ["mlp", "left", "right"]
    assert reference_positions()[0].xyz_m == pytest.approx((0.0, 0.0, 1.1))


def test_from_mapping_rejects_unknown_keys_so_typos_are_caught() -> None:
    data = reference_rig().to_json_dict()
    data["sometime_in_the_future"] = True
    with pytest.raises(ConfigError):
        Rig.from_mapping(data)


def test_a_rig_output_number_is_the_alsa_slot_plus_one() -> None:
    """`output = N` means ALSA/`speaker-test` channel `N - 1`, with no channel map in between.

    That is the entire translation between the rig file and `speaker-test`, and it is arithmetic on
    the slot, never on the name: ALSA calls channel 4 "center" in a six-channel map while a
    WaveSpeak map calls channel 2 that, so a rig written from the printed *names* is wrong by
    however the map happens to be ordered. Pinning the slot keeps the two index spaces from silently
    drifting apart.
    """
    rig = reference_rig()
    sweep = np.ones(8)
    for name, alsa_channel in (("L", 0), ("R", 1), ("C", 2), ("SubFront", 5)):
        channel = rig.channel(name)
        buffer = place_in_channels(sweep, rig.output_channel_count(), channel.output_index)
        live = [i for i in range(buffer.shape[1]) if np.any(buffer[:, i])]
        assert live == [alsa_channel], f"{name}: rig output {channel.output} drove ALSA {live}"
