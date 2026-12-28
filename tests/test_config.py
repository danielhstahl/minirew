"""Config loader tests (mini-me4.1): TOML/YAML/JSON, validation, bridges.

The config file is the surface every later ticket reads from, so the tests pin the
contract rather than the implementation: the shipped defaults describe a 5-satellite
+ 2-sub rig, every format round-trips, a bad key or a bad value produces one clear
``ConfigError`` line naming the key, and ``to_rig()`` lands in the object the
acquisition code already uses.
"""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import pytest

from minirew.config import (
    ENV_CONFIG_PATH,
    HARMAN_HT_TARGET_POINTS,
    LAYOUT_PRESETS,
    AppConfig,
    AudioConfig,
    Layout,
    LoggingConfig,
    MicConfig,
    OptimizerLimits,
    Speaker,
    TargetCurve,
    dump_toml,
    load_config,
    load_target_curve_file,
)
from minirew.errors import ConfigError, MinirewError
from minirew.rig import Rig


class TestDefaults:
    def test_shipped_defaults_are_a_5_2_rig(self, reference_config: AppConfig) -> None:
        assert reference_config.layout.name == "5.2"
        assert [s.name for s in reference_config.layout.satellites] == ["L", "R", "C", "SL", "SR"]
        assert [s.name for s in reference_config.layout.subs] == ["SubFront", "SubBack"]
        assert reference_config.audio.samplerate == 48_000
        assert reference_config.audio.output_channels >= 7

    def test_defaults_load_without_a_file(self, temp_workspace: Path) -> None:
        config = load_config(None, env={}, search_paths=[temp_workspace])
        assert config == AppConfig.default()
        assert config.source_path is None

    def test_default_backend_is_the_fake_one_so_no_job_needs_hardware(self) -> None:
        assert AppConfig.default().audio.backend == "fake"


class TestFormats:
    def test_toml_round_trip_is_lossless(self, tmp_path: Path) -> None:
        config = AppConfig.default()
        path = tmp_path / "minirew.toml"
        config.save(path)
        loaded = AppConfig.load(path)
        assert loaded.to_mapping() == config.to_mapping()
        assert loaded.source_path == path

    def test_yaml_round_trip_is_lossless(self, tmp_path: Path) -> None:
        config = AppConfig.default()
        path = tmp_path / "minirew.yaml"
        config.save(path)
        assert "speakers:" in path.read_text()
        assert AppConfig.load(path).to_mapping() == config.to_mapping()

    def test_json_round_trip_is_lossless(self, tmp_path: Path) -> None:
        config = AppConfig.default()
        path = tmp_path / "minirew.json"
        config.save(path)
        assert AppConfig.load(path).to_mapping() == config.to_mapping()

    def test_yaml_file_is_read_the_way_an_operator_writes_one(self, tmp_path: Path) -> None:
        path = tmp_path / "rig.yaml"
        path.write_text(
            "\n".join(
                [
                    "audio:",
                    "  input_device: UMIK-2",
                    "  samplerate: 96000",
                    "mic:",
                    "  calibration_path: cal/umik.txt",
                    "  weighting: a",
                    "layout:",
                    "  name: 2.1",
                    "  speakers:",
                    "    - {name: L, output: 1, role: satellite}",
                    "    - {name: R, output: 2, role: satellite}",
                    "    - {name: Sub, output: 3, role: sub, band_hz: [20, 150]}",
                ]
            )
        )
        config = AppConfig.load(path)
        assert config.audio.samplerate == 96_000
        assert config.mic.calibration_path == "cal/umik.txt"
        assert config.mic.weighting == "a"
        assert config.layout.names == ("L", "R", "Sub")

    def test_unknown_format_suffix_is_named(self, tmp_path: Path) -> None:
        path = tmp_path / "config.ini"
        path.write_text("[audio]\n")
        with pytest.raises(ConfigError, match="unsupported config format"):
            AppConfig.load(path)

    def test_missing_file_is_reported_not_raised_as_oserror(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="not found"):
            AppConfig.load(tmp_path / "nope.toml")

    def test_dump_toml_helper_writes_scalars_tables_and_arrays(self) -> None:
        text = dump_toml({"a": 1, "b": {"c": [1.5, 2.0]}, "d": [{"e": "x"}, {"e": "y"}]})
        assert text.startswith("a = 1")
        assert "\n[b]\n" in text
        assert text.count("[[d]]") == 2
        import tomllib

        assert tomllib.loads(text) == {
            "a": 1,
            "b": {"c": [1.5, 2.0]},
            "d": [{"e": "x"}, {"e": "y"}],
        }


class TestResolution:
    def test_explicit_path_wins_over_the_environment(self, tmp_path: Path) -> None:
        explicit = tmp_path / "explicit.toml"
        explicit.write_text('[mic]\nweighting = "a"\n')
        env_file = tmp_path / "env.toml"
        env_file.write_text('[mic]\nweighting = "c"\n')
        assert load_config(explicit, env={ENV_CONFIG_PATH: str(env_file)}).mic.weighting == "a"
        assert load_config(None, env={ENV_CONFIG_PATH: str(env_file)}).mic.weighting == "c"

    def test_env_pointing_at_nothing_is_an_error(self, temp_workspace: Path) -> None:
        with pytest.raises(ConfigError, match=ENV_CONFIG_PATH):
            load_config(None, env={ENV_CONFIG_PATH: str(temp_workspace / "gone.toml")})

    def test_default_file_names_are_searched_in_order(self, tmp_path: Path) -> None:
        (tmp_path / "minirew.toml").write_text("[audio]\nsamplerate = 44100\n")
        (tmp_path / "minirew.yaml").write_text("audio:\n  samplerate: 96000\n")
        assert load_config(None, env={}, search_paths=[tmp_path]).audio.samplerate == 44_100
        (tmp_path / "minirew.toml").unlink()
        assert load_config(None, env={}, search_paths=[tmp_path]).audio.samplerate == 96_000

    def test_source_path_records_where_it_came_from(self, tmp_path: Path) -> None:
        path = tmp_path / "minirew.toml"
        path.write_text("")
        assert load_config(None, env={}, search_paths=[tmp_path]).source_path == path


class TestValidation:
    def test_unknown_key_is_rejected_with_its_name(self) -> None:
        with pytest.raises(ConfigError, match="audio.deviace"):
            AppConfig.from_toml('[audio]\ndeviace = "Flex HT"\n')

    def test_out_of_range_values_name_the_key(self) -> None:
        cases = {
            '[audio]\nbackend = "pulsa"\n': "audio.backend",
            '[mic]\nweighting = "q"\n': "mic.weighting",
            "[optimizer]\nmin_q = 5.0\nmax_q = 1.0\n": "optimizer",
            "[optimizer]\nmin_frequency_hz = 100.0\nmax_frequency_hz = 50.0\n": "optimizer",
            '[target]\nkind = "file"\n': "target",
            '[target]\nkind = "points"\npoints = []\n': "target",
            "[audio]\ninput_channels = 1\nreference_input_channel = 2\n": "reference_input_channel",
        }
        for text, needle in cases.items():
            with pytest.raises(ConfigError) as excinfo:
                AppConfig.from_toml(text)
            assert needle in str(excinfo.value), f"{text!r} -> {excinfo.value}"

    def test_error_text_does_not_leak_pydantic_boilerplate(self) -> None:
        with pytest.raises(ConfigError) as excinfo:
            AppConfig.from_toml('[audio]\nbackend = "pulsa"\n')
        assert "Value error, " not in str(excinfo.value)

    def test_invalid_toml_and_yaml_say_so(self) -> None:
        with pytest.raises(ConfigError, match="invalid TOML"):
            AppConfig.from_toml("[audio\nbackend =")
        with pytest.raises(ConfigError, match="invalid YAML"):
            AppConfig.from_yaml("audio: [unclosed\n")
        with pytest.raises(ConfigError, match="invalid JSON"):
            AppConfig.from_json("{,")
        with pytest.raises(ConfigError, match="expected a mapping"):
            AppConfig.from_yaml("- just\n- a list\n")
        with pytest.raises(ConfigError, match="unknown config format"):
            AppConfig.loads("x", fmt="ini")


class TestLayout:
    def test_layout_name_is_checked_against_the_speakers(self) -> None:
        with pytest.raises(ConfigError, match="promises 5 satellites"):
            Layout.from_mapping({"name": "5.2", "speakers": [{"name": "L", "output": 1}]})

    def test_free_form_layout_names_are_allowed(self) -> None:
        layout = Layout.from_mapping(
            {"name": "bedroom", "speakers": [{"name": "L", "output": 1, "role": "satellite"}]}
        )
        assert layout.names == ("L",)

    def test_duplicate_names_and_duplicate_outputs_are_refused(self) -> None:
        with pytest.raises(ConfigError, match="duplicate speaker"):
            Layout.from_mapping(
                {"name": "x", "speakers": [{"name": "L", "output": 1}, {"name": "L", "output": 2}]}
            )
        with pytest.raises(ConfigError, match="duplicate output"):
            Layout.from_mapping(
                {"name": "x", "speakers": [{"name": "L", "output": 1}, {"name": "R", "output": 1}]}
            )

    def test_presets_match_their_own_names(self) -> None:
        for name in LAYOUT_PRESETS:
            layout = Layout.preset(name)
            satellites, subs = name.split(".")
            assert len(layout.satellites) == int(satellites)
            assert len(layout.subs) == int(subs)
        assert Layout.preset("2.1").names == ("L", "R", "Sub")
        with pytest.raises(ConfigError, match="unknown layout"):
            Layout.preset("13.7")

    def test_speaker_lookup_and_helpers(self) -> None:
        layout = Layout.preset("5.2")
        assert layout.speaker("SubFront").is_sub is True
        assert layout.speaker("L").output_index == 0
        assert layout.max_output() == 7
        with pytest.raises(ConfigError, match="no speaker"):
            layout.speaker("BackWall")

    def test_group_defaults_follow_the_role(self) -> None:
        assert Speaker(name="S", output=3, role="sub").group == "subs"
        assert Speaker(name="S", output=3).group == "mains"

    def test_subset_disables_everything_else(self, reference_config: AppConfig) -> None:
        subset = reference_config.subset(["L", "R"])
        assert [s.name for s in subset.layout.enabled] == ["L", "R"]
        with pytest.raises(ConfigError, match="unknown speaker"):
            reference_config.subset(["Tel"])

    def test_louder_subs_only_moves_the_subs(self, reference_config: AppConfig) -> None:
        louder = reference_config.with_louder_subs(80.0)
        assert [s.spl_target_db for s in louder.layout.satellites] == [75.0] * 5
        assert [s.spl_target_db for s in louder.layout.subs] == [80.0, 80.0]
        # model_copy, not mutation: the original config is untouched
        assert [s.spl_target_db for s in reference_config.layout.subs] == [75.0, 75.0]


class TestTargetCurve:
    def test_house_curve_is_bass_heavy_and_rolls_off_at_the_top(self) -> None:
        curve = TargetCurve(kind="harman")
        low, mid, high = curve.evaluate([60.0, 1_000.0, 16_000.0])
        assert low > mid > high
        assert mid == pytest.approx(0.0, abs=0.1)
        assert curve.base_points() == HARMAN_HT_TARGET_POINTS

    def test_flat_and_points_curves(self) -> None:
        flat = TargetCurve(kind="flat")
        assert np.allclose(flat.evaluate([50.0, 1_000.0, 12_000.0]), 0.0)
        points = TargetCurve(kind="points", points=[[100.0, 3.0], [1_000.0, 0.0]])
        assert points.evaluate([100.0]) == pytest.approx([3.0])
        # interpolated in log frequency, like every other curve in minirew
        log_fraction = math.log2(550.0 / 100.0) / math.log2(1_000.0 / 100.0)
        assert points.evaluate([550.0]) == pytest.approx([3.0 * (1.0 - log_fraction)])
        # outside the table the ends are held, not extrapolated to zero
        assert points.evaluate([20.0]) == pytest.approx([3.0])
        assert points.evaluate([20_000.0]) == pytest.approx([0.0])

    def test_shelf_and_tilt_are_added_on_top(self) -> None:
        base = TargetCurve(kind="flat").evaluate([60.0, 1_000.0, 4_000.0])
        shelfy = TargetCurve(kind="flat", shelf_db=6.0, shelf_hz=120.0).evaluate([60.0, 1e3, 4e3])
        assert shelfy[0] > base[0] + 5.0
        assert shelfy[1] == pytest.approx(base[1])
        assert shelfy[2] == pytest.approx(base[2])
        tilted = TargetCurve(kind="flat", tilt_db_per_octave=-3.0).evaluate([500.0, 4_000.0])
        assert tilted[1] - tilted[0] == pytest.approx(-3.0 * 3.0, abs=0.01)
        # curve_points() is the same curve, sampled for plotting
        plotted = TargetCurve(kind="flat", shelf_db=6.0, shelf_hz=120.0).curve_points()
        grid = np.array([f for f, _ in plotted])
        values = np.array([g for _, g in plotted])
        assert np.allclose(
            values, TargetCurve(kind="flat", shelf_db=6.0, shelf_hz=120.0).evaluate(grid)
        )

    def test_curve_file_is_parsed_and_sorted(self, tmp_path: Path) -> None:
        path = tmp_path / "target.txt"
        path.write_text("# freq  dB\n1000\t0.0\n100\t+3.0\n")
        config = AppConfig.from_toml(f'[target]\nkind = "file"\npath = "{path}"\n')
        assert config.target.base_points() == ((100.0, 3.0), (1_000.0, 0.0))
        assert config.target.evaluate([100.0]) == pytest.approx([3.0])

    def test_bad_curve_file_names_the_line(self, tmp_path: Path) -> None:
        path = tmp_path / "target.txt"
        path.write_text("1000 0.0\nnope 3.0\n")
        with pytest.raises(ConfigError, match=":2:"):
            load_target_curve_file(path)
        empty = tmp_path / "empty.txt"
        empty.write_text("# nothing\n")
        with pytest.raises(ConfigError, match="no frequency/level pairs"):
            load_target_curve_file(empty)
        with pytest.raises(ConfigError, match="not found"):
            load_target_curve_file(tmp_path / "gone.txt")


class TestOptimizerLimits:
    def test_out_of_range_filters_are_rejected_with_a_reason(self) -> None:
        limits = OptimizerLimits()
        assert limits.reject_reason(frequency_hz=500.0, gain_db=-3.0, q=4.0) is None
        assert "frequency" in str(limits.reject_reason(frequency_hz=12_000.0, gain_db=0, q=1))
        assert "gain" in str(limits.reject_reason(frequency_hz=500.0, gain_db=-40.0, q=4.0))
        assert "Q" in str(limits.reject_reason(frequency_hz=500.0, gain_db=0.0, q=99.0))
        assert "not allowed" in str(
            limits.reject_reason(kind="allpass", frequency_hz=500.0, gain_db=0.0, q=1.0)
        )

    def test_clamp_snaps_to_the_step_and_the_range(self) -> None:
        limits = OptimizerLimits(gain_step_db=0.5, min_gain_db=-12.0, max_gain_db=12.0)
        assert limits.clamp_gain(3.3) == 3.5
        assert limits.clamp_gain(-40.0) == -12.0
        assert limits.clamp_gain(99.0) == 12.0

    def test_limits_come_from_the_file(self) -> None:
        config = AppConfig.from_toml(
            "[optimizer]\nmax_filters_per_output = 4\nmax_gain_db = 6.0\ngain_step_db = 1.0\n"
        )
        assert config.optimizer.max_filters_per_output == 4
        assert config.optimizer.clamp_gain(3.3) == 3.0
        assert config.optimizer.reject_reason(frequency_hz=100.0, gain_db=8.0, q=1.0)


class TestShippedExample:
    """``configs/minirew.example.toml`` is documentation that has to stay true."""

    example = Path(__file__).resolve().parent.parent / "configs" / "minirew.example.toml"

    def test_the_example_file_loads(self) -> None:
        config = AppConfig.load(self.example)
        assert config.layout.name == "5.2"
        assert config.audio.backend == "fake", "the shipped example must not need hardware"
        assert config.target.kind == "harman"

    def test_the_example_matches_the_model_defaults(self) -> None:
        """If a default changes, the commented example has to be updated in the same PR."""
        example = AppConfig.load(self.example).to_mapping()
        defaults = AppConfig.default().to_mapping()
        for section in ("audio", "mic", "target", "optimizer", "logging"):
            assert example[section] == defaults[section], f"configs example drifted: {section}"
        assert example["runs_root"] == defaults["runs_root"]

    def test_the_example_becomes_the_reference_rig(self) -> None:
        rig = AppConfig.load(self.example).to_rig()
        assert [c.name for c in rig.channels] == [
            "L",
            "R",
            "C",
            "SL",
            "SR",
            "SubFront",
            "SubBack",
        ]
        assert len(rig.enabled_channels) == 7


class TestBridges:
    def test_mic_model_shares_the_rig_vocab_and_normalises(self) -> None:
        """`[mic] model` and the rig file's `mic_model` are one vocabulary, not two.

        The value is the nominal dBV/Pa behind every dB SPL number, so both surfaces have to accept
        the same names and canonicalise them the same way - and reject the rest before a measurement.
        """
        config = AppConfig.from_toml('[mic]\nmodel = "UMIK-1"\n')
        assert config.mic.model == "umik1"
        assert config.to_rig().mic_model == "umik1"
        with pytest.raises(Exception, match="must be one of"):
            AppConfig.from_toml('[mic]\nmodel = "umik3"\n')

    def test_to_rig_carries_devices_mic_and_layout(self) -> None:
        config = AppConfig.from_toml(
            "\n".join(
                [
                    'name = "studio"',
                    "[audio]",
                    "  samplerate = 96000",
                    "  input_channels = 2",
                    "  reference_output = 1",
                    "  reference_input_channel = 2",
                    "[mic]",
                    '  calibration_path = "cal/umik.txt"',
                    '  weighting = "a"',
                    "[layout]",
                    '  name = "2.1"',
                    "  speakers = [",
                    '    {name = "L", output = 1, position_m = [-1.5, 2.6, 0.9]},',
                    '    {name = "R", output = 2, position_m = [1.5, 2.6, 0.9]},',
                    '    {name = "Sub", output = 3, role = "sub", band_hz = [20, 150]},',
                    "  ]",
                ]
            )
        )
        rig = config.to_rig()
        assert isinstance(rig, Rig)
        assert rig.name == "studio"
        assert rig.samplerate == 96_000
        assert rig.calibration_file == "cal/umik.txt"
        assert rig.spl_weighting == "a"
        assert (rig.reference_output, rig.reference_input_channel) == (1, 2)
        assert [c.name for c in rig.channels] == ["L", "R", "Sub"]
        assert [c.kind for c in rig.channels] == ["satellite", "satellite", "sub"]
        # the configured band is what gets measured, not the kind's default sweep
        assert rig.channel("Sub").band_hz == pytest.approx((20.0, 150.0))
        assert rig.channel("L").band_hz == pytest.approx((100.0, 20_000.0))
        assert rig.channel("Sub").default_sweep().duration_s > 0
        # and the simulated backend the rig drives agrees about the geometry
        assert rig.channel("L").position_m == pytest.approx((-1.5, 2.6, 0.9))

    def test_mic_calibration_path_reaches_the_calibrator(self, tmp_path: Path) -> None:
        config = AppConfig.from_toml(f'[mic]\ncalibration_path = "{tmp_path / "missing.txt"}"\n')
        with pytest.raises(MinirewError, match="not set|not found"):
            config.mic.load_calibration()
        with pytest.raises(ConfigError, match="not set"):
            MicConfig().load_calibration()
        assert MicConfig().calibration_path is None
        assert MicConfig(calibration_path="").calibration_path is None

    def test_logging_section_configures_the_logger(self) -> None:
        config = AppConfig.from_toml('[logging]\nlevel = "debug"\nformat = "JSON"\n')
        assert config.logging == LoggingConfig(level="DEBUG", format="json")
        assert AudioConfig(input_latency_correction_s=0.012).input_latency_correction_s == 0.012
