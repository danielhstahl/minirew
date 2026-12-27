"""The device adapter against a **live fake minidsp-rs daemon** (``mini-yyl.6``).

ADR 0004 is the decision; this is the acceptance criterion that comes with it - *"minirew device
probe --dry-run runs on Linux and is unit-tested against a fake daemon"* - taken literally.  There
is no mock: a real HTTP server runs in this process, on a real loopback port **and on a real unix
socket** (the transport a packaged ``minidspd`` actually uses), answers with minidsp-rs' own JSON
bodies, and records what was posted.  The client side is the code that would ship.

What is pinned, in the order the ticket's argument runs:

* **identity classification** - a Flex HT (``hw_id`` 31 / ``dsp_version`` 113) is ``Generic`` to
  upstream and needs ``--force-kind flexhtx``; a Flex HTx (32/115) - the box this repo is built
  around, per ``minirew device probe`` - is matched as it is; the same hardware on the firmware of
  ``5c5d91be``'s day (32/113) is a case of its own; anything else is refused as another product;
* ``device probe`` over HTTP and over a unix socket, its exit codes (``0`` found, ``1`` not
  reachable / nothing usable), and its ``--json`` contract;
* the transport's error paths: connection refused, an error envelope, a non-JSON answer, and the
  ``tcp://`` frame forwarder, which is refused before a socket is even opened;
* ``device push --dry-run`` posting nothing, ``--apply`` being refused by the ADR 0004 gate, and -
  with the gate lifted by the test - the payloads actually arriving at the endpoint, one body per
  output;
* that the daemon's own error (`500 {"error": ..., "message": ...}`) becomes one minirew line.
"""

from __future__ import annotations

import json
import re
import socketserver
import threading
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any

import pytest

from minirew import device as device_module
from minirew.cli import main
from minirew.device import (
    VERDICT_FLEX_HT_FORCED,
    VERDICT_FLEX_HT_NEEDS_FORCE,
    VERDICT_FLEX_HTX,
    VERDICT_FLEX_HTX_LEGACY,
    VERDICT_OTHER,
    DaemonClient,
    DeviceIdentity,
    apply_push,
    build_push,
    classify,
    probe,
    resolve_daemon_url,
    source_names,
)
from minirew.errors import DeviceTransportError, DeviceWriteGated, MinirewError

REPO = Path(__file__).resolve().parents[1]
TEMPLATE = REPO / "tests" / "fixtures" / "minidsp" / "Flex HTx-settings-2.xml"
PLAN = REPO / "tests" / "golden" / "minidsp" / "plan.toml"

# ---------------------------------------------------------------------------------
# the fake daemon
# ---------------------------------------------------------------------------------

#: Exactly what ``GET /devices`` said for a Flex HT in minidsp-rs issue #698 (hw_id 31 = 0x1f,
#: dsp_version 113 = 0x71, USB 2752:004b), which is why the product name is ``Generic``.  This is
#: *not* this repo's rig - the rig probes as ``32 / 115`` - but it stays the default payload because
#: it is the case the ``--force-kind`` story is written for, and every limit ADR 0004 names hangs
#: off it.
FLEX_HT_ENTRY: dict[str, Any] = {
    "product_name": "Generic",
    "url": "usb:3-1%3A1.3?vid=2752&pid=004b",
    "version": {"hw_id": 31, "dsp_version": 113, "serial": 901173},
}

#: The same box after ``--force-kind flexhtx``: the identity is the box's, the product name is the
#: definition the daemon is driving it with.
FLEX_HT_FORCED_ENTRY: dict[str, Any] = {**FLEX_HT_ENTRY, "product_name": "FlexHtx"}

#: The Flex HTx upstream's probe table matches without help - and what ``minirew device probe``
#: reports for the box this repo is built on (the serial and USB path here are the fake's).
FLEX_HTX_ENTRY: dict[str, Any] = {
    "product_name": "FlexHtx",
    "url": "usb:2-1%3A1.2?vid=2752&pid=004b",
    "version": {"hw_id": 32, "dsp_version": 115, "serial": 912345},
}

#: ... and the same hardware on the firmware this repo's preset fixtures were exported from.
FLEX_HTX_LEGACY_ENTRY: dict[str, Any] = {
    **FLEX_HTX_ENTRY,
    "product_name": "Generic",
    "version": {"hw_id": 32, "dsp_version": 113, "serial": 912345},
}

#: Something else in the house.
TWO_BY_FOUR_ENTRY: dict[str, Any] = {
    "product_name": "2x4HD",
    "url": "usb:?vid=2752&pid=0011",
    "version": {"hw_id": 10, "dsp_version": 100, "serial": 965535},
}

STATUS_SUMMARY: dict[str, Any] = {
    "master": {"preset": 1, "source": "Toslink", "volume": -18.0, "mute": False},
    "input_levels": [-60.0, -60.0],
    "output_levels": [-70.0, -70.0, -120.0, -120.0],
}


class _Handler(BaseHTTPRequestHandler):
    """The three endpoints of minidsp-rs' HTTP API, and nothing else."""

    protocol_version = "HTTP/1.1"
    server_version = "minidspd-fake/0.1.12"

    def log_message(self, *args: Any) -> None:  # pragma: no cover - silence
        pass

    def _reply(self, code: int, payload: Any) -> None:
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler's spelling
        if self.path == "/devices":
            self._reply(200, self.server.devices)
            return
        status = re.fullmatch(r"/devices/(\d+)", self.path)
        if status is not None:
            index = int(status.group(1))
            if index >= len(self.server.devices):
                self._reply(500, {"error": "index", "message": "index out of bounds"})
                return
            self._reply(200, self.server.status)
            return
        self._reply(404, {"error": "not_found", "message": f"no route {self.path}"})

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler's spelling
        config = re.fullmatch(r"/devices/(\d+)/config", self.path)
        if config is None:
            self._reply(404, {"error": "not_found", "message": f"no route {self.path}"})
            return
        raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        try:
            body = json.loads(raw)
        except json.JSONDecodeError:
            self._reply(500, {"error": "bad_json", "message": "body is not JSON"})
            return
        self.server.posts.append({"index": int(config.group(1)), "body": body})
        if self.server.failure:
            self._reply(500, {"error": "device_error", "message": self.server.failure})
            return
        self._reply(200, "ok")


class _Threaded(socketserver.ThreadingMixIn):
    allow_reuse_address = True
    daemon_threads = True


#: The unix-socket transport is what a packaged minidspd serves on, and it is Linux-flavoured;
#: the acceptance criterion says "runs on Linux", so everything else skips rather than fails.
HAS_UNIX_SOCKETS = hasattr(socketserver, "UnixStreamServer")


class _TcpDaemon(_Threaded, socketserver.TCPServer):
    pass


class _UnixDaemon(_Threaded, socketserver.UnixStreamServer):
    pass


class FakeDaemon:
    """The fake, in whatever shape the test needs: an address, recorded posts, knobs to twist."""

    def __init__(self, server: socketserver.BaseServer, url: str) -> None:
        self.server = server
        self.url = url
        self._thread = threading.Thread(target=server.serve_forever, daemon=True)
        self._thread.start()

    # -- knobs -------------------------------------------------------------------
    @property
    def devices(self) -> list[dict[str, Any]]:
        return list(self.server.devices)

    def set_devices(self, *entries: dict[str, Any]) -> None:
        self.server.devices = [dict(entry) for entry in entries]

    @property
    def posts(self) -> list[dict[str, Any]]:
        return list(self.server.posts)

    def fail_next_config_with(self, message: str | None) -> None:
        self.server.failure = message

    @property
    def status(self) -> dict[str, Any]:
        return dict(self.server.status)

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=5)


def start_daemon(*entries: dict[str, Any], status: dict[str, Any] | None = None) -> FakeDaemon:
    """A fake daemon on a loopback port, serving ``entries``.

    ``mini-pep.7`` runs the whole ``/api/device`` surface against this same double, so "device
    interaction is mocked in tests" is one mock rather than two that can disagree about the JSON.
    """
    server = _TcpDaemon(("127.0.0.1", 0), _Handler)
    server.devices = [dict(e) for e in entries] or [dict(FLEX_HT_ENTRY)]  # type: ignore[attr-defined]
    server.posts = []  # type: ignore[attr-defined]
    server.failure = None  # type: ignore[attr-defined]
    server.status = dict(STATUS_SUMMARY if status is None else status)  # type: ignore[attr-defined]
    return FakeDaemon(server, f"http://127.0.0.1:{server.server_address[1]}")


@pytest.fixture
def tcp_daemon() -> Any:
    server = _TcpDaemon(("127.0.0.1", 0), _Handler)
    server.devices = [dict(FLEX_HT_ENTRY)]  # type: ignore[attr-defined]
    server.posts = []  # type: ignore[attr-defined]
    server.failure = None  # type: ignore[attr-defined]
    server.status = dict(STATUS_SUMMARY)  # type: ignore[attr-defined]
    daemon = FakeDaemon(server, f"http://127.0.0.1:{server.server_address[1]}")
    yield daemon
    daemon.close()


@pytest.fixture
def unix_daemon(tmp_path: Path) -> Any:
    """The transport a packaged ``minidspd`` actually serves on: a unix socket."""

    if not HAS_UNIX_SOCKETS:
        pytest.skip("no AF_UNIX on this platform (Linux is the target)")
    path = tmp_path / "minidsp.sock"
    server = _UnixDaemon(str(path), _Handler)
    server.devices = [dict(FLEX_HT_ENTRY)]  # type: ignore[attr-defined]
    server.posts = []  # type: ignore[attr-defined]
    server.failure = None  # type: ignore[attr-defined]
    server.status = dict(STATUS_SUMMARY)  # type: ignore[attr-defined]
    daemon = FakeDaemon(server, f"unix://{path}")
    yield daemon
    daemon.close()


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = main(list(argv))
    captured = capsys.readouterr()
    return int(code), captured.out, captured.err


# ---------------------------------------------------------------------------------
# identity: the part of the ticket that was a question about upstream
# ---------------------------------------------------------------------------------


class TestIdentity:
    def test_flex_ht_is_generic_upstream_and_says_so(self) -> None:
        verdict, notes = classify(DeviceIdentity(31, 113), "Generic")
        assert verdict == VERDICT_FLEX_HT_NEEDS_FORCE
        text = " ".join(notes)
        assert "Generic" in text and "--force-kind flexhtx" in text
        # the three limits ADR 0004 Decision 4 names are all in the report
        assert "source" in text and "input PEQ" in text and "meter" in text

    def test_a_forced_flex_ht_says_which_definition_is_driving_it(self) -> None:
        verdict, notes = classify(DeviceIdentity(31, 113), "FlexHtx")
        assert verdict == VERDICT_FLEX_HT_FORCED
        assert "same map" in " ".join(notes)

    def test_the_flex_htx_is_the_case_upstream_matches(self) -> None:
        verdict, notes = classify(DeviceIdentity(32, 115), "FlexHtx")
        assert verdict == VERDICT_FLEX_HTX
        assert "no --force-kind" in " ".join(notes)

    def test_the_same_box_on_the_older_firmware_is_its_own_case(self) -> None:
        """``32 / 113`` is the rig before its firmware update: HTx hardware, ``Generic`` to today.

        Not pedantry - it is the difference between "this box is a mystery box" and "this box needs
        one flag", and it is the state every preset under ``tests/fixtures/minidsp/`` came from.
        """
        verdict, notes = classify(DeviceIdentity(32, 113), "Generic")
        assert verdict == VERDICT_FLEX_HTX_LEGACY
        text = " ".join(notes)
        assert "Flex HTx hardware" in text and "5c5d91be" in text and "--force-kind flexhtx" in text

    def test_an_htx_can_be_told_what_input_to_listen_to_and_an_ht_cannot(self) -> None:
        """The source table is keyed on ``hw_id``, the one place 31 and 32 diverge hardest."""
        assert source_names(DeviceIdentity(32, 115)) == (
            "Analog",
            "Toslink",
            "Spdif",
            "Usb",
            "Hdmi",
        )
        assert source_names(DeviceIdentity(32, 113)) == source_names(DeviceIdentity(32, 115))
        assert source_names(DeviceIdentity(31, 113)) == ()

    def test_another_product_is_not_planable(self) -> None:
        verdict, notes = classify(DeviceIdentity(10, 100), "2x4HD")
        assert verdict == VERDICT_OTHER
        assert "ADR 0003" in " ".join(notes)

    def test_the_fixture_preset_is_this_box_on_the_older_firmware(self) -> None:
        """The fixtures' ``<dspversion>`` is 113, which is *not* a Flex HT: the rig is a 32.

        The assertion this repo lacked while it called its own box a Flex HT: 113 is a settings
        generation two products share, so only a probe settles the identity.
        """
        text = TEMPLATE.read_text(encoding="utf-8")
        assert re.search(r"<dspversion>113</dspversion>", text)
        assert (device_module.FLEX_HTX_HW_ID, device_module.FLEX_HTX_DSP_VERSION_LEGACY) == (
            32,
            113,
        )
        assert DeviceIdentity(31, 113) != DeviceIdentity(32, 113), "the two 113s are not one box"


class TestDaemonUrlResolution:
    def test_flag_beats_environment_beats_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(device_module.ENV_DAEMON_URL, "http://127.0.0.1:1")
        assert resolve_daemon_url("http://127.0.0.1:9") == "http://127.0.0.1:9"
        assert resolve_daemon_url() == "http://127.0.0.1:1"
        monkeypatch.delenv(device_module.ENV_DAEMON_URL)
        assert resolve_daemon_url() in {
            f"unix://{device_module.DEFAULT_DAEMON_SOCKET}",
            device_module.DEFAULT_DAEMON_URL,
        }

    def test_a_bare_socket_path_is_a_socket(self) -> None:
        assert resolve_daemon_url("/tmp/minidsp.sock") == "unix:///tmp/minidsp.sock"
        assert resolve_daemon_url("unix:///tmp/x.sock") == "unix:///tmp/x.sock"

    def test_the_frame_forwarder_is_refused_before_anything_is_opened(self) -> None:
        with pytest.raises(DeviceTransportError) as excinfo:
            resolve_daemon_url("tcp://192.168.1.20:5333")
        assert "frame" in str(excinfo.value) and "unauthenticated" in str(excinfo.value)

    def test_a_scheme_that_is_not_spelled_is_named(self) -> None:
        with pytest.raises(DeviceTransportError, match="https://"):
            resolve_daemon_url("https://example.invalid/api")


# ---------------------------------------------------------------------------------
# probe
# ---------------------------------------------------------------------------------


class TestProbeAgainstTheDaemon:
    def test_tcp_probe_classifies_the_flex_ht(self, tcp_daemon: FakeDaemon) -> None:
        report = probe(DaemonClient(tcp_daemon.url))
        assert report.ok and report.error is None
        (device_reported,) = report.devices
        assert device_reported.index == 0
        assert device_reported.identity.serial == 901173
        assert device_reported.verdict == VERDICT_FLEX_HT_NEEDS_FORCE
        assert "force-kind" in report.text()

    def test_the_unix_socket_works_as_a_transport(self, unix_daemon: FakeDaemon) -> None:
        client = DaemonClient(unix_daemon.url)
        assert [entry.verdict for entry in client.list_devices()] == [VERDICT_FLEX_HT_NEEDS_FORCE]
        assert client.status(0) == STATUS_SUMMARY

    def test_status_endpoint_is_read(self, tcp_daemon: FakeDaemon) -> None:
        assert DaemonClient(tcp_daemon.url).status(0)["master"]["preset"] == 1

    def test_a_forced_box_and_a_real_htx_are_both_planable(self, tcp_daemon: FakeDaemon) -> None:
        tcp_daemon.set_devices(FLEX_HT_FORCED_ENTRY, FLEX_HTX_ENTRY, FLEX_HTX_LEGACY_ENTRY)
        report = probe(DaemonClient(tcp_daemon.url))
        assert [entry.verdict for entry in report.devices] == [
            VERDICT_FLEX_HT_FORCED,
            VERDICT_FLEX_HTX,
            VERDICT_FLEX_HTX_LEGACY,
        ]
        assert report.ok, "three Flex-family boxes, one verdict each"

    def test_an_unrelated_device_is_not_a_result(self, tcp_daemon: FakeDaemon) -> None:
        tcp_daemon.set_devices(TWO_BY_FOUR_ENTRY)
        report = probe(DaemonClient(tcp_daemon.url))
        assert not report.ok and report.devices[0].verdict == VERDICT_OTHER

    def test_an_empty_daemon_is_reachable_but_empty(self, tcp_daemon: FakeDaemon) -> None:
        tcp_daemon.set_devices()
        report = probe(DaemonClient(tcp_daemon.url))
        assert report.error is None and not report.ok
        assert "no devices" in report.text()

    def test_the_json_shape_is_stable(self, tcp_daemon: FakeDaemon) -> None:
        payload = probe(DaemonClient(tcp_daemon.url)).to_mapping()
        assert payload["ok"] is True
        assert payload["writes_enabled"] is device_module.WRITES_ENABLED
        assert payload["devices"][0]["identity"] == {
            "hw_id": 31,
            "dsp_version": 113,
            "serial": 901173,
        }


class TestTransportFailures:
    def test_connection_refused_names_the_url(self) -> None:
        with pytest.raises(DeviceTransportError) as excinfo:
            DaemonClient("http://127.0.0.1:1", timeout_s=2.0).list_devices()
        assert "127.0.0.1:1" in str(excinfo.value)
        assert "minidspd" in str(excinfo.value)

    def test_a_missing_unix_socket_is_the_same_kind_of_error(self) -> None:
        with pytest.raises(DeviceTransportError):
            DaemonClient("unix:///does/not/exist.sock").list_devices()

    def test_an_error_envelope_becomes_one_line(self, tcp_daemon: FakeDaemon) -> None:
        tcp_daemon.set_devices(FLEX_HT_ENTRY)
        tcp_daemon.fail_next_config_with("device busy")
        with pytest.raises(DeviceTransportError, match="device busy"):
            DaemonClient(tcp_daemon.url).post_config(0, {"outputs": []})

    def test_an_answer_that_is_not_json_is_named(self, tcp_daemon: FakeDaemon) -> None:
        class NotJson(_Handler):
            def do_GET(self) -> None:  # noqa: N802
                self._reply(200, b"<html>not the api</html>")

        server = _TcpDaemon(("127.0.0.1", 0), NotJson)
        server.devices, server.posts, server.failure = [], [], None  # type: ignore[attr-defined]
        server.status = {}  # type: ignore[attr-defined]
        daemon = FakeDaemon(server, f"http://127.0.0.1:{server.server_address[1]}")
        try:
            with pytest.raises(DeviceTransportError, match="not JSON"):
                DaemonClient(daemon.url).list_devices()
        finally:
            daemon.close()

    def test_a_list_shaped_answer_that_is_not_a_list_is_refused(self) -> None:
        class WrongShape(_Handler):
            def do_GET(self) -> None:  # noqa: N802
                self._reply(200, {"unexpected": True})

        server = _TcpDaemon(("127.0.0.1", 0), WrongShape)
        server.devices, server.posts, server.failure = [], [], None  # type: ignore[attr-defined]
        server.status = {}  # type: ignore[attr-defined]
        daemon = FakeDaemon(server, f"http://127.0.0.1:{server.server_address[1]}")
        try:
            with pytest.raises(DeviceTransportError, match="not a list"):
                DaemonClient(daemon.url).list_devices()
        finally:
            daemon.close()

    def test_a_probe_of_a_dead_daemon_is_a_report_not_a_traceback(self) -> None:
        report = probe(DaemonClient("http://127.0.0.1:1", timeout_s=2.0))
        assert not report.ok and "cannot reach" in report.text()


# ---------------------------------------------------------------------------------
# the CLI, which is the acceptance criterion's spelling
# ---------------------------------------------------------------------------------


class TestDeviceCli:
    def test_probe_against_the_fake_daemon(self, tcp_daemon: FakeDaemon, capsys) -> None:
        code, out, err = run(capsys, "device", "probe", "--url", tcp_daemon.url)
        assert code == 0 and err == ""
        assert "flex_ht_needs_force_kind" in out
        assert "--force-kind flexhtx" in out

    def test_probe_accepts_dry_run_because_probe_writes_nothing(self, tcp_daemon, capsys) -> None:
        code, out, _ = run(capsys, "device", "probe", "--dry-run", "--url", tcp_daemon.url)
        assert code == 0
        assert "disabled" in out  # live writes are off, and probe would not change that

    def test_probe_json_over_the_unix_socket(
        self, unix_daemon: FakeDaemon, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, out, _ = run(capsys, "--json", "device", "probe", "--url", unix_daemon.url)
        assert code == 0
        assert json.loads(out)["devices"][0]["verdict"] == VERDICT_FLEX_HT_NEEDS_FORCE

    def test_probe_exits_one_when_nothing_useful_is_attached(self, tcp_daemon, capsys) -> None:
        tcp_daemon.set_devices(TWO_BY_FOUR_ENTRY)
        code, _, _ = run(capsys, "device", "probe", "--url", tcp_daemon.url)
        assert code == 1

    def test_probe_exits_one_when_the_daemon_is_not_there(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, out, err = run(capsys, "device", "probe", "--url", "http://127.0.0.1:1")
        assert code == 1
        assert "cannot reach" in err or "cannot reach" in out

    def test_the_environment_variable_is_enough(self, tcp_daemon, monkeypatch, capsys) -> None:
        monkeypatch.setenv(device_module.ENV_DAEMON_URL, tcp_daemon.url)
        code, out, _ = run(capsys, "device", "probe")
        assert code == 0
        assert tcp_daemon.url in out

    def test_a_refused_url_is_exit_two(self, capsys: pytest.CaptureFixture[str]) -> None:
        code, _, err = run(capsys, "device", "probe", "--url", "tcp://192.168.1.20:5333")
        assert code == 2
        assert "frame" in err and "Traceback" not in err


# ---------------------------------------------------------------------------------
# push: dry by default, gated when it is not
# ---------------------------------------------------------------------------------


class TestPushAgainstTheDaemon:
    def test_dry_run_posts_nothing(self, tcp_daemon: FakeDaemon, capsys) -> None:
        code, out, _ = run(
            capsys,
            "device",
            "push",
            "--template",
            str(TEMPLATE),
            "--plan",
            str(PLAN),
            "--dry-run",
            "--url",
            tcp_daemon.url,
        )
        assert code == 0
        assert tcp_daemon.posts == []
        assert "would POST" in out and "disabled" in out

    def test_apply_is_refused_by_the_gate_and_posts_nothing(
        self, tcp_daemon: FakeDaemon, capsys
    ) -> None:
        code, _, err = run(
            capsys,
            "device",
            "push",
            "--template",
            str(TEMPLATE),
            "--plan",
            str(PLAN),
            "--apply",
            "--url",
            tcp_daemon.url,
        )
        assert code == 2
        assert "DeviceWriteGated" in err
        assert "0004-minidsp-transport.md" in err
        assert tcp_daemon.posts == []

    def test_dry_run_and_apply_cannot_be_combined(
        self, tcp_daemon: FakeDaemon, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit) as excinfo:
            main(
                [
                    "device",
                    "push",
                    "--template",
                    str(TEMPLATE),
                    "--plan",
                    str(PLAN),
                    "--dry-run",
                    "--apply",
                ]
            )
        assert excinfo.value.code == 2
        assert tcp_daemon.posts == []

    def test_the_out_file_is_the_payload_that_would_go(
        self, tcp_daemon: FakeDaemon, capsys, tmp_path: Path
    ) -> None:
        out_file = tmp_path / "push.json"
        code, _, _ = run(
            capsys,
            "device",
            "push",
            "--template",
            str(TEMPLATE),
            "--plan",
            str(PLAN),
            "--out",
            str(out_file),
        )
        assert code == 0
        payload = json.loads(out_file.read_text(encoding="utf-8"))
        assert payload["writes_enabled"] is False
        assert payload["endpoint"] == "POST /devices/0/config"
        assert payload["payloads"][0]["index"] == 0

    def test_with_the_gate_lifted_the_bodies_are_posted_one_per_output(
        self, tcp_daemon: FakeDaemon, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """What ``--apply`` will do once ADR 0004's checklist has been run.

        The gate is one constant precisely so that this test can lift it and prove the send path
        underneath it: one ``POST /devices/{i}/config`` per output, in output order.
        """
        monkeypatch.setattr(device_module, "WRITES_ENABLED", True)
        push = build_push(TEMPLATE, PLAN, daemon_url=tcp_daemon.url)
        client = DaemonClient(tcp_daemon.url)
        # this plan also asks for bass management, which the transport cannot carry; that refusal
        # is separate from the gate, and stays shut even with the gate lifted
        with pytest.raises(DeviceWriteGated, match="partial write"):
            apply_push(client, push)
        assert tcp_daemon.posts == []

        lean = build_push(TEMPLATE, _lean_plan(), daemon_url=tcp_daemon.url)
        assert lean.not_representable == ()
        apply_push(client, lean)
        assert [post["index"] for post in tcp_daemon.posts] == [0, 0]  # one device
        assert [post["body"]["index"] for post in tcp_daemon.posts] == [0, 6]  # outputs 1 and 7

    def test_a_device_error_while_applying_is_the_daemon_s_own_words(
        self, tcp_daemon: FakeDaemon, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(device_module, "WRITES_ENABLED", True)
        tcp_daemon.fail_next_config_with("hid write failed")
        push = build_push(TEMPLATE, _lean_plan(), daemon_url=tcp_daemon.url)
        with pytest.raises(MinirewError, match="hid write failed"):
            apply_push(DaemonClient(tcp_daemon.url), push)
        assert len(tcp_daemon.posts) == 1  # the first body reached the daemon; the second did not


def _lean_plan() -> dict[str, Any]:
    """A plan the transport can carry whole: trims, delays and PEQ, no crossover or BM request."""
    return {
        "schema": 1,
        "channel": [
            {
                "output": 1,
                "gain_db": -1.5,
                "delay_ms": 4.0,
                "peq": [{"freq_hz": 60.0, "q": 1.2, "gain_db": -3.0}],
            },
            {"output": 7, "gain_db": 2.0},
        ],
    }
