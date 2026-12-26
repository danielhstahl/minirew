"""``minirew device status|preset|source|master|label`` against the fake daemon (``mini-pep.7``).

Companion to ``tests/test_server_device.py``: same double, same gate levers, other transport.  The
ticket asks that "every mutating call [is] mirrored in the CLI", and this is where that is checked -
that the shell and the browser are two doors into one set of decisions, and that a refusal looks the
same from both.

What is pinned:

* ``device status`` reads the box (and exits ``1`` when it cannot reach it, like ``probe``);
* ``device preset`` lists, names (a local write that needs no daemon write) and recalls - recall
  refused at the gate with the ``minidsp config N`` line printed, sent when the gate is lifted;
* ``device source`` refuses to switch a Flex HT (no source table upstream) even with the gate open,
  and a bad slot/gain is a refusal with a sentence, not a traceback;
* ``device master`` sends one ``master_status`` body with the range checked;
* ``device label`` renames into a **new version** of the stored preset - no daemon involved.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from minirew import device as device_module
from minirew.cli import main
from minirew.device_control import DeviceBook
from test_device_transport import start_daemon

REPO = Path(__file__).resolve().parents[1]
PRESET = (REPO / "tests" / "fixtures" / "minidsp" / "Flex HTx-settings-2.xml").read_text(
    encoding="utf-8"
)


@pytest.fixture
def daemon() -> Any:
    served = start_daemon()
    yield served
    served.close()


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "data"
    directory.mkdir()
    return directory


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = main(["--json", *argv])
    captured = capsys.readouterr()
    return int(code), captured.out, captured.err


def run_text(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = main(list(argv))
    captured = capsys.readouterr()
    return int(code), captured.out, captured.err


def store(data_dir: Path) -> Any:
    from minirew.history import HistoryStore, StoreRoots

    return HistoryStore(StoreRoots.resolve(data_dir=data_dir))


class TestStatus:
    def test_it_reads_the_master_state(self, capsys: Any, daemon: Any, data_dir: Path) -> None:
        code, out, _ = run(capsys, "device", "status", "--url", daemon.url)
        assert code == 0, out
        payload = json.loads(out)
        assert payload["ok"] is True
        assert payload["master"]["gain_db"] == -18.0
        assert payload["master"]["preset"] == 1
        assert payload["device"]["verdict"] == "flex_ht_needs_force_kind"

    def test_the_text_form_says_what_is_not_readable(
        self, capsys: Any, daemon: Any, data_dir: Path
    ) -> None:
        code, out, _ = run_text(capsys, "device", "status", "--url", daemon.url)
        assert code == 0
        assert "gain -18.0 dB" in out
        assert "not readable over this transport" in out

    def test_a_dead_daemon_is_exit_1_not_a_traceback(
        self, capsys: Any, daemon: Any, data_dir: Path
    ) -> None:
        url = daemon.url
        daemon.close()
        code, out, err = run(capsys, "device", "status", "--url", url)
        assert code == 1
        assert json.loads(out)["reachable"] is False
        # and the text form prints the same sentence as its report, not a traceback
        code, out, _ = run_text(capsys, "device", "status", "--url", url)
        assert code == 1 and "cannot reach" in out


class TestPreset:
    def test_it_lists_the_slots_and_marks_the_active_one(
        self, capsys: Any, daemon: Any, data_dir: Path
    ) -> None:
        run(capsys, "device", "preset", "2", "--name", "Night", "--data-dir", str(data_dir))
        code, out, _ = run(
            capsys, "device", "preset", "--url", daemon.url, "--data-dir", str(data_dir)
        )
        assert code == 0
        payload = json.loads(out)
        assert payload["active"] == 1
        assert {"slot": 2, "name": "Night"} in payload["slots"]

    def test_naming_writes_nothing_to_the_box(
        self, capsys: Any, daemon: Any, data_dir: Path
    ) -> None:
        code, out, _ = run(
            capsys,
            "device",
            "preset",
            "3",
            "--name",
            "Movie",
            "--url",
            daemon.url,
            "--data-dir",
            str(data_dir),
        )
        assert code == 0
        assert "Movie" in out
        assert daemon.posts == []
        assert DeviceBook(data_dir).slot_names() == {3: "Movie"}

    def test_recalling_is_refused_and_shows_what_would_be_sent(
        self, capsys: Any, daemon: Any, data_dir: Path
    ) -> None:
        code, _, err = run(
            capsys, "device", "preset", "2", "--url", daemon.url, "--data-dir", str(data_dir)
        )
        assert code == 2
        assert "WRITES_ENABLED" in err
        assert "would POST POST /devices/0/config" in err
        assert "config 2" in err
        assert daemon.posts == []

    def test_recalling_with_the_gate_open_sends_one_body(
        self, capsys: Any, daemon: Any, data_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(device_module, "WRITES_ENABLED", True)
        monkeypatch.setattr("minirew.device_control.WRITES_ENABLED", True)
        code, out, _ = run(
            capsys, "device", "preset", "2", "--url", daemon.url, "--data-dir", str(data_dir)
        )
        assert code == 0, out
        assert daemon.posts[-1]["body"] == {"master_status": {"preset": 2}}

    def test_a_slot_outside_a_u8_refuses_with_a_sentence(
        self, capsys: Any, daemon: Any, data_dir: Path
    ) -> None:
        code, _, err = run(
            capsys, "device", "preset", "999", "--url", daemon.url, "--data-dir", str(data_dir)
        )
        assert code == 2
        assert "u8" in err

    def test_the_preset_of_record_is_recorded(
        self, capsys: Any, daemon: Any, data_dir: Path
    ) -> None:
        code, out, _ = run(
            capsys, "device", "preset", "--preset-of-record", "den", "--data-dir", str(data_dir)
        )
        assert code == 0
        assert DeviceBook(data_dir).preset_name == "den"


class TestSource:
    def test_a_flex_ht_reports_why_it_cannot_be_switched(
        self, capsys: Any, daemon: Any, data_dir: Path
    ) -> None:
        code, out, _ = run(capsys, "device", "source", "--url", daemon.url)
        assert code == 0, out
        payload = json.loads(out)
        assert payload["active"] == "Toslink" and payload["selectable"] == []
        assert "no source table" in out or "no source table" in payload["reason"]

    def test_asking_for_one_is_refused_even_with_the_gate_open(
        self, capsys: Any, daemon: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(device_module, "WRITES_ENABLED", True)
        monkeypatch.setattr("minirew.device_control.WRITES_ENABLED", True)
        code, _, err = run(capsys, "device", "source", "Toslink", "--url", daemon.url)
        assert code == 2
        assert "no source table" in err
        assert daemon.posts == []

    def test_a_real_flex_htx_sends_the_enum_name(
        self, capsys: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from test_device_transport import FLEX_HTX_ENTRY

        htx = start_daemon(FLEX_HTX_ENTRY)
        try:
            monkeypatch.setattr(device_module, "WRITES_ENABLED", True)
            monkeypatch.setattr("minirew.device_control.WRITES_ENABLED", True)
            code, out, err = run(capsys, "device", "source", "usb", "--url", htx.url)
            assert code == 0, err
            assert htx.posts[-1]["body"] == {"master_status": {"source": "Usb"}}
        finally:
            htx.close()


class TestMaster:
    def test_a_gain_is_gated_then_sent(
        self, capsys: Any, daemon: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        code, _, err = run(capsys, "device", "master", "--gain=-20", "--url", daemon.url)
        assert code == 2 and "would POST" in err
        monkeypatch.setattr(device_module, "WRITES_ENABLED", True)
        monkeypatch.setattr("minirew.device_control.WRITES_ENABLED", True)
        code, out, _ = run(capsys, "device", "master", "--gain=-20", "--mute", "--url", daemon.url)
        assert code == 0, out
        assert daemon.posts[-1]["body"] == {"master_status": {"volume": -20.0, "mute": True}}

    def test_a_gain_outside_the_range_is_a_refusal(self, capsys: Any, daemon: Any) -> None:
        code, _, err = run(capsys, "device", "master", "--gain=4", "--url", daemon.url)
        assert code == 2
        assert "-127" in err

    def test_nothing_to_do_is_a_refusal(self, capsys: Any, daemon: Any) -> None:
        code, _, err = run(capsys, "device", "master", "--url", daemon.url)
        assert code == 2 and "nothing to do" in err


class TestLabels:
    def test_it_lists_the_sixteen_names(self, capsys: Any, data_dir: Path) -> None:
        store(data_dir).presets.put("den", PRESET, notes="from the box")
        code, out, _ = run(
            capsys, "device", "label", "--preset", "den", "--data-dir", str(data_dir)
        )
        assert code == 0, out
        payload = json.loads(out)
        assert len(payload["input"]) == 8 and len(payload["output"]) == 8

    def test_a_rename_is_a_new_version_with_a_note(self, capsys: Any, data_dir: Path) -> None:
        store(data_dir).presets.put("den", PRESET, notes="from the box")
        code, out, _ = run_text(
            capsys,
            "device",
            "label",
            "--preset",
            "den",
            "--set",
            "Output1=L-Front",
            "--set",
            "Input3=LFE",
            "--data-dir",
            str(data_dir),
        )
        assert code == 0, out
        assert "Output1: Sat Left -> L-Front" in out
        meta = store(data_dir).presets.read_meta("den")
        assert meta["latest"] == 2
        assert meta["versions"][1]["notes"].startswith("labels:")
        # and the book now knows which file is the box's
        assert DeviceBook(data_dir).preset_name == "den"

    def test_the_only_stored_preset_needs_no_naming(self, capsys: Any, data_dir: Path) -> None:
        store(data_dir).presets.put("only", PRESET)
        code, out, _ = run(capsys, "device", "label", "--data-dir", str(data_dir))
        assert code == 0
        assert "only" in out

    def test_a_second_preset_makes_it_name_which(self, capsys: Any, data_dir: Path) -> None:
        store(data_dir).presets.put("one", PRESET)
        store(data_dir).presets.put("two", PRESET)
        code, _, err = run(capsys, "device", "label", "--data-dir", str(data_dir))
        assert code == 2
        assert "which preset" in err

    @pytest.mark.parametrize(
        "pair",
        ["Output1", "Output9=X", "Middle3=X", "Outputx=Y"],
    )
    def test_a_malformed_set_is_a_refusal(self, capsys: Any, data_dir: Path, pair: str) -> None:
        store(data_dir).presets.put("den", PRESET)
        code, _, err = run(
            capsys, "device", "label", "--preset", "den", "--set", pair, "--data-dir", str(data_dir)
        )
        assert code == 2, pair
        assert "Output3=LFE" in err or "1..8" in err or "Input or an Output" in err

    def test_an_empty_rename_reports_nothing_to_rename(self, capsys: Any, data_dir: Path) -> None:
        store(data_dir).presets.put("den", PRESET)
        first = store(data_dir).presets.detail("den")["latest"]
        code, out, _ = run_text(
            capsys,
            "device",
            "label",
            "--preset",
            "den",
            "--set",
            "Output1=Sat Left",
            "--data-dir",
            str(data_dir),
        )
        assert code == 0
        assert "nothing to rename" in out
        assert store(data_dir).presets.detail("den")["latest"] == first


class TestTheCommandsExist:
    def test_every_new_subcommand_parses(self) -> None:
        from minirew.cli import build_parser

        parser = build_parser()
        for argv in (
            ["device", "status"],
            ["device", "preset"],
            ["device", "preset", "2", "--name", "Night"],
            ["device", "source"],
            ["device", "source", "usb"],
            ["device", "master", "--gain=-20"],
            ["device", "label"],
            ["device", "label", "--set", "Output1=L-Front"],
        ):
            parser.parse_args(argv)

    def test_a_device_subcommand_is_required(self) -> None:
        with pytest.raises(SystemExit):
            main(["device"])

    def test_the_label_command_never_needs_a_daemon(
        self, capsys: pytest.CaptureFixture[str], data_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A rename is a file operation: no socket, no gate, no permissions."""
        store(data_dir).presets.put("den", PRESET)
        monkeypatch.delenv("MINIREW_MINIDSP_URL", raising=False)
        monkeypatch.setattr(
            "minirew.device.DaemonClient.connect",
            lambda *a, **k: (_ for _ in ()).throw(AssertionError("no daemon here")),
        )
        code, _, _ = run(
            capsys,
            "device",
            "label",
            "--preset",
            "den",
            "--set",
            "Output5=Center",
            "--data-dir",
            str(data_dir),
        )
        assert code == 0
        assert store(data_dir).presets.detail("den")["latest"] == 2


def test_a_refusal_is_one_line_on_stderr_not_a_traceback(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["device", "master"]) == 2
    assert "nothing to do" in capsys.readouterr().err
