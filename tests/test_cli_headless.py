"""The local half of headless CLI parity (``mini-pep.6``): kinds, QC gate, profiles, guards.

``tests/test_cli_remote.py`` drives the same commands over a socket; this module drives them
the way an operator with the rig plugged in does - on the fake backend, in-process - and
pins the parts of the contract that are local:

* ``minirew measure spl|sweep|ir`` uses the API's own kind vocabulary (``minirew.kinds``),
  so a level reading is the same short-probe measurement over the CLI and over HTTP;
* ``--profile NAME`` reads the same ``<root>/profiles`` directory ``minirew serve`` uses;
* ``minirew quality-checks`` is a gate, not a table: exit ``1`` while a verdict is not
  ``ok``, exit ``0`` once the operator says that verdict is fine, and ``verdicts.json``
  beside ``summary.json`` for whatever is reading the run directory;
* ``audio list``/``audio probe``, ``sessions`` and ``profiles`` all answer with a table or
  ``--json`` and a meaningful exit code;
* the remote-only commands say so instead of doing nothing, and the shared QC rules stay
  importable without a web framework - the reason the CLI can promise parity at all.
"""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

# The conftest pytest loaded, not a second copy of it under `tests.conftest`: two module
# objects would mean two copies of the hermeticity guard (mini-hv3.6).
from conftest import api_rig_document
from minirew.cli import RESULT_FAILED_EXIT, main
from minirew.errors import ConfigError
from minirew.kinds import MEASUREMENT_KINDS, cli_kinds, rig_for_kinds
from minirew.rig import Rig
from minirew.server.quality import qc_summary, read_verdicts

REPO = Path(__file__).resolve().parents[1]


def run_cli(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = main(list(argv))
    return int(code), out.getvalue(), err.getvalue()


def run_json(*argv: str) -> tuple[int, Any, str]:
    code, out, err = run_cli(*argv)
    payload = json.loads(out) if out.strip() else None
    return code, payload, err


@pytest.fixture(scope="module")
def rig_document() -> dict[str, Any]:
    """Two channels, one seat, short sweeps: a fast local rig."""
    document = api_rig_document()
    return {
        **document,
        "name": "cli-local",
        "channels": [
            channel for channel in document["channels"] if channel["name"] in {"L", "SubFront"}
        ],
        "positions": [{"name": "mlp", "xyz_m": [0.0, 0.0, 1.0]}],
    }


@pytest.fixture
def rig_file(tmp_path: Path, rig_document: dict[str, Any]) -> Path:
    path = tmp_path / "cli-local.json"
    path.write_text(json.dumps(rig_document, indent=2), encoding="utf-8")
    return path


@pytest.fixture
def measured(tmp_path: Path, rig_file: Path) -> tuple[str, Path]:
    """A finished local run (``--run-id local`` under a temporary root)."""
    root = tmp_path / "runs"
    code, out, err = run_cli(
        "--json", "measure", "--rig", str(rig_file), "--root", str(root), "--run-id", "local", "-q"
    )
    assert code == 0, f"{out}{err}"
    return "local", root


# ---------------------------------------------------------------------------------
# measure: kinds, profiles and the channel flag
# ---------------------------------------------------------------------------------


class TestMeasureShapes:
    def test_spl_is_a_level_reading_with_the_short_probe_sweep(self, rig_file: Path) -> None:
        code, payload, _ = run_json(
            "--json", "measure", "spl", "--rig", str(rig_file), "--root", "/tmp/unused"
        )
        assert code == 0
        # A dry-run-free level session still reports its kinds, and "spl" is the API's "level".
        assert payload["kinds"] == ["level"]
        assert payload["counts"]["done"] == 2

    def test_the_kind_spellings_are_the_shared_vocabulary(self) -> None:
        assert cli_kinds(["spl"]) == ("level",)
        assert cli_kinds(["sweep", "level"]) == MEASUREMENT_KINDS[:2]
        assert cli_kinds([]) == ("ir",)
        assert cli_kinds(["all"]) == MEASUREMENT_KINDS
        with pytest.raises(ConfigError, match="unknown measurement kind"):
            cli_kinds(["wobble"])

    def test_a_level_only_rig_gets_the_probe_sweep(self, rig_document: Any) -> None:
        rig = Rig.from_mapping(rig_document)
        assert rig_for_kinds(rig, ("ir",)) is rig
        probe = rig_for_kinds(rig, ("level",))
        assert all(channel.default_sweep().duration_s <= 2.0 for channel in probe.channels)

    def test_channel_and_channels_are_the_same_list(self, rig_file: Path, tmp_path: Path) -> None:
        root = tmp_path / "runs"
        code, payload, _ = run_json(
            "--json",
            "measure",
            "spl",
            "--rig",
            str(rig_file),
            "--root",
            str(root),
            "--channel",
            "L",
        )
        assert code == 0
        assert payload["counts"]["done"] == 1
        code, payload, _ = run_json(
            "--json",
            "measure",
            "spl",
            "--rig",
            str(rig_file),
            "--root",
            str(root),
            "--channels",
            "L",
            "SubFront",
        )
        assert payload["counts"]["done"] == 2

    def test_a_stored_profile_is_the_rig_measured(self, rig_file: Path, tmp_path: Path) -> None:
        root = tmp_path / "runs"
        code, out, err = run_cli(
            "profiles", "save", str(rig_file), "--name", "home", "--root", str(root)
        )
        assert code == 0, err
        assert (root / "profiles" / "home.json").is_file()
        code, payload, _ = run_json(
            "--json", "measure", "spl", "--profile", "home", "--root", str(root)
        )
        assert code == 0
        assert payload["counts"]["done"] == 2

    def test_an_unknown_profile_names_the_ones_that_exist(self, tmp_path: Path) -> None:
        code, _, err = run_cli("--json", "measure", "--profile", "ghost", "--root", str(tmp_path))
        assert code == 2
        assert "no profile 'ghost'" in err


# ---------------------------------------------------------------------------------
# the QC gate
# ---------------------------------------------------------------------------------


class TestQualityGate:
    def test_a_run_writes_its_verdicts_beside_its_summary(self, measured: tuple[str, Path]) -> None:
        run_id, root = measured
        document = read_verdicts(root / run_id)
        assert document is not None
        assert document["schema"] == "minirew-qc/1"
        assert {row["channel"] for row in document["checks"]} == {"L", "SubFront"}

    def test_quality_checks_exits_one_until_the_verdict_is_allowed(
        self, measured: tuple[str, Path]
    ) -> None:
        run_id, root = measured
        code, payload, out = run_json(
            "--json", "quality-checks", "--root", str(root), "--run-id", run_id
        )
        gate = qc_summary(payload["checks"])
        assert code == (0 if gate["ok"] else RESULT_FAILED_EXIT)
        if not gate["ok"]:
            assert "FAILED" in out
            allowed, allowed_payload, _ = run_json(
                "--json",
                "quality-checks",
                "--root",
                str(root),
                "--run-id",
                run_id,
                "--allow",
                "off-level,low-snr,no-signal,clipped,failed,skipped",
            )
            assert allowed == 0
            assert allowed_payload["ok"] is True

    def test_a_measure_with_fail_on_qc_returns_the_gate_as_its_own_exit(
        self, rig_file: Path, tmp_path: Path
    ) -> None:
        root = tmp_path / "runs"
        plain = run_cli(
            "measure", "spl", "--rig", str(rig_file), "--root", str(root), "--run-id", "plain", "-q"
        )
        assert plain[0] == 0
        strict = run_cli(
            "measure",
            "spl",
            "--rig",
            str(rig_file),
            "--root",
            str(root),
            "--run-id",
            "strict",
            "--fail-on-qc",
            "-q",
        )
        assert plain[0] == 0
        code, payload, _ = run_json("--json", "summary", "--root", str(root), "--run-id", "plain")
        assert code == 0
        relaxed = run_cli(
            "measure",
            "spl",
            "--rig",
            str(rig_file),
            "--root",
            str(root),
            "--run-id",
            "relaxed",
            "--fail-on-qc",
            "--allow",
            "off-level,low-snr,no-signal,clipped,failed,skipped",
            "-q",
        )
        verdicts = {row["verdict"] for row in _rows(root / "plain")}
        assert strict[0] == (1 if verdicts - {"ok"} else 0), verdicts
        assert relaxed[0] == 0, verdicts

    def test_only_bad_shows_the_failures_and_no_write_leaves_the_run_alone(
        self, rig_file: Path, tmp_path: Path
    ) -> None:
        root = tmp_path / "runs"
        run_cli(
            "measure", "spl", "--rig", str(rig_file), "--root", str(root), "--run-id", "gate", "-q"
        )
        directory = root / "gate"
        (directory / "verdicts.json").unlink()
        code, payload, out = run_json(
            "--json",
            "quality-checks",
            "--root",
            str(root),
            "--run-id",
            "gate",
            "--only-bad",
            "--no-write",
        )
        assert code in (0, RESULT_FAILED_EXIT)
        assert payload["count"] == 2
        assert (directory / "verdicts.json").exists() is False
        code, payload, out = run_cli(
            "--json", "quality-checks", "--root", str(root), "--run-id", "gate", "--only-bad"
        )
        assert (directory / "verdicts.json").is_file()

    def test_a_run_that_does_not_exist_is_a_refusal(self, tmp_path: Path) -> None:
        code, _, err = run_cli(
            "--json", "quality-checks", "--root", str(tmp_path), "--run-id", "nope"
        )
        assert code == 2
        assert "no run directory" in err

    def test_a_missing_run_id_says_which_flag_it_wants(self) -> None:
        code, _, err = run_cli("--json", "quality-checks")
        assert code == 2
        assert "needs a run" in err


def _rows(directory: Path) -> list[dict[str, Any]]:
    document = read_verdicts(directory)
    assert document is not None
    return list(document["checks"])


# ---------------------------------------------------------------------------------
# audio, sessions and profiles
# ---------------------------------------------------------------------------------


class TestAudioSessionsProfiles:
    def test_audio_list_is_the_device_table_and_the_json_matches_devices(self) -> None:
        code, audio, _ = run_json("--json", "audio", "list")
        code2, devices, _ = run_json("--json", "devices")
        assert (code, code2) == (0, 0)
        assert [row["name"] for row in audio] == [row["name"] for row in devices]

    def test_audio_probe_passes_on_the_fake_rig_and_reports_latency(self) -> None:
        code, payload, out = run_json("--json", "audio", "probe", "--self-test")
        assert code == 0, out
        assert payload["ok"] is True
        assert any(check["name"] == "backend-available" for check in payload["checks"])

    def test_a_local_session_listing_reads_the_run_store(self, measured: tuple[str, Path]) -> None:
        run_id, root = measured
        code, payload, _ = run_json("--json", "sessions", "--root", str(root))
        assert code == 0
        assert run_id in {row["run_id"] for row in payload["sessions"]}
        _, table, _ = run_cli("sessions", "--root", str(root))
        assert "run id" in table and run_id in table

    def test_cancelling_locally_explains_why_it_is_a_remote_thing(
        self, measured: tuple[str, Path]
    ) -> None:
        _, root = measured
        code, _, err = run_cli("sessions", "--cancel", "--run-id", "local", "--root", str(root))
        assert code == 2
        assert "--remote" in err

    def test_profiles_list_show_save_delete(self, rig_file: Path, tmp_path: Path) -> None:
        root = tmp_path / "store"
        assert (
            run_cli("profiles", "save", str(rig_file), "--name", "home", "--root", str(root))[0]
            == 0
        )
        code, payload, _ = run_json("--json", "profiles", "list", "--root", str(root))
        assert code == 0
        assert [row["name"] for row in payload["profiles"]] == ["default", "home"]
        code, shown, _ = run_json("--json", "profiles", "show", "home", "--root", str(root))
        assert code == 0
        assert shown["name"]
        assert run_cli("profiles", "delete", "home", "--root", str(root))[0] == 0
        code, _, err = run_cli("profiles", "show", "home", "--root", str(root))
        assert code == 2

    def test_default_profile_cannot_be_overwritten(self, rig_file: Path, tmp_path: Path) -> None:
        code, _, err = run_cli(
            "profiles", "save", str(rig_file), "--name", "default", "--root", str(tmp_path)
        )
        assert code == 2
        assert "built-in" in err

    def test_summary_takes_the_sessions_spelling_of_a_run_id(
        self, measured: tuple[str, Path]
    ) -> None:
        run_id, root = measured
        code, payload, _ = run_json("--json", "summary", "--root", str(root), "--session", run_id)
        assert code == 0
        assert payload["run_id"] == run_id, payload


# ---------------------------------------------------------------------------------
# the guard rails the parity promise rests on
# ---------------------------------------------------------------------------------


class TestGuards:
    def test_verify_is_a_local_job_now_and_says_which_session_it_could_not_read(
        self,
    ) -> None:
        """``verify`` grew a local half, so a bare ``verify`` is no longer a remote-only verb."""
        code, _, err = run_cli("verify", "--session", "nowhere")
        assert code == 2
        assert "not a session" in err, err
        assert "--remote" not in err

    def test_verify_over_the_api_still_names_the_plan_it_should_check(self) -> None:
        code, _, err = run_cli("verify", "--remote", "http://127.0.0.1:1/")
        assert code == 2
        assert "--plan-id" in err, err

    @pytest.mark.parametrize(
        "argv",
        [
            ["fetch", "--session", "x"],
            ["ping"],
        ],
    )
    def test_a_remote_only_command_without_a_server_says_so(self, argv: list[str]) -> None:
        code, _, err = run_cli(*argv)
        assert code == 2
        assert "--remote" in err

    def test_the_qc_rules_import_without_a_web_framework(self) -> None:
        """The CLI shares ``minirew.server.quality``; it must not pay for FastAPI to do it.

        Run in a subprocess because the rest of the suite has long since imported FastAPI -
        this is about what ``import minirew.server.quality`` alone costs, which is what every
        ``minirew quality-checks`` on a measurement-only box pays.
        """
        probe = (
            "import sys; import minirew.server.quality as q;"
            " assert not hasattr(q, 'ApiError');"
            " print('fastapi' in sys.modules)"
        )
        result = subprocess.run(
            [sys.executable, "-c", probe],
            capture_output=True,
            text=True,
            check=True,
            cwd=REPO,
            env={"PYTHONPATH": str(REPO / "src"), "PATH": "/usr/bin:/bin"},
        )
        assert result.stdout.strip() == "False", result.stdout

    def test_a_command_with_no_remote_spelling_is_told_about_the_alternative(self) -> None:
        code, _, err = run_cli("--remote", "http://127.0.0.1:1", "merge", "--run-id", "x")
        assert code == 2
        assert "fetch" in err

    def test_json_is_accepted_after_the_subcommand_too(self) -> None:
        code, payload, _ = run_json("version", "--json")
        assert code == 0
        assert payload["version"]

    def test_optimize_constraints_reach_the_local_config(self) -> None:
        """``--cut-only``/``--max-filters``/the band are overrides locally *and* remotely."""
        import argparse

        from minirew.cli import _config_with_overrides

        args = argparse.Namespace(
            config=None,
            target=None,
            max_filters=3,
            cut_only=True,
            min_frequency=30.0,
            max_frequency=4000.0,
        )
        config = _config_with_overrides(args)
        assert config.optimizer.max_filters_per_output == 3
        assert config.optimizer.cut_only is True  # the flag only ever tightens
        assert (config.optimizer.min_frequency_hz, config.optimizer.max_frequency_hz) == (
            30.0,
            4000.0,
        )
