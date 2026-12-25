"""The command surface and the packaging contract (mini-me4.1).

Three things are pinned here, because every later ticket hangs off them:

* ``minirew --help`` lists every documented subcommand, and a scaffolded stub prints a
  parseable ``not_implemented`` JSON error and exits ``4`` - no traceback, no half-written
  file. Nothing is a stub now: ``report`` joined in ``mini-lu3.6``
  (``tests/test_report_cli.py``), ``xml`` writes presets since ``mini-yyl.4``
  (``tests/test_minidsp_config_write.py``), and ``serve`` became the control API in
  ``mini-pep.1`` (``tests/test_server_routes.py``) - which is why it must never be run
  in-process here.
* the installed package exposes the console script and the modules the epic promises
  (``cli``, ``config``, ``logging``), and ``pyproject.toml`` declares the dependencies
  and dev tools the CI jobs and the ``Makefile`` targets use;
* the ``FakeAudioBackend`` fixtures in ``conftest.py`` give a deterministic synthetic
  loopback, so nothing below this line needs audio hardware.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tomllib
from functools import lru_cache
from pathlib import Path

import numpy as np
import pytest

from minirew.audio_io import FakeBackend
from minirew.cli import NOT_IMPLEMENTED_EXIT, STUB_COMMANDS, build_parser, main
from minirew.config import AppConfig
from minirew.fake import fake_backend_for
from minirew.logging import ENV_LOG_LEVEL, ENV_LOG_LEVEL_ALT
from minirew.rig import Rig
from minirew.util import SOUND_SPEED_M_S

REPO_ROOT = Path(__file__).resolve().parent.parent
#: Driven by the live registry so the next scaffolded command is covered by one line in
#: ``cli.py``. Empty today - and ``serve`` in particular must never be dispatched in-process,
#: because it now binds a socket and runs until interrupted.
STUBS: tuple[str, ...] = tuple(STUB_COMMANDS)


def run_cli(*argv: str, capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    code = main(list(argv))
    captured = capsys.readouterr()
    return int(code), captured.out, captured.err


def subcommand_names() -> set[str]:
    """Every subcommand the parser knows about (the ``choices`` of the subparser action)."""
    for action in build_parser()._actions:  # noqa: SLF001 - the only way to introspect
        if isinstance(action, argparse._SubParsersAction):
            return set(action.choices or {})
    return set()


class TestScaffoldStubs:
    @pytest.mark.parametrize("command", STUBS)
    def test_each_stub_prints_a_json_error_and_exits_4(
        self, command: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, out, err = run_cli(command, capsys=capsys)
        assert code == NOT_IMPLEMENTED_EXIT == 4
        assert err == ""  # a stub is a clean refusal, not a crash
        payload = json.loads(out)
        assert payload["error"] == "not_implemented"
        assert payload["command"] == f"minirew {command}"
        assert command in payload["message"]
        assert payload["exit_code"] == 4

    @pytest.mark.parametrize("command", STUBS)
    def test_a_stub_tells_you_what_it_will_do(self, command: str) -> None:
        assert command in STUB_COMMANDS
        assert len(STUB_COMMANDS[command]) > 20

    @pytest.mark.parametrize("command", STUBS)
    def test_a_stub_accepts_its_future_options(
        self, command: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The option surface exists today so scripts can be written against it."""
        parser = build_parser()
        args = parser.parse_args([command, "--root", "runs"])
        assert args.command == command
        code, out, _ = run_cli(command, "--root", "runs", capsys=capsys)
        assert code == NOT_IMPLEMENTED_EXIT
        assert json.loads(out)["options"]["root"] == "runs"

    def test_stub_help_works(self) -> None:
        names = subcommand_names()
        for command in STUBS:
            assert command in names

    def test_serve_is_the_api_now_and_must_not_be_run_in_process(self) -> None:
        """``serve`` graduated in ``mini-pep.1``; dispatching it here would block on uvicorn."""
        assert "serve" not in STUB_COMMANDS
        assert "serve" in subcommand_names()

    def test_optimize_is_implemented_and_is_no_longer_a_stub(self) -> None:
        """``optimize`` graduated in ``mini-lu3.6``: it plans, and refuses instead of stubbing."""
        assert "optimize" not in STUB_COMMANDS
        assert "optimize" in subcommand_names()

    def test_xml_is_implemented_and_is_no_longer_a_stub(self) -> None:
        """The fourth stub graduated: ``xml`` writes presets now (mini-yyl.4)."""
        assert "xml" not in STUB_COMMANDS
        assert "xml" in subcommand_names()

    def test_measure_is_implemented_and_is_not_a_stub(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        """The scaffold stub list must never swallow the working ``measure`` command."""
        code, out, _ = run_cli(
            "--json",
            "measure",
            "--root",
            str(tmp_path),
            "--run-id",
            "scaffold",
            "--dry-run",
            capsys=capsys,
        )
        assert code == 0
        payload = json.loads(out)
        assert payload["run_id"] == "scaffold"
        assert payload["jobs"], "the dry run planned no jobs"


class TestCommandSurface:
    def test_documented_subcommands_are_all_wired(self) -> None:
        names = subcommand_names()
        for command in ("serve", "measure", "config", "devices", "summary", "version"):
            assert command in names, f"minirew {command} is missing"

    def test_help_lists_the_stubs_without_a_traceback(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit) as exit_info:
            main(["--help"])
        assert exit_info.value.code == 0
        text = capsys.readouterr().out
        for command in STUBS:
            assert command in text

    def test_version_and_devices_still_work(self, capsys: pytest.CaptureFixture[str]) -> None:
        code, out, _ = run_cli("--json", "version", capsys=capsys)
        assert code == 0
        assert "version" in json.loads(out)
        code, out, _ = run_cli("--json", "devices", capsys=capsys)
        assert code == 0
        assert json.loads(out)[0]["name"]

    def test_a_broken_config_file_is_one_line_on_stderr(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        bad = tmp_path / "minirew.toml"
        bad.write_text('[audio]\nbackend = "pulsa"\n')
        code, _, err = run_cli("-c", str(bad), "config", capsys=capsys)
        assert code == 2
        assert "audio.backend" in err
        assert "Traceback" not in err

    def test_config_command_prints_the_defaults(self, capsys: pytest.CaptureFixture[str]) -> None:
        code, out, _ = run_cli("config", capsys=capsys)
        assert code == 0
        assert "[layout.speakers]" in out
        assert "SubFront" in out

    def test_config_command_json_and_file_output(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        code, out, _ = run_cli("--json", "config", capsys=capsys)
        assert code == 0
        assert json.loads(out)["layout"]["name"] == "5.2"

        target = tmp_path / "mine.toml"
        assert run_cli("config", "--out", str(target), capsys=capsys)[0] == 0
        assert target.is_file()
        assert AppConfig.load(target).layout.name == "5.2"

    def test_config_command_reads_the_file_it_was_given(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        path = tmp_path / "minirew.toml"
        path.write_text(
            '[mic]\nweighting = "a"\n[layout]\nname = "2.1"\nspeakers = ['
            ' {name="L",output=1}, {name="R",output=2}, {name="Sub",output=3,role="sub"}]\n'
        )
        code, out, _ = run_cli("-c", str(path), "config", capsys=capsys)
        assert code == 0
        assert 'weighting = "a"' in out
        assert "[[layout.speakers]]" in out

    def test_log_level_flag_reaches_stderr(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        code, _, err = run_cli(
            "--log-level",
            "INFO",
            "measure",
            "--root",
            str(tmp_path),
            "--run-id",
            "logged",
            "--dry-run",
            capsys=capsys,
        )
        assert code == 0
        assert "minirew.measure: run logged:" in err
        # ...and only on stderr: the table on stdout is untouched
        _, out, _ = run_cli(
            "measure",
            "--root",
            str(tmp_path),
            "--run-id",
            "quietly",
            "--dry-run",
            capsys=capsys,
        )
        assert "minirew.measure:" not in out

    def test_config_file_level_is_honoured_without_a_flag(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # CI exports PIPELINE_LOG_LEVEL; the env only wins when it is actually set.
        monkeypatch.delenv(ENV_LOG_LEVEL, raising=False)
        monkeypatch.delenv(ENV_LOG_LEVEL_ALT, raising=False)
        chatty = tmp_path / "chatty.toml"
        chatty.write_text('[logging]\nlevel = "debug"\nformat = "json"\n')
        code = main(["-c", str(chatty), "version"])
        captured = capsys.readouterr()
        assert code == 0
        assert '"logger": "minirew.cli"' in captured.err

        # ...and the shipped example stays quiet
        assert main(["-c", str(REPO_ROOT / "configs/minirew.example.toml"), "version"]) == 0
        assert capsys.readouterr().err == ""

    def test_json_log_format_parses(self, capsys: pytest.CaptureFixture[str]) -> None:
        code = main(["--log-level", "DEBUG", "--log-format", "json", "version"])
        captured = capsys.readouterr()
        assert code == 0
        lines = [line for line in captured.err.splitlines() if line.startswith("{")]
        assert lines, f"expected a JSON log line, got {captured.err!r}"
        assert json.loads(lines[-1])["logger"] == "minirew.cli"


@lru_cache(maxsize=1)
def pyproject_toml() -> dict:
    return tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())


class TestPackaging:
    def test_console_script_points_at_the_cli(self) -> None:
        pyproject = pyproject_toml()
        assert pyproject["project"]["scripts"]["minirew"] == "minirew.cli:main"

    def test_declared_runtime_dependencies(self) -> None:
        pyproject = pyproject_toml()
        names = {
            str(dep).split("[")[0].split(">")[0].split("=")[0].strip()
            for dep in pyproject["project"]["dependencies"]
        }
        for expected in (
            "numpy",
            "scipy",
            "sounddevice",
            "pydantic",
            "pyyaml",
            "click",
            "fastapi",
            "uvicorn",
        ):
            assert expected in names, f"{expected} is missing from [project.dependencies]"

    def test_declared_dev_dependencies(self) -> None:
        pyproject = pyproject_toml()
        dev = pyproject["project"]["optional-dependencies"]["dev"]
        names = {str(dep).split(">")[0].split("=")[0].strip() for dep in dev}
        for expected in ("pytest", "pytest-cov", "pytest-asyncio", "ruff", "mypy"):
            assert expected in names, f"{expected} is missing from the dev extra"
        assert names == {
            str(dep).split(">")[0].split("=")[0].strip()
            for dep in pyproject["dependency-groups"]["dev"]
        }, "the dev extra and the uv dev group must not drift apart"

    def test_src_layout_and_modules_exist(self) -> None:
        package = REPO_ROOT / "src" / "minirew"
        for module in ("__init__.py", "cli.py", "config.py", "logging.py"):
            assert (package / module).is_file(), module

    def test_lint_and_type_configs_are_present(self) -> None:
        tool = pyproject_toml()["tool"]
        assert "ruff" in tool and "format" in tool["ruff"], "ruff lint + ruff-format config"
        assert "lint" in tool["ruff"], "ruff rules must be pinned, not left at defaults"
        assert "mypy" in tool and tool["mypy"]["packages"] == ["minirew"]
        assert "ini_options" in tool["pytest"], "pytest must be configured in pyproject.toml"

    def test_makefile_targets_exist(self) -> None:
        makefile = REPO_ROOT / "Makefile"
        assert makefile.is_file(), "Makefile with lint/test/cov/bench targets is required"
        text = makefile.read_text()
        for target in ("lint:", "test:", "cov:", "bench:"):
            assert f"\n{target}" in f"\n{text}", target

    def test_the_installed_distribution_matches_the_source_tree(self) -> None:
        import minirew

        assert Path(minirew.__file__).resolve().is_file()
        assert minirew.__version__

    def test_entry_point_actually_runs_in_a_subprocess(self) -> None:
        """The acceptance command: the console script exists and answers --help."""
        result = subprocess.run(  # noqa: S603
            [sys.executable, "-m", "minirew.cli", "--help"],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        assert result.returncode == 0
        assert "usage: minirew" in result.stdout


class TestFakeAudioBackendFixtures:
    """The conftest fixtures every later ticket is told to use."""

    def test_fixture_exposes_the_backend_class(self, FakeAudioBackend: type[FakeBackend]) -> None:
        assert FakeBackend is FakeAudioBackend
        assert FakeBackend.name == "fake"

    def test_loopback_delay_is_exact(self, fake_audio_backend: FakeBackend) -> None:
        from conftest import play_impulse

        capture = play_impulse(fake_audio_backend, output=1)
        loopback = capture.channel(1)
        peak = int(np.argmax(np.abs(loopback)))
        assert peak == capture.latency_samples
        assert np.max(np.abs(loopback)) > 0.05

    def test_room_path_adds_the_geometry_flight_time(self, fake_audio_backend: FakeBackend) -> None:
        from conftest import play_impulse

        capture = play_impulse(fake_audio_backend, output=1)
        room = capture.channel(0)
        distance = np.linalg.norm(np.array([-1.5, 2.6, 0.9]) - np.array([0.0, 0.0, 1.1]))
        expected = capture.latency_samples + distance / SOUND_SPEED_M_S * capture.samplerate
        assert int(np.argmax(np.abs(room))) == pytest.approx(expected, abs=2.0)

    def test_two_builds_are_bit_identical(self, loopback_rig: Rig) -> None:
        from conftest import play_impulse

        first = play_impulse(fake_backend_for(loopback_rig, seed=0))
        second = play_impulse(fake_backend_for(loopback_rig, seed=0))
        assert np.array_equal(first.data, second.data)

    def test_reference_config_fixture_describes_the_shipped_rig(
        self, reference_config: AppConfig
    ) -> None:
        rig = reference_config.to_rig()
        assert [c.name for c in rig.channels if not c.is_sub] == ["L", "R", "C", "SL", "SR"]
        assert [c.name for c in rig.channels if c.is_sub] == ["SubFront", "SubBack"]
        assert fake_backend_for(rig) is not None
