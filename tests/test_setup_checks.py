"""``minirew doctor`` - one command that says whether this box is ready to measure (mini-hv3.2).

The command's whole job is to answer correctly on a machine that is *not* ready, so the tests
are built out of failure states rather than happy paths: a rig file that names a microphone
that is not plugged in, a calibration path pointing at a file that is on another machine, a
udev rule that never got installed, a daemon that is up but cannot open the node, a control
API with the wrong token. Each one is a synthetic box built out of ``tmp_path`` - the
``DoctorContext`` takes its ``/sys``, its ``/dev``, its ``/etc/udev/rules.d`` and its
environ as arguments precisely so that these states are constructible on the machine running
the test.

The acceptance bullets are their own class at the top: ``minirew doctor`` and
``minirew --json doctor`` on a machine with no sound card and no Flex HT exit 0, name every
check it ran and every one it skipped, and every row that is not ``ok`` says what to do.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

import pytest

from minirew import setup_checks
from minirew.audio_io import DeviceInfo, RateCheck
from minirew.cli import main
from minirew.config import AppConfig
from minirew.setup_checks import (
    CHECK_NAMES,
    FAIL,
    OK,
    SKIP,
    WARN,
    Check,
    DoctorContext,
    DoctorReport,
    check_audio_stack,
    check_calibration,
    check_config,
    check_devices,
    check_hook,
    check_interpreter,
    check_minidsp,
    check_package,
    check_remote,
    check_rig,
    check_store,
    check_summaries,
    check_udev,
    describe_config_source,
    install_kind,
    python_pin,
    run_checks,
    unknown_checks,
    usb_pairs_from_rule,
)

#: Spelled-out counts, so a page that says "all eleven" is checked against the registry.
COUNT_WORDS = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "thirteen": 13,
    "fourteen": 14,
    "fifteen": 15,
}

REPO = Path(__file__).resolve().parents[1]
MIC_CAL = REPO / "tests" / "fixtures" / "mic" / "7103798.txt"
MINIDSP_RULE = REPO / "deploy" / "udev" / "99-minirew-minidsp.rules"


# ---------------------------------------------------------------------------------
# building a box out of tmp_path
# ---------------------------------------------------------------------------------


def make_box(tmp_path: Path, **kw: Any) -> DoctorContext:
    """A box with nothing in it: no config file, no USB tree, no rules installed, no daemon.

    Every path a check is allowed to look at is redirected into ``tmp_path``, so the result
    does not depend on the machine running the test - which is the same reason the command
    takes them as arguments in the first place.
    """
    box = tmp_path / "box"
    for name in ("runs", "sys", "dev", "etc", "repo"):
        (box / name).mkdir(parents=True, exist_ok=True)
    defaults: dict[str, Any] = {
        "backend": "fake",
        "environ": {},
        "cwd": box,
        "repo_root": box / "repo",
        "sys_root": box / "sys",
        "dev_path": box / "dev",
        "udev_target": box / "etc",
        "asound_cards": box / "cards",
        "timeout_s": 0.2,
    }
    defaults.update(kw)
    return DoctorContext(**defaults)


def write_rule(directory: Path, body: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "99-minirew-test.rules"
    path.write_text(body, encoding="utf-8")
    return path


def usb_tree(sys_root: Path, vendor: str, product: str) -> None:
    """Make the kernel look like it enumerated ``vendor:product``."""
    device = sys_root / "bus" / "usb" / "devices" / "2-1"
    device.mkdir(parents=True)
    (device / "idVendor").write_text(f"{vendor}\n", encoding="ascii")
    (device / "idProduct").write_text(f"{product}\n", encoding="ascii")


def stub_devices(monkeypatch: pytest.MonkeyPatch, devices: list[DeviceInfo]) -> None:
    """Give the ``alsa`` backend a device list (and a rate answer) of our own."""

    class Stub:
        name = "alsa"

        def devices(self) -> list[DeviceInfo]:
            return devices

        def rate_support(
            self, samplerate: float, *, kind: str = "output", device: Any = None, channels: int = 1
        ) -> RateCheck:
            return RateCheck.yes()

    monkeypatch.setattr("minirew.audio_io.get_backend", lambda name="fake", **kw: Stub())


# ---------------------------------------------------------------------------------
# the acceptance bullets
# ---------------------------------------------------------------------------------


class TestTheCommandOnABoxWithNothing:
    """No sound card, no Flex HT: it must answer, and answer with exit 0."""

    def test_doctor_exits_zero_and_names_every_check(self, capsys: pytest.CaptureFixture) -> None:
        assert main(["doctor"]) == 0
        text = capsys.readouterr().out
        for name in CHECK_NAMES:
            assert f"{name}" in text, f"the table never mentioned the {name} check"
        assert "ready to measure" in text

    def test_json_doctor_is_machine_readable(self, capsys: pytest.CaptureFixture) -> None:
        assert main(["--json", "doctor"]) == 0
        payload = json.loads(capsys.readouterr().out)
        assert {c["name"] for c in payload["checks"]} == set(CHECK_NAMES)
        assert payload["ok"] is True and payload["exit_code"] == 0
        assert payload["counts"]["fail"] == 0
        for row in payload["checks"]:
            assert row["status"] in (OK, WARN, FAIL, SKIP)

    def test_every_hardware_check_skips_rather_than_crashes(
        self, capsys: pytest.CaptureFixture
    ) -> None:
        """The CI-safety clause, row by row: no hardware means skip, never fail."""
        assert main(["--json", "doctor"]) == 0
        rows = {c["name"]: c for c in json.loads(capsys.readouterr().out)["checks"]}
        for name in ("devices", "minidsp", "udev", "remote", "calibration", "config"):
            assert rows[name]["status"] == SKIP, f"{name} should skip on a bare box: {rows[name]}"

    def test_no_row_that_is_not_ok_is_left_without_a_fix(
        self, capsys: pytest.CaptureFixture
    ) -> None:
        """The other half of the ticket: a failure that does not name a fix is a shrug."""
        assert main(["--json", "doctor"]) == 0
        for row in json.loads(capsys.readouterr().out)["checks"]:
            if row["status"] in (WARN, FAIL):
                assert row.get("hint"), f"{row['name']} warned without saying what to do"

    def test_strict_changes_only_the_exit_code(self, capsys: pytest.CaptureFixture) -> None:
        main(["--json", "doctor"])
        plain = json.loads(capsys.readouterr().out)
        main(["--json", "doctor", "--strict"])
        strict = json.loads(capsys.readouterr().out)
        assert [c["name"] for c in plain["checks"]] == [c["name"] for c in strict["checks"]]
        if plain["counts"]["warn"]:
            assert strict["exit_code"] == 1 and plain["exit_code"] == 0

    def test_an_unknown_check_name_is_a_refusal_that_lists_the_real_ones(
        self, capsys: pytest.CaptureFixture
    ) -> None:
        assert main(["doctor", "--only", "not-a-check"]) == 2
        err = capsys.readouterr().err
        assert "not-a-check" in err and "calibration" in err

    def test_list_checks_names_what_each_check_answers(self, capsys: pytest.CaptureFixture) -> None:
        assert main(["doctor", "--list-checks"]) == 0
        text = capsys.readouterr().out
        for name in CHECK_NAMES:
            assert name in text
        assert check_summaries()["calibration"]


class TestTheVerdict:
    def test_a_failure_is_exit_one_and_a_warning_is_not(self) -> None:
        report = DoctorReport(checks=[Check("x", WARN)], backend="fake")
        assert report.exit_code == 0
        assert not report.strict_ok
        assert DoctorReport(checks=[Check("x", FAIL)], backend="fake").exit_code == 1

    def test_strict_promotes_a_warning_to_a_failure(self) -> None:
        report = DoctorReport(checks=[Check("x", WARN)], backend="fake", strict=True)
        assert report.exit_code == 1
        assert report.ok  # the box does measure; --strict is a house-rule choice

    def test_summary_counts_every_status(self) -> None:
        report = DoctorReport(
            checks=[Check("a", OK), Check("b", WARN), Check("c", FAIL), Check("d", SKIP)]
        )
        assert report.counts() == {OK: 1, WARN: 1, FAIL: 1, SKIP: 1}
        assert "1 failed" in report.summary()

    def test_table_and_dict_carry_the_fix(self) -> None:
        report = DoctorReport(checks=[Check("x", FAIL, "why", "do this")])
        assert "do this" in report.table()
        assert report.to_dict()["checks"][0]["hint"] == "do this"

    def test_a_check_that_raises_becomes_a_row_instead_of_a_traceback(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        def boom(_: DoctorContext) -> Check:
            raise RuntimeError("I fell over")

        monkeypatch.setattr(setup_checks, "CHECKS", (("crash", boom),))
        report = run_checks(make_box(tmp_path))
        assert [c.status for c in report.checks] == [WARN]
        assert "I fell over" in report.checks[0].detail


# ---------------------------------------------------------------------------------
# package, config, rig: what this install is and what it read
# ---------------------------------------------------------------------------------


class TestPackageAndConfig:
    def test_package_says_the_version_and_how_it_was_installed(self) -> None:
        result = check_package()
        assert result.status == OK
        assert "minirew" in result.detail

    def test_install_kind_is_one_of_the_three_spellings(self) -> None:
        assert install_kind()[0] in ("editable", "wheel", "source")

    def test_no_config_file_is_a_skip_that_says_how_to_make_one(self, tmp_path: Path) -> None:
        result = check_config(make_box(tmp_path))
        assert result.status == SKIP
        assert "minirew config --out" in result.hint

    def test_the_resolved_file_is_named_and_the_model_validated(self, tmp_path: Path) -> None:
        box = make_box(tmp_path)
        path = box.cwd / "minirew.toml"
        path.write_text('[audio]\nbackend = "fake"\ninput_device = "UMIK-2"\n', encoding="utf-8")
        config, error = setup_checks.resolve_config(str(path))
        assert error is None and config is not None
        result = check_config(
            DoctorContext(
                config=config,
                config_source=f"--config {path}",
                backend="fake",
                cwd=box.cwd,
                environ={},
            )
        )
        assert result.status == OK and str(path) in result.detail

    def test_a_config_that_does_not_validate_fails_with_the_reason(self, tmp_path: Path) -> None:
        path = tmp_path / "minirew.toml"
        path.write_text("[audio]\nsamplerate = 3\n", encoding="utf-8")
        config, error = setup_checks.resolve_config(str(path))
        assert config is None and error
        result = check_config(
            make_box(tmp_path, config=config, config_error=error, config_source=f"--config {path}")
        )
        assert result.status == FAIL and "samplerate" in result.detail

    def test_the_config_resolution_order_is_said_out_loud(self, tmp_path: Path) -> None:
        assert describe_config_source("mine.toml").startswith("--config mine.toml")
        assert "$MINIREW_CONFIG" in describe_config_source(None, environ={"MINIREW_CONFIG": "x"})
        (tmp_path / "minirew.toml").write_text("", encoding="utf-8")
        assert describe_config_source(None, environ={}, cwd=tmp_path) == "./minirew.toml"
        assert "built-in defaults" in describe_config_source(None, environ={}, cwd=tmp_path / "no")

    def test_a_missing_file_named_by_the_environment_is_a_failure(self, tmp_path: Path) -> None:
        config, error = setup_checks.resolve_config(
            None, environ={"MINIREW_CONFIG": str(tmp_path / "gone.toml")}
        )
        assert config is None and "gone.toml" in (error or "")

    def test_the_rig_row_says_which_of_the_four_it_used(self, tmp_path: Path) -> None:
        assert check_rig(make_box(tmp_path)).status == OK
        missing = make_box(tmp_path, rig_path=str(tmp_path / "norig.toml"))
        result = check_rig(missing)
        assert result.status == FAIL and "norig.toml" in result.detail
        assert "no profile" in check_rig(make_box(tmp_path, profile="home")).detail

    def test_the_rig_row_counts_the_outputs_it_found(self, tmp_path: Path) -> None:
        result = check_rig(make_box(tmp_path))
        assert "7 enabled output(s)" in result.detail and "mic_model=" in result.detail


# ---------------------------------------------------------------------------------
# the interpreter: `.python-version` is only a pin if doctor says whether you are on it
# ---------------------------------------------------------------------------------


class TestInterpreterAgainstThePin:
    """The gap this closes: the pin exists, and a `.venv` built from another interpreter agrees.

    `mini-hv3.1` pins the interpreter and `scripts/setup/bootstrap.sh` warns when `.venv` is
    not it, but `doctor` - the command the README, the quickstart and the CI test job all
    point at for "is this box ready?" - printed the running interpreter as a detail and
    called the row ok either way. A box on 3.14, where no CI job has ever run, said "ready".
    """

    def pinned_box(self, tmp_path: Path, pin: str, **kw: Any) -> DoctorContext:
        box = make_box(tmp_path, **kw)
        (box.repo_root / ".python-version").write_text(pin, encoding="utf-8")
        return box

    def test_the_pinned_interpreter_says_so(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setattr(setup_checks, "running_python", lambda: "3.12.7")
        result = check_interpreter(self.pinned_box(tmp_path, "3.12\n"))
        assert result.status == OK
        assert "3.12" in result.detail and ".python-version" in result.detail

    def test_a_patch_pin_is_matched_down_to_the_patch(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setattr(setup_checks, "running_python", lambda: "3.12.7")
        assert check_interpreter(self.pinned_box(tmp_path, "3.12.7")).status == OK
        result = check_interpreter(self.pinned_box(tmp_path, "3.12.6"))
        assert result.status == WARN and "3.12.6" in result.detail

    def test_a_different_interpreter_warns_and_names_the_fix(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        monkeypatch.setattr(setup_checks, "running_python", lambda: "3.14.5")
        result = check_interpreter(self.pinned_box(tmp_path, "3.12"))
        assert result.status == WARN
        assert "3.14.5" in result.detail and "3.12" in result.detail
        assert "uv python install 3.12" in result.hint

    def test_a_matrix_leg_that_named_its_own_interpreter_is_a_skip(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """The ci.yml matrix deliberately runs 3.11/3.13; `UV_PYTHON` is how it says so."""
        monkeypatch.setattr(setup_checks, "running_python", lambda: "3.13.3")
        box = self.pinned_box(tmp_path, "3.12", environ={"UV_PYTHON": "3.13"})
        result = check_interpreter(box)
        assert result.status == SKIP and "UV_PYTHON" in result.detail

    def test_a_tree_that_pins_nothing_has_nothing_to_compare(self, tmp_path: Path) -> None:
        result = check_interpreter(make_box(tmp_path))
        assert result.status == SKIP and ".python-version" in result.detail

    def test_an_installed_package_with_no_checkout_is_a_skip(self, tmp_path: Path) -> None:
        box = make_box(tmp_path, repo_root=None)
        assert check_interpreter(box).status == SKIP

    def test_the_pin_file_is_read_like_uv_reads_it(self, tmp_path: Path, monkeypatch) -> None:
        """Comments and blanks are allowed, the first real line wins, whitespace is noise."""
        monkeypatch.setattr(setup_checks, "running_python", lambda: "3.12.7")
        box = self.pinned_box(tmp_path, "# the interpreter the CI jobs install\n\n  3.12  \n")
        assert check_interpreter(box).status == OK
        assert python_pin(box.repo_root) == "3.12"
        assert python_pin(tmp_path / "nowhere") == ""

    def test_the_row_is_registered_right_after_the_package_row(self) -> None:
        assert CHECK_NAMES[0] == "package" and CHECK_NAMES[1] == "interpreter"

    def test_the_cli_prints_the_row(self, capsys: pytest.CaptureFixture) -> None:
        assert main(["--json", "doctor", "--only", "interpreter"]) == 0
        rows = json.loads(capsys.readouterr().out)["checks"]
        assert [r["name"] for r in rows] == ["interpreter"]


# ---------------------------------------------------------------------------------
# the prose that counts the checks
# ---------------------------------------------------------------------------------


class TestTheCheckCountIsWrittenCorrectly:
    """Every page that counts the checks has to count the ones that exist."""

    def test_readme_names_the_check_count_and_every_check(self) -> None:
        text = (REPO / "README.md").read_text(encoding="utf-8")
        row = next(line for line in text.splitlines() if line.startswith("| `doctor` |"))
        spelled = re.search(r"implemented: (\w+) checks", row)
        assert spelled, "README's doctor row must say how many checks there are"
        assert COUNT_WORDS[spelled.group(1)] == len(CHECK_NAMES)
        for name in CHECK_NAMES:
            assert name in row, f"README's doctor row does not list the {name} check"

    def test_the_prose_lists_of_the_checks_name_them_all(self) -> None:
        """Two pages list the checks inline; a new row has to appear in both."""
        for page in (REPO / "docs" / "cli.md", REPO / "docs" / "quickstart.md"):
            lines = [
                line
                for line in page.read_text(encoding="utf-8").splitlines()
                if "one line per check" in line
            ]
            assert lines, f"{page.name} no longer lists the checks anywhere"
            for name in CHECK_NAMES:
                assert name in lines[0], f"{page.name} does not name the {name} check"

    def test_the_sample_transcript_has_a_row_for_each_check(self) -> None:
        """The example output is what a first-time reader compares against."""
        text = (REPO / "docs" / "cli.md").read_text(encoding="utf-8")
        sample = next(b for b in text.split("```") if "doctor (alsa)" in b)
        for name in CHECK_NAMES:
            assert re.search(rf"^(ok|warn|fail|skip)\s+{name}\b", sample, re.M), (
                f"docs/cli.md's sample doctor output has no {name} row"
            )

    def test_docs_cli_md_names_every_check_and_counts_them_twice(self) -> None:
        text = (REPO / "docs" / "cli.md").read_text(encoding="utf-8")
        spelled = re.findall(r"all (\w+) (?:checks|are named)", text)
        assert spelled, "docs/cli.md must say how many checks doctor runs"
        for word in spelled:
            assert COUNT_WORDS[word] == len(CHECK_NAMES), f"docs/cli.md says {word}"
        for name in CHECK_NAMES:
            assert f"| `{name}` |" in text, f"docs/cli.md has no row for the {name} check"


# ---------------------------------------------------------------------------------
# audio, devices, calibration: the three ways a rig is not wired
# ---------------------------------------------------------------------------------


class TestAudioStack:
    def test_a_missing_libportaudio_is_named_as_the_package_it_is(
        self, monkeypatch, tmp_path
    ) -> None:
        monkeypatch.setattr(setup_checks, "portaudio_library", lambda: None)
        monkeypatch.setattr(
            setup_checks,
            "import_sounddevice",
            lambda: (None, "OSError: PortAudio library not found"),
        )
        result = check_audio_stack(make_box(tmp_path, backend="alsa"))
        assert result.status == FAIL
        assert "libportaudio2" in result.hint

    def test_the_same_failure_is_a_warning_when_the_backend_is_fake(
        self, monkeypatch, tmp_path
    ) -> None:
        monkeypatch.setattr(setup_checks, "portaudio_library", lambda: None)
        monkeypatch.setattr(
            setup_checks,
            "import_sounddevice",
            lambda: (None, "OSError: PortAudio library not found"),
        )
        result = check_audio_stack(make_box(tmp_path))
        assert result.status == WARN and "fake" in result.detail

    def test_an_import_that_works_reports_the_library_and_the_api_count(
        self, monkeypatch, tmp_path
    ) -> None:
        class Stub:
            @staticmethod
            def query_api_info() -> list[dict[str, str]]:
                return [{"name": "ALSA"}, {"name": "JACK"}]

            @staticmethod
            def query_devices() -> list[dict[str, int]]:
                return [{}, {}, {}]

        monkeypatch.setattr(setup_checks, "portaudio_library", lambda: "libportaudio.so.2")
        monkeypatch.setattr(setup_checks, "import_sounddevice", lambda: (Stub, ""))
        result = check_audio_stack(make_box(tmp_path, backend="alsa"))
        assert (
            result.status == OK
            and "2 host API(s)" in result.detail
            and "3 device(s)" in result.detail
        )

    def test_a_portaudio_that_refuses_to_start_is_named_too(self, monkeypatch, tmp_path) -> None:
        class Stub:
            @staticmethod
            def query_api_info() -> list[dict[str, str]]:
                raise OSError("ALSA lib cannot connect")

        monkeypatch.setattr(setup_checks, "portaudio_library", lambda: "libportaudio.so.2")
        monkeypatch.setattr(setup_checks, "import_sounddevice", lambda: (Stub, ""))
        result = check_audio_stack(make_box(tmp_path, backend="alsa"))
        assert result.status == FAIL and "cannot connect" in result.detail


def device(name: str, index: int, *, inputs: int = 0, outputs: int = 0) -> DeviceInfo:
    return DeviceInfo(
        name=name, index=index, max_input_channels=inputs, max_output_channels=outputs
    )


class TestDevices:
    def test_the_fake_backend_skips_instead_of_passing(self, tmp_path: Path) -> None:
        result = check_devices(make_box(tmp_path))
        assert result.status == SKIP and "--backend alsa" in result.hint

    def test_the_configured_names_are_found(self, monkeypatch, tmp_path: Path) -> None:
        stub_devices(
            monkeypatch,
            [device("UMIK-2 (hw:1,0)", 1, inputs=2), device("Flex HT (hw:2,0)", 2, outputs=8)],
        )
        result = check_devices(make_box(tmp_path, backend="alsa", config=AppConfig.default()))
        assert result.status == OK, result.detail

    def test_a_name_that_matches_nothing_points_at_the_ones_that_do(
        self, monkeypatch, tmp_path: Path
    ) -> None:
        stub_devices(
            monkeypatch,
            [device("UMIK-1 (hw:1,0)", 1, inputs=2), device("Flex HT (hw:2,0)", 2, outputs=8)],
        )
        config = AppConfig.default()
        config.audio.input_device = "UMIK-2"
        result = check_devices(make_box(tmp_path, backend="alsa", config=config))
        assert result.status == FAIL
        assert "UMIK-1" in result.hint, "the nearest device name is the fix"

    def test_too_few_channels_is_a_failure_with_a_fix(self, monkeypatch, tmp_path: Path) -> None:
        stub_devices(monkeypatch, [device("UMIK-2", 1, inputs=1), device("Tiny", 2, outputs=2)])
        config = AppConfig.default()
        config.audio.output_device = "Tiny"
        config.audio.input_channels = 2
        result = check_devices(make_box(tmp_path, backend="alsa", config=config))
        assert result.status == FAIL and "input_channels=1" in result.hint

    def test_a_backend_that_refuses_to_enumerate_says_so(self, monkeypatch, tmp_path: Path) -> None:
        def explode(name: str = "fake", **kw: Any) -> Any:
            raise RuntimeError("no ALSA here")

        monkeypatch.setattr("minirew.audio_io.get_backend", explode)
        result = check_devices(make_box(tmp_path, backend="alsa"))
        assert result.status == FAIL and "no ALSA here" in result.detail

    def test_a_device_that_will_not_open_at_the_configured_rate_is_named(
        self, monkeypatch, tmp_path: Path
    ) -> None:
        class Stub:
            def devices(self) -> list[DeviceInfo]:
                return [
                    device("UMIK-2", 1, inputs=2),
                    device("Flex HT", 2, outputs=8),
                ]

            def rate_support(self, samplerate, *, kind="output", device=None, channels=1):
                return RateCheck(False, f"{getattr(device, 'name', '?')} wants 44100")

        monkeypatch.setattr("minirew.audio_io.get_backend", lambda name="fake", **kw: Stub())
        result = check_devices(make_box(tmp_path, backend="alsa"))
        assert result.status == FAIL and "44100" in result.detail


class TestCalibration:
    def test_nothing_configured_is_a_skip_with_the_reason_that_matters(self, tmp_path) -> None:
        result = check_calibration(make_box(tmp_path))
        assert result.status == SKIP and "dBFS" in result.detail

    def test_a_path_that_points_nowhere_fails_with_the_path(self, tmp_path: Path) -> None:
        config = AppConfig.default()
        config.mic.calibration_path = str(tmp_path / "gone.txt")
        result = check_calibration(make_box(tmp_path, config=config))
        assert result.status == FAIL and "gone.txt" in result.detail
        assert "calibration_path" in result.hint

    def test_a_file_that_parses_reports_what_it_covers(self, tmp_path: Path) -> None:
        assert MIC_CAL.is_file()
        config = AppConfig.default()
        config.mic.calibration_path = str(MIC_CAL)
        result = check_calibration(make_box(tmp_path, config=config))
        assert result.status == OK, result.detail
        assert "rows" in result.detail and "Hz" in result.detail

    def test_a_file_that_does_not_parse_is_quoted(self, tmp_path: Path) -> None:
        bad = tmp_path / "junk.txt"
        bad.write_text("this is not a calibration file\n", encoding="utf-8")
        config = AppConfig.default()
        config.mic.calibration_path = str(bad)
        result = check_calibration(make_box(tmp_path, config=config))
        assert result.status == FAIL and "junk.txt" in result.detail


# ---------------------------------------------------------------------------------
# minidsp, udev, store, remote, hook: the paths out of the box
# ---------------------------------------------------------------------------------


class TestMinidsp:
    def test_no_hardware_and_no_daemon_is_a_skip(self, tmp_path: Path) -> None:
        result = check_minidsp(make_box(tmp_path))
        assert result.status == SKIP and "no miniDSP on the USB tree" in result.detail

    def test_a_flex_ht_on_the_bus_the_daemon_cannot_see_is_a_failure_with_the_rule(
        self, tmp_path: Path
    ) -> None:
        box = make_box(tmp_path)
        # The rule file is the source of truth for what "our hardware" is, so the fixture
        # has to be a copy of it, not an invented vendor id.
        source = box.repo_root / "deploy" / "udev"
        source.mkdir(parents=True)
        (source / "99-minirew-minidsp.rules").write_text(
            MINIDSP_RULE.read_text(encoding="utf-8"), encoding="utf-8"
        )
        usb_tree(box.sys_root, "2752", "2bca")
        result = check_minidsp(box)
        assert result.status == FAIL, result.detail
        assert "99-minirew-minidsp.rules" in result.hint and "udevadm" in result.hint

    def test_a_daemon_that_lists_a_flex_is_ok(self, tmp_path: Path, monkeypatch) -> None:
        class Device:
            index = 0
            product_name = "Flex HTx"
            verdict = "Flex HTx"
            is_flex_family = True

        monkeypatch.setattr("minirew.device.DaemonClient.list_devices", lambda self: [Device()])
        result = check_minidsp(make_box(tmp_path))
        assert result.status == OK and "Flex HTx" in result.detail

    def test_a_daemon_that_lists_the_wrong_thing_warns(self, tmp_path: Path, monkeypatch) -> None:
        class Device:
            index = 0
            product_name = "Something Else"
            verdict = "Generic"
            is_flex_family = False

        monkeypatch.setattr("minirew.device.DaemonClient.list_devices", lambda self: [Device()])
        result = check_minidsp(make_box(tmp_path))
        assert result.status == WARN and "device probe" in result.hint


class TestUdev:
    def rule_source(self, box: DoctorContext) -> Path:
        source = box.repo_root / "deploy" / "udev"
        source.mkdir(parents=True, exist_ok=True)
        (source / "99-minirew-test.rules").write_text(
            '# a comment\nACTION=="add", ATTRS{idVendor}=="2752", ATTR{id}="flexht"\n',
            encoding="utf-8",
        )
        return source

    def test_no_rule_source_is_a_skip_that_says_why(self, tmp_path: Path) -> None:
        result = check_udev(make_box(tmp_path))
        assert result.status == SKIP and "installed package" in result.detail

    def test_missing_rules_with_no_hardware_skip_but_still_give_the_command(
        self, tmp_path: Path
    ) -> None:
        box = make_box(tmp_path)
        self.rule_source(box)
        result = check_udev(box)
        assert result.status == SKIP
        assert (
            "sudo install -m 0644" in result.hint
            and "udevadm control --reload-rules" in result.hint
        )

    def test_missing_rules_with_the_hardware_attached_warn(self, tmp_path: Path) -> None:
        box = make_box(tmp_path)
        self.rule_source(box)
        (box.asound_cards).write_text(" 1 [U0x46d0x0a  ]: USB-Audio - UMIK-2\n", encoding="utf-8")
        result = check_udev(box)
        assert result.status == WARN and "though the hardware" in result.detail

    def test_installed_and_matching_is_ok_even_with_the_hardware_present(
        self, tmp_path: Path
    ) -> None:
        box = make_box(tmp_path)
        source = self.rule_source(box)
        for rule in source.glob("*.rules"):
            (box.udev_target / rule.name).write_text(rule.read_text(encoding="utf-8"), "utf-8")
        (box.asound_cards).write_text(" 1 [X]: USB-Audio - UMIK-2\n", encoding="utf-8")
        result = check_udev(box)
        assert result.status == OK and "99-minirew-test.rules" in result.detail

    def test_an_older_copy_of_a_rule_is_stale_and_says_so(self, tmp_path: Path) -> None:
        box = make_box(tmp_path)
        self.rule_source(box)
        (box.udev_target / "99-minirew-test.rules").write_text(
            'ACTION=="add", ATTRS{idVendor}=="0000"\n', encoding="utf-8"
        )
        result = check_udev(box)
        assert result.status == WARN and "older copy" in result.detail


class TestStoreRemoteHook:
    def test_a_writable_store_with_room_is_ok(self, tmp_path: Path) -> None:
        result = check_store(make_box(tmp_path))
        assert result.status == OK and "writable" in result.detail

    def test_a_missing_store_warns_with_the_mkdir(self, tmp_path: Path) -> None:
        box = make_box(tmp_path, runs_root=str(tmp_path / "nowhere"))
        result = check_store(box)
        assert result.status == WARN and "mkdir -p" in result.hint

    def test_a_store_the_disk_is_full_of_fails(self, tmp_path: Path, monkeypatch) -> None:
        usage = type("Usage", (), {"total": 10_000, "free": 1024, "used": 9_000})()
        monkeypatch.setattr(setup_checks.shutil, "disk_usage", lambda path: usage)
        result = check_store(make_box(tmp_path))
        assert result.status == FAIL and "free" in result.detail

    def test_a_store_that_refuses_a_write_fails(self, tmp_path: Path) -> None:
        read_only = tmp_path / "locked"
        read_only.mkdir()
        read_only.chmod(0o500)
        try:
            if os.access(read_only, os.W_OK):
                pytest.skip("running as a user who cannot be denied a directory")
            box = make_box(tmp_path, runs_root=str(read_only))
            result = check_store(box)
        finally:
            read_only.chmod(0o700)
        assert result.status == FAIL and "writable" in result.detail

    def test_no_control_api_named_is_a_skip(self, tmp_path: Path) -> None:
        result = check_remote(make_box(tmp_path))
        assert result.status == SKIP and "minirew serve" in result.hint

    def test_a_named_api_that_does_not_answer_fails(self, tmp_path: Path) -> None:
        box = make_box(tmp_path, remote_url="http://127.0.0.1:1/api")
        result = check_remote(box)
        assert result.status == FAIL and "127.0.0.1:1" in result.detail

    def test_a_healthy_api_is_ok_and_says_who_named_it(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setattr(
            "minirew.remote.RemoteClient.health",
            lambda self: {
                "status": "ok",
                "version": "0.1.0",
                "api": "minirew-api/1",
                "backend": "fake",
                "auth": True,
            },
        )
        box = make_box(tmp_path, remote_url="http://box:8080", token="secret")
        result = check_remote(box)
        assert (
            result.status == OK
            and "--remote" in result.detail
            and "token accepted" in result.detail
        )

    def test_auth_required_with_no_token_is_a_warning_about_the_token_var(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        monkeypatch.setattr(
            "minirew.remote.RemoteClient.health",
            lambda self: {"status": "ok", "version": "0.1.0", "auth": True},
        )
        result = check_remote(make_box(tmp_path, remote_url="http://box:8080"))
        assert result.status == WARN and "MINIREW_API_TOKEN" in result.hint

    def test_a_401_names_the_token_as_the_thing_to_fix(self, tmp_path: Path, monkeypatch) -> None:
        def refuse(self: Any) -> dict[str, Any]:
            raise RuntimeError("HTTP 401: bad token")

        monkeypatch.setattr("minirew.remote.RemoteClient.health", refuse)
        result = check_remote(make_box(tmp_path, remote_url="http://box:8080", token="wrong"))
        assert result.status == FAIL and "MINIREW_API_TOKEN" in result.hint

    def test_the_hook_check_delegates_to_hook_status_sh(self, tmp_path: Path) -> None:
        """`mini-hv3.7`: the answers are `hook_status.sh`'s, not a second copy of them."""
        box = make_box(tmp_path)
        script = box.repo_root / "scripts" / "ci" / "hook_status.sh"
        script.parent.mkdir(parents=True)
        script.write_text(
            "#!/usr/bin/env bash\n"
            'echo \'{"ok": false, "exit_code": 3, "problems":'
            ' ["the recorded run used local, but an act-mcp runner is available here"],'
            ' "fix": "make hooks", "lines": {}}\'\nexit 3\n',
            "utf-8",
        )
        result = check_hook(box)
        assert result.status == WARN
        assert "act-mcp runner is available" in result.detail
        assert "make hooks" in result.hint

    def test_a_fresh_clone_says_the_ci_check_is_not_installed(self, tmp_path: Path) -> None:
        """The ticket's sentence, from doctor: not installed, and the one command to fix it."""
        box = make_box(tmp_path)
        script = box.repo_root / "scripts" / "ci" / "hook_status.sh"
        script.parent.mkdir(parents=True)
        script.write_text(
            "#!/usr/bin/env bash\n"
            'echo \'{"ok": false, "exit_code": 1, "problems":'
            ' ["after-commit CI check not installed: make hooks",'
            ' "no run is recorded for HEAD (abc123)"], "fix": "make hooks", "lines": {}}\'\n'
            "exit 1\n",
            "utf-8",
        )
        result = check_hook(box)
        assert result.status == WARN
        assert result.detail.startswith("after-commit CI check not installed: make hooks")
        assert "make hooks" in result.hint

    def test_a_hooked_and_checked_tree_is_ok(self, tmp_path: Path) -> None:
        box = make_box(tmp_path)
        script = box.repo_root / "scripts" / "ci" / "hook_status.sh"
        script.parent.mkdir(parents=True)
        script.write_text(
            "#!/usr/bin/env bash\n"
            'echo \'{"ok": true, "exit_code": 0, "problems": [],'
            ' "lines": {"hook": ["OK", "installed and current"],'
            ' "runner": ["OK", "act-mcp (mcp http://localhost:59054/mcp)"],'
            ' "heartbeat": ["OK", "HEAD abc123 checked by post-commit"]}}\'\n',
            "utf-8",
        )
        result = check_hook(box)
        assert result.status == OK
        assert "checked by post-commit" in result.detail and "act-mcp" in result.detail

    def test_a_hook_status_script_that_answers_nothing_is_a_warning(self, tmp_path: Path) -> None:
        box = make_box(tmp_path)
        script = box.repo_root / "scripts" / "ci" / "hook_status.sh"
        script.parent.mkdir(parents=True)
        script.write_text("#!/usr/bin/env bash\necho 'not json at all'\n", "utf-8")
        result = check_hook(box)
        assert result.status == WARN and "did not answer" in result.detail

    def test_the_hook_check_falls_back_to_the_installer_on_an_older_tree(
        self, tmp_path: Path
    ) -> None:
        """A checkout predating `hook_status.sh` still gets an answer, not a crash."""
        box = make_box(tmp_path)
        script = box.repo_root / "scripts" / "dev" / "install-hooks.sh"
        script.parent.mkdir(parents=True)
        script.write_text(
            "#!/usr/bin/env bash\necho install-hooks: installed and current\n", "utf-8"
        )
        assert check_hook(box).status == OK

    def test_a_stale_hook_warns_with_the_installer_to_rerun(self, tmp_path: Path) -> None:
        box = make_box(tmp_path)
        script = box.repo_root / "scripts" / "dev" / "install-hooks.sh"
        script.parent.mkdir(parents=True)
        script.write_text(
            "#!/usr/bin/env bash\necho 'install-hooks: installed but STALE' >&2\nexit 1\n", "utf-8"
        )
        result = check_hook(box)
        assert result.status == WARN and "STALE" in result.detail and "make hooks" in result.hint

    def test_no_hook_script_is_a_skip(self, tmp_path: Path) -> None:
        assert check_hook(make_box(tmp_path)).status == SKIP

    def test_the_hook_check_asks_the_status_script_that_ships(self) -> None:
        """The delegation target exists, and answers `--json` here (docs/cli.md's `hook` row)."""
        assert (REPO / setup_checks.HOOK_STATUS_SCRIPT).is_file()
        assert setup_checks.HOOK_STATUS_SCRIPT.name == "hook_status.sh"


# ---------------------------------------------------------------------------------
# the helpers the checks are built out of
# ---------------------------------------------------------------------------------


class TestHelpers:
    def test_the_usb_pairs_come_from_the_rule_file_we_ship(self, tmp_path: Path) -> None:
        assert MIC_CAL.is_file()  # the fixtures moved? say it here, not in an unrelated test
        pairs = usb_pairs_from_rule(MINIDSP_RULE)
        assert ("2752", None) in pairs
        assert ("04d8", "003f") in pairs
        assert usb_pairs_from_rule(tmp_path / "nope.rules") == ()

    def test_usb_devices_matches_the_vendor_the_rule_matches(self, tmp_path: Path) -> None:
        box = make_box(tmp_path)
        source = box.repo_root / "deploy" / "udev"
        source.mkdir(parents=True)
        (source / "99-minirew-minidsp.rules").write_text(
            MINIDSP_RULE.read_text(encoding="utf-8"), encoding="utf-8"
        )
        usb_tree(box.sys_root, "2752", "2bca")
        assert box.usb_minidsp, "a miniDSP on the bus should be visible to doctor"
        assert check_minidsp(box).status != SKIP

    def test_a_card_in_proc_asound_means_the_hardware_is_present(self, tmp_path: Path) -> None:
        box = make_box(tmp_path)
        assert not box.hardware_present
        box.asound_cards.write_text(" 0 [PCH ]: HDA-Intel - HDA Intel PCH\n", encoding="utf-8")
        box.facts.clear()
        assert box.hardware_present

    def test_closest_names_are_offered_case_insensitively(self) -> None:
        assert setup_checks.closest("umik-2", ["UMIK-1 (hw:1,0)", "something"]) == [
            "UMIK-1 (hw:1,0)"
        ]

    def test_unknown_checks_are_the_ones_the_registry_does_not_have(self) -> None:
        assert unknown_checks(["store", "hook"]) == []
        assert unknown_checks(["nope"]) == ["nope"]

    def test_only_selects_and_keeps_registry_order(self, tmp_path: Path) -> None:
        report = run_checks(make_box(tmp_path), only=["hook", "store"])
        assert [c.name for c in report.checks] == ["store", "hook"]

    def test_the_runs_root_from_the_config_is_used(self, tmp_path: Path) -> None:
        box = make_box(tmp_path)
        config = AppConfig.default()
        config.runs_root = str(box.cwd / "runs")
        box.config = config
        assert box.runs_directory == box.cwd / "runs"

    def test_the_rig_from_the_config_file_beats_the_reference(self, tmp_path: Path) -> None:
        path = tmp_path / "minirew.toml"
        path.write_text('[audio]\nbackend = "fake"\n[mic]\nmodel = "umik1"\n', encoding="utf-8")
        config, error = setup_checks.resolve_config(str(path))
        assert error is None and config is not None
        box = DoctorContext(config=config, config_source=f"--config {path}", environ={})
        assert "umik1" in check_rig(box).detail

    def test_human_bytes_reads_like_a_human(self) -> None:
        assert setup_checks.human_bytes(512) == "512 B"
        assert setup_checks.human_bytes(3 * 1024**3) == "3.0 GiB"

    def test_doctor_does_not_become_a_remote_command(self) -> None:
        """ "Is this box ready?" is about this box: --remote must not hijack it."""
        from minirew.cli import LOCAL_ALWAYS, REMOTE_COMMANDS

        assert "doctor" in LOCAL_ALWAYS
        assert "doctor" not in REMOTE_COMMANDS


@pytest.mark.parametrize("name", CHECK_NAMES)
def test_every_registered_check_returns_a_valid_row(name: str, tmp_path: Path) -> None:
    """No check may raise on a bare box, and no check may invent a status."""
    function = dict(setup_checks.CHECKS)[name]
    result = function(make_box(tmp_path))
    assert result.name == name
    assert result.status in (OK, WARN, FAIL, SKIP)
    assert result.detail, f"{name} answered with nothing to say"


def test_os_environ_defaults_do_not_leak_into_a_box(tmp_path: Path) -> None:
    """The default context reads the real environment; a test box must not."""
    box = make_box(tmp_path)
    assert box.environ == {}
    assert box.runs_directory == box.cwd / "runs"
    assert os.sep in str(box.runs_directory)


class TestTheBranchesThatOnlyAppearOnASemiReadyBox:
    """The rows that only exist when the box is half-ready - each is a fix someone has to type."""

    def box_with_a_minidsp_on_the_bus(self, tmp_path: Path) -> DoctorContext:
        box = make_box(tmp_path)
        source = box.repo_root / "deploy" / "udev"
        source.mkdir(parents=True)
        (source / "99-minirew-minidsp.rules").write_text(
            MINIDSP_RULE.read_text(encoding="utf-8"), encoding="utf-8"
        )
        usb_tree(box.sys_root, "2752", "2bca")
        return box

    def test_a_daemon_up_with_no_devices_while_the_bus_has_one_fails(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        monkeypatch.setattr("minirew.device.DaemonClient.list_devices", lambda self: [])
        result = check_minidsp(self.box_with_a_minidsp_on_the_bus(tmp_path))
        assert result.status == FAIL and "reports no devices" in result.detail
        assert "udevadm" in result.hint

    def test_a_daemon_up_with_no_devices_and_no_hardware_skips(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        monkeypatch.setattr("minirew.device.DaemonClient.list_devices", lambda self: [])
        result = check_minidsp(make_box(tmp_path))
        assert result.status == SKIP and "reports no devices" in result.detail

    def test_the_writable_hidraw_nodes_are_counted_in_the_minidsp_fix(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        monkeypatch.setattr(setup_checks, "openable_hidraw", lambda path: ["hidraw0"])
        monkeypatch.setattr("minirew.device.DaemonClient.list_devices", lambda self: [])
        result = check_minidsp(self.box_with_a_minidsp_on_the_bus(tmp_path))
        assert "hidraw0" in result.hint

    def test_a_store_getting_tight_warns_before_it_fails(self, tmp_path: Path, monkeypatch) -> None:
        tight = setup_checks.LOW_FREE_BYTES - 1
        usage = type("Usage", (), {"total": 50 * 1024**3, "free": tight, "used": 1})()
        monkeypatch.setattr(setup_checks.shutil, "disk_usage", lambda path: usage)
        result = check_store(make_box(tmp_path))
        assert result.status == WARN and "history prune" in result.hint

    def test_an_api_named_only_by_the_config_is_probed_when_something_listens(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        config = AppConfig.default()
        config.api.token = "secret"
        monkeypatch.setattr(setup_checks, "port_open", lambda host, port, timeout_s=1.0: True)
        monkeypatch.setattr(
            "minirew.remote.RemoteClient.health",
            lambda self: {"status": "ok", "version": "0.1.0", "api": "minirew-api/1", "auth": True},
        )
        result = check_remote(make_box(tmp_path, config=config, token="secret"))
        assert result.status == OK and "[api] in the config" in result.detail

    def test_an_api_named_only_by_the_config_is_skipped_when_nothing_listens(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        config = AppConfig.default()
        config.api.token = "secret"
        monkeypatch.setattr(setup_checks, "port_open", lambda host, port, timeout_s=1.0: False)
        result = check_remote(make_box(tmp_path, config=config))
        assert result.status == SKIP and "nothing is listening" in result.detail
        assert "minirew serve" in result.hint

    def test_a_static_wheel_is_reported_as_a_wheel(self, tmp_path: Path, monkeypatch) -> None:
        import importlib.metadata as md

        class Dist:
            def read_text(self, name: str) -> str | None:
                return None

        monkeypatch.setattr(md, "distribution", lambda name: Dist())
        kind, _ = install_kind()
        assert kind in ("source", "wheel")

    def test_an_editable_install_is_read_from_its_direct_url(self, monkeypatch) -> None:
        import importlib.metadata as md

        class Dist:
            def read_text(self, name: str) -> str:
                return '{"dir_info": {"editable": true}}'

        monkeypatch.setattr(md, "distribution", lambda name: Dist())
        assert install_kind()[0] == "editable"

    def test_a_missing_dependency_version_prints_a_question_mark(self) -> None:
        assert setup_checks.package_version("no-such-package-anywhere") == "?"

    def test_the_store_probe_cleans_up_after_itself(self, tmp_path: Path) -> None:
        box = make_box(tmp_path)
        check_store(box)
        assert not list((box.cwd / "runs").glob(".doctor-*"))

    def test_a_hook_script_that_cannot_be_run_is_a_warning_not_a_crash(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        box = make_box(tmp_path)
        script = box.repo_root / "scripts" / "dev" / "install-hooks.sh"
        script.parent.mkdir(parents=True)
        script.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")

        def explode(*args: Any, **kwargs: Any) -> Any:
            raise OSError("no bash on this box")

        monkeypatch.setattr(setup_checks.subprocess, "run", explode)
        result = check_hook(box)
        assert result.status == WARN and "would not run" in result.detail

    def test_a_check_with_no_answer_at_all_is_a_bug_this_test_would_catch(self) -> None:
        assert Check("x", OK, "said something").to_dict()["detail"] == "said something"
        assert "hint" not in Check("x", OK, "d").to_dict()
