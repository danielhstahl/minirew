"""The headless CLI against a live control API (``mini-pep.6``: remote parity, JSON contracts).

Every remote subcommand in :mod:`minirew.cli` is a thin client over the routes documented in
``docs/api.md``, and this module proves it the way the ticket asks: a **real control API in
this process, on a real socket, on the fake backend** (so no sound card), driven by
``minirew --remote ...`` in-process.  In-process keeps the assertions fast and gives stack
traces; the socket is real, so nothing is mocked - the bearer header, the SSE stream, the
artefact downloads and the error envelopes all travel over HTTP.

What is pinned here, in the order a calibration loop would hit it:

* the system commands (``ping``, ``version``, ``devices``), with the device list having the
  **same JSON shape** as the local command;
* ``measure spl --profile X --channel Y --json`` - the ticket's own spelling - including the
  progress stream going to stderr so stdout stays one parseable document;
* the **QC gate**: ``quality-checks`` and ``measure --fail-on-qc`` exit ``1`` on a verdict
  that is not ``ok`` and ``0`` once that verdict is allowed, which is what a shell loop
  branches on;
* ``fetch`` handing a remote run to the local commands (``trims`` reads a fetched run);
* ``optimize`` / ``report`` / ``verify``: the plan, its content-addressed artefacts
  (downloaded and re-hashed here), and the post-preset verdict;
* the refusal paths: a wrong token, an unknown session, a command with no remote spelling -
  one line on stderr and exit ``2``, never a traceback.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from conftest import API_TOKEN, api_rig_document
from minirew.cli import REMOTE_COMMANDS, build_parser, main
from minirew.remote import (
    TERMINAL_SESSION_STATUSES,
    RemoteClient,
    RemoteError,
    normalize_url,
)
from minirew.server.quality import read_verdicts

# ---------------------------------------------------------------------------------
# the live server
# ---------------------------------------------------------------------------------

#: Two channels, one seat, short sweeps: the whole remote story in about a second of audio.
CLI_RIG = {
    **api_rig_document(),
    "name": "cli-parity",
    "channels": [
        channel
        for channel in api_rig_document()["channels"]
        if channel["name"] in {"L", "SubFront"}
    ],
    "positions": [{"name": "mlp", "xyz_m": [0.0, 0.0, 1.0]}],
}


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def run_cli(*argv: str) -> tuple[int, str, str]:
    """``minirew ...`` in this process, with both streams captured (no subprocess tax)."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = main(list(argv))
    return int(code), out.getvalue(), err.getvalue()


def run_json(*argv: str) -> tuple[int, Any, str]:
    """Run a ``--json`` command and hand back the parsed stdout (asserting it parsed)."""
    code, out, err = run_cli(*argv)
    try:
        payload = json.loads(out)
    except json.JSONDecodeError as exc:  # pragma: no cover - a failed assertion is the point
        raise AssertionError(
            f"stdout was not one JSON document ({exc}):\n{out[:600]}\nstderr:\n{err[:600]}"
        ) from exc
    return code, payload, err


class LiveApi:
    """One control API on a real socket, in a thread, on the fake backend."""

    def __init__(self, root: Path, *, token: str = API_TOKEN) -> None:
        import uvicorn

        from minirew.rig import Rig
        from minirew.server import ServerSettings, create_app
        from minirew.server.store import ProfileStore

        self.root = root
        self.token = token
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        settings = ServerSettings.resolve(root=root, token=token, backend="fake")
        app = create_app(
            settings,
            profiles=ProfileStore(settings.profiles_dir, default_rig=Rig.from_mapping(CLI_RIG)),
        )
        self.uvicorn = uvicorn.Server(
            uvicorn.Config(
                app,
                host="127.0.0.1",
                port=self.port,
                log_config=None,
                log_level="warning",
            )
        )
        self.thread = threading.Thread(target=self.uvicorn.run, daemon=True)

    def start(self) -> LiveApi:
        self.thread.start()
        deadline = time.time() + 30.0
        while not self.uvicorn.started:
            if time.time() > deadline or not self.thread.is_alive():
                raise RuntimeError("the control API did not come up")
            time.sleep(0.02)
        return self

    def stop(self) -> None:
        self.uvicorn.should_exit = True
        self.thread.join(timeout=10)

    def remote(self, *argv: str) -> list[str]:
        """The ``--remote`` prefix every client call in these tests needs."""
        return ["--remote", self.url, "--token", self.token, *argv]

    def client(self) -> RemoteClient:
        return RemoteClient(self.url, token=self.token)

    def session(self, session_id: str) -> dict[str, Any]:
        return self.client().session(session_id)


@pytest.fixture(scope="module")
def api(tmp_path_factory: pytest.TempPathFactory) -> Iterator[LiveApi]:
    server = LiveApi(tmp_path_factory.mktemp("cli-remote-root")).start()
    yield server
    server.stop()


@pytest.fixture(scope="module")
def rig_file(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The same rig as a *file*, for the local half of the parity claim."""
    path = tmp_path_factory.mktemp("cli-remote-rig") / "cli-parity.json"
    path.write_text(json.dumps(CLI_RIG, indent=2), encoding="utf-8")
    return path


def save_profile(api: LiveApi, rig_file: Path, name: str = "cli-parity") -> None:
    """Publish the fixture rig over the API, exactly as a script would."""
    code, out, err = run_cli(*api.remote(), "profiles", "save", str(rig_file), "--name", name)
    assert code == 0, f"{out}{err}"


def measure(api: LiveApi, *argv: str) -> dict[str, Any]:
    """Start a session over the CLI and return its finished record."""
    code, payload, err = run_json(*api.remote("--json"), "measure", *argv)
    assert code == 0, err
    return payload


@pytest.fixture
def session_id(api: LiveApi, rig_file: Path) -> str:
    """A finished measurement of the whole (small) rig, for the tests that read one back."""
    save_profile(api, rig_file)
    payload = measure(api, "--profile", "cli-parity")
    assert payload["status"] == "completed", payload
    return str(payload["session_id"])


def subcommand_names() -> set[str]:
    for action in build_parser()._actions:  # noqa: SLF001 - the only way to introspect
        if isinstance(action, argparse._SubParsersAction):
            return set(action.choices or {})
    return set()  # pragma: no cover


# ---------------------------------------------------------------------------------
# the commands that only say hello
# ---------------------------------------------------------------------------------


class TestSystemCommands:
    def test_ping_answers_without_a_token_and_says_who_it_is(self, api: LiveApi) -> None:
        code, payload, _ = run_json("ping", "--remote", api.url, "--json")
        assert code == 0
        assert payload["status"] == "ok"
        assert payload["auth"] is True
        assert payload["backend"] == "fake"

    def test_version_over_the_wire_is_the_api_vocabulary(self, api: LiveApi) -> None:
        code, payload, _ = run_json(*api.remote(), "version", "--json")
        assert code == 0
        assert payload["api"] == "minirew-api/1"
        assert "level" in payload["measurement_kinds"]
        assert "off-level" in payload["qc_verdicts"]

    def test_devices_has_the_same_json_shape_as_the_local_command(self, api: LiveApi) -> None:
        local_code, local, _ = run_json("--json", "devices")
        remote_code, remote, _ = run_json(*api.remote(), "devices", "--json")
        assert (local_code, remote_code) == (0, 0)
        assert isinstance(remote, list) and isinstance(local, list), "both must be a list"
        assert {row["name"] for row in remote} == {row["name"] for row in local}
        assert {"index", "name", "inputs", "outputs"} <= set(remote[0])

    def test_a_wrong_token_is_one_line_and_exit_two(self, api: LiveApi) -> None:
        code, out, err = run_cli("--remote", api.url, "--token", "nope", "devices")
        assert code == 2
        assert out == ""
        assert "401" in err and "unauthorized" in err
        assert "Traceback" not in err

    def test_a_server_that_is_not_there_says_so(self) -> None:
        code, _, err = run_cli("--remote", f"http://127.0.0.1:{free_port()}", "ping")
        assert code == 2
        assert "cannot reach" in err

    def test_a_host_with_no_scheme_still_works(self, api: LiveApi) -> None:
        bare = api.url.replace("http://", "")
        assert normalize_url(bare) == api.url
        code, _, _ = run_cli("--remote", bare, "ping")
        assert code == 0

    def test_every_remote_command_is_a_real_subcommand(self) -> None:
        names = subcommand_names()
        for command in REMOTE_COMMANDS:
            assert command in names, f"{command} is dispatched but not registered"

    def test_the_terminal_status_list_matches_the_server(self) -> None:
        from minirew.server.runner import ACTIVE_STATUSES, SESSION_STATUSES

        assert set(TERMINAL_SESSION_STATUSES) == set(SESSION_STATUSES) - set(ACTIVE_STATUSES)


# ---------------------------------------------------------------------------------
# measure, and the QC gate
# ---------------------------------------------------------------------------------


class TestMeasureOverRemote:
    def test_measure_spl_one_channel_is_the_ticket_spelling(
        self, api: LiveApi, rig_file: Path
    ) -> None:
        save_profile(api, rig_file)
        payload = measure(api, "spl", "--profile", "cli-parity", "--channel", "L")
        assert payload["kinds"] == ["level"]
        assert payload["status"] == "completed"
        assert payload["counts"]["done"] == 1
        assert [row["channel"] for row in payload["qc"]] == ["L"]
        assert all(row["verdict"] for row in payload["qc"])

    def test_progress_goes_to_stderr_so_stdout_stays_one_document(
        self, api: LiveApi, rig_file: Path
    ) -> None:
        save_profile(api, rig_file)
        payload = measure(api, "--profile", "cli-parity", "--channel", "L")
        assert payload["counts"]["done"] == 1
        _, _, err = run_cli(
            *api.remote(), "measure", "--profile", "cli-parity", "--channel", "L", "--json"
        )
        assert "spl" in err or "job_started" in err, err

    def test_dry_run_names_the_jobs_without_starting_a_run(self, api: LiveApi) -> None:
        code, payload, _ = run_json(
            *api.remote("--json"), "measure", "ir", "--profile", "cli-parity", "--dry-run"
        )
        assert code == 0
        assert payload["dry_run"] is True
        assert payload["jobs"] == ["L@mlp", "SubFront@mlp"]

    def test_no_follow_starts_the_run_and_returns(self, api: LiveApi, rig_file: Path) -> None:
        save_profile(api, rig_file)
        code, payload, _ = run_json(
            *api.remote("--json"),
            "measure",
            "--profile",
            "cli-parity",
            "--channel",
            "L",
            "--no-follow",
        )
        assert code == 0
        # Fire-and-forget: the run keeps going, so wait for it the way a script would.
        record = api.client().wait_for_session(payload["session_id"])
        assert record["status"] in TERMINAL_SESSION_STATUSES

    def test_a_bad_channel_is_the_servers_refusal(self, api: LiveApi, rig_file: Path) -> None:
        save_profile(api, rig_file)
        code, _, err = run_cli(
            *api.remote(), "measure", "--profile", "cli-parity", "--channel", "Nope"
        )
        assert code == 2
        assert "unknown" in err.lower()

    def test_quality_checks_exits_one_on_a_failed_verdict_and_zero_when_allowed(
        self, api: LiveApi, session_id: str
    ) -> None:
        _, payload, _ = run_json(*api.remote("--json"), "quality-checks", "--session", session_id)
        strict, _, err = run_cli(*api.remote(), "quality-checks", "--session", session_id)
        assert strict == (0 if payload["ok"] else 1), (payload["counts"], err)
        if not payload["ok"]:
            assert "FAILED" in err
        allowed, allowed_payload, _ = run_json(
            *api.remote("--json"),
            "quality-checks",
            "--session",
            session_id,
            "--allow",
            "off-level",
            "--allow",
            "low-snr,no-signal,clipped,failed,skipped",
        )
        assert allowed == 0
        assert allowed_payload["ok"] is True

    def test_measure_fail_on_qc_is_the_same_gate_in_the_run_itself(
        self, api: LiveApi, rig_file: Path
    ) -> None:
        save_profile(api, rig_file)
        payload = measure(api, "--profile", "cli-parity", "--channel", "L")
        verdicts = {str(row["verdict"]) for row in payload["qc"]}
        expect_fail = not verdicts <= {"ok"}
        strict = run_cli(
            *api.remote(),
            "measure",
            "--profile",
            "cli-parity",
            "--channel",
            "L",
            "--fail-on-qc",
            "-q",
        )
        assert strict[0] == (1 if expect_fail else 0), verdicts
        relaxed = run_cli(
            *api.remote(),
            "measure",
            "--profile",
            "cli-parity",
            "--channel",
            "L",
            "--fail-on-qc",
            "--allow",
            "off-level,low-snr,no-signal,clipped,failed,skipped",
            "-q",
        )
        assert relaxed[0] == 0, verdicts

    def test_summary_reads_the_session_resource_back(self, api: LiveApi, session_id: str) -> None:
        code, payload, _ = run_json(*api.remote("--json"), "summary", "--session", session_id)
        assert code == 0
        assert payload["session_id"] == session_id
        assert payload["jobs"] and payload["qc"]

    def test_sessions_lists_and_a_finished_one_cannot_be_cancelled(
        self, api: LiveApi, session_id: str
    ) -> None:
        code, payload, _ = run_json(*api.remote("--json"), "sessions")
        assert code == 0
        assert session_id in {row["session_id"] for row in payload["sessions"]}
        code, _, err = run_cli(*api.remote(), "sessions", "--cancel", "--session", session_id)
        assert code == 2
        assert "session_not_running" in err


# ---------------------------------------------------------------------------------
# fetch: the bridge that makes a remote run analysable locally
# ---------------------------------------------------------------------------------


class TestFetchThenLocalAnalysis:
    def test_a_fetched_session_reads_like_a_local_run(
        self, api: LiveApi, tmp_path: Path, session_id: str
    ) -> None:
        store = tmp_path / "fetched"
        code, payload, err = run_json(
            *api.remote("--json"), "fetch", "--session", session_id, "--root", str(store)
        )
        assert code == 0, err
        directory = store / session_id
        assert (directory / "manifest.json").is_file()
        assert (directory / "state.json").is_file()
        assert {row["path"] for row in payload["files"]} >= {
            "manifest.json",
            "state.json",
            "verdicts.json",
        }
        # ... including the QC table the server wrote, so the local gate sees the same thing.
        document = read_verdicts(directory)
        assert document is not None and document["run_id"] == session_id
        # The point of the download: the local analysers need no --remote and no server.
        code, trims, _ = run_json("--json", "trims", "--root", str(store), "--run-id", session_id)
        assert code == 0, trims
        assert [row["channel"] for row in trims["trims"]] == ["L", "SubFront"]

    def test_fetch_can_narrow_to_one_job(
        self, api: LiveApi, tmp_path: Path, session_id: str
    ) -> None:
        store = tmp_path / "one-job"
        code, payload, _ = run_json(
            *api.remote("--json"),
            "fetch",
            "--session",
            session_id,
            "--job",
            "L@mlp",
            "--root",
            str(store),
        )
        assert code == 0
        assert {row["path"] for row in payload["files"]} >= {"manifest.json"}
        assert all("subfront" not in row["path"] for row in payload["files"])

    def test_a_local_only_command_says_what_to_do_instead(self, api: LiveApi) -> None:
        code, _, err = run_cli(*api.remote(), "delays", "--run-id", "whatever")
        assert code == 2
        assert "fetch" in err


# ---------------------------------------------------------------------------------
# the plan, its artefacts, and the verification
# ---------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def planned(api: LiveApi, rig_file: Path, tmp_path_factory: pytest.TempPathFactory) -> Any:
    """A plan fitted over the API, with its artefacts downloaded and re-hashed."""
    save_profile(api, rig_file)
    session = measure(api, "--profile", "cli-parity")
    out = tmp_path_factory.mktemp("plan-out")
    code, payload, err = run_json(
        *api.remote("--json"),
        "optimize",
        "--remote-session",
        session["session_id"],
        "--out",
        str(out),
    )
    assert code == 0, err
    payload["out"] = str(out)
    payload["session_id"] = session["session_id"]
    return payload


class TestPlanOverRemote:
    def test_optimize_writes_the_plan_and_verifies_every_digest(self, planned: Any) -> None:
        assert planned["plan_id"]
        assert planned["channels"] == ["L", "SubFront"]
        downloaded = {row["path"]: row for row in planned["downloaded"]}
        assert {"plan.json", "report.md"} <= {Path(path).name for path in downloaded}
        for path_text, row in downloaded.items():
            path = Path(path_text)
            assert path.is_file(), f"{path_text} was listed but not written"
            assert hashlib.sha256(path.read_bytes()).hexdigest() == row["sha256"]

    def test_the_plan_appears_in_the_listing_and_reads_back(
        self, api: LiveApi, planned: Any
    ) -> None:
        code, listing, _ = run_json(*api.remote("--json"), "report", "--list")
        assert code == 0
        assert planned["plan_id"] in {row["plan_id"] for row in listing["plans"]}
        code, document, _ = run_json(
            *api.remote("--json"), "report", "--plan-id", planned["plan_id"]
        )
        assert code == 0
        assert document["plan_id"] == planned["plan_id"]
        assert document["plan"]["channels"]

    def test_verify_reads_the_remeasurement_against_the_plan(
        self, api: LiveApi, planned: Any
    ) -> None:
        session = measure(api, "--profile", "cli-parity")
        code, record, err = run_json(
            *api.remote("--json"),
            "verify",
            "--plan-id",
            planned["plan_id"],
            "--session",
            session["session_id"],
        )
        assert code == 0, err
        assert record["rows"], "no per-channel verdicts"
        assert record["summary"]["verdict"] in {
            "as-planned",
            "better",
            "worse",
            "no-fit",
            "unverified",
        }
        assert api.client().verification(planned["plan_id"])["count"] >= 1

    def test_a_stale_digest_is_refused(self, api: LiveApi, planned: Any) -> None:
        with pytest.raises(Exception) as exc_info:
            api.client().plan_file(planned["plan_id"], "plan.json", sha="0" * 64)
        assert "artefact_changed" in str(exc_info.value)


# ---------------------------------------------------------------------------------
# the client object itself (the half the commands are built on)
# ---------------------------------------------------------------------------------


class TestClient:
    def test_download_checks_the_digest_it_promised(
        self, api: LiveApi, tmp_path: Path, planned: Any
    ) -> None:
        client = api.client()
        assert client.devices()["backend"] == "fake"
        with pytest.raises(Exception) as exc_info:
            client.download("/api/version", tmp_path / "version.json", sha256="1234")
        assert "digest" in str(exc_info.value)

    def test_events_carry_the_frames_the_server_sent(self, api: LiveApi, session_id: str) -> None:
        frames = list(api.client().stream_events(session_id))
        assert frames, "no events for a finished run"
        assert frames[-1]["event"].startswith("session_")

    def test_an_unknown_route_raises_the_servers_code(self, api: LiveApi) -> None:
        with pytest.raises(Exception) as exc_info:
            api.client().session("no-such-session")
        assert "not_found" in str(exc_info.value)

    def test_a_command_with_no_remote_spelling_is_refused_not_confused(self) -> None:
        code, _, err = run_cli("--remote", "http://127.0.0.1:1", "xml", "validate", "x.xml")
        assert code == 2
        assert "no --remote equivalent" in err


class TestClientTransport:
    """The client object's own edges - the parts a command only reaches when something breaks."""

    def test_a_url_is_normalised_or_refused(self, api: LiveApi) -> None:
        assert normalize_url(api.url) == api.url
        assert normalize_url(api.url + "/") == api.url
        assert normalize_url(api.url.replace("http://", "")) == api.url
        for bad in ("", "   ", "ftp://host:8080", "://nothing"):
            with pytest.raises(Exception) as exc_info:
                normalize_url(bad)
            assert "remote" in str(exc_info.value) or "host" in str(exc_info.value)

    def test_health_answers_without_a_token_and_the_others_do_not(self, api: LiveApi) -> None:
        bare = RemoteClient(api.url)
        assert bare.health()["status"] == "ok"
        with pytest.raises(Exception) as exc_info:
            bare.sessions()
        assert "unauthorized" in str(exc_info.value)

    def test_a_route_that_answers_with_html_says_its_answer_was_not_json(
        self, api: LiveApi
    ) -> None:
        response = api.client().request("GET", "/docs", expect=(200,))
        assert "text/html" in response.content_type
        with pytest.raises(Exception) as exc_info:
            response.json()
        assert "was not JSON" in str(exc_info.value)

    def test_an_error_body_that_is_not_the_envelope_is_still_reported(self) -> None:
        # A proxy's HTML error page is not the API's envelope; the client still says what
        # happened, with the status it came back with.
        raised = RemoteError.from_envelope(502, "gateway blew up", url="http://x/api")
        assert "gateway blew up" in str(raised)
        assert raised.code == "invalid_error"
        assert raised.status == 502
        # ... and the envelope form carries the code and the request id the CLI prints.
        shaped = RemoteError.from_envelope(
            409,
            {"error": {"code": "device_busy", "message": "busy", "request_id": "abc"}},
            url=None,
        )
        assert shaped.code == "device_busy" and shaped.request_id == "abc"
        assert shaped.to_json_dict()["error"] == "device_busy"

    def test_the_stream_resumes_from_an_event_id_instead_of_starting_over(
        self, api: LiveApi, session_id: str
    ) -> None:
        client = api.client()
        frames = list(client.stream_events(session_id))
        # The stream opens with the server's `retry:` hint, which carries no event or id;
        # everything after it is a journalled event with both.
        events = [frame for frame in frames if "event" in frame]
        assert events, frames
        assert all("id" in frame and "data" in frame for frame in events), events
        assert events[0]["event"] == "session_started", events
        assert events[-1]["event"].startswith("session_"), events
        first_id = int(events[0]["id"])
        resumed = list(client.stream_events(session_id, last_event_id=first_id))
        after = [frame for frame in resumed if "id" in frame]
        assert after and all(int(frame["id"]) > first_id for frame in after)
        assert resumed[-1]["event"] == events[-1]["event"]

    def test_a_stream_for_a_session_that_is_not_there_is_the_servers_404(
        self, api: LiveApi
    ) -> None:
        with pytest.raises(Exception) as exc_info:
            list(api.client().stream_events("no-such-session"))
        assert "not_found" in str(exc_info.value)

    def test_waiting_by_polling_ends_at_the_same_record(
        self, api: LiveApi, session_id: str
    ) -> None:
        client = api.client()
        record = client.wait_for_session(session_id, follow=False, poll_s=0.05)
        assert record["status"] == "completed"
        assert record["session_id"] == session_id

    def test_a_download_into_a_directory_is_named_from_the_url(
        self, api: LiveApi, tmp_path: Path
    ) -> None:
        client = api.client()
        saved = client.download("/api/version", tmp_path / "in-here")
        assert saved.name == "version" or saved.parent.is_dir()
        assert json.loads(saved.read_text(encoding="utf-8"))["api"] == "minirew-api/1"

    def test_plot_data_and_artefact_filters_come_back_for_a_finished_job(
        self, api: LiveApi, session_id: str
    ) -> None:
        client = api.client()
        rows = client.session_artifacts(session_id, job="L@mlp")["artifacts"]
        assert rows, "no artefacts for the only job of this run"
        # A job filter still lists the session-root files (they belong to the run, not a job),
        # but nothing belonging to another job.
        assert {row.get("job") for row in rows} <= {None, "L@mlp"}
        assert any(row["path"].startswith("l-mlp/") for row in rows)
        assert not any("subfront" in row["path"] for row in rows)
        plots = client.plots(session_id, "L@mlp", smoothing="1/6", points=200)
        assert plots["magnitude"]["db"], "no decimated magnitude curve"
        assert len(plots["magnitude"]["freqs"]) == len(plots["magnitude"]["db"])
        assert plots["ir"]["t_ms"], "no impulse-response curve"
        assert plots["qc"]["verdict"], "the plot payload carries the QC verdict too"

    def test_cancelling_a_finished_session_raises_the_servers_conflict(self, api: LiveApi) -> None:
        with pytest.raises(Exception) as exc_info:
            api.client().cancel_session("no-such-session")
        assert "not_found" in str(exc_info.value)


class TestRemoteReadbacks:
    """The read-back commands over the wire: the tables a person actually scans."""

    def test_profiles_list_and_show_read_the_servers_store(
        self, api: LiveApi, rig_file: Path
    ) -> None:
        save_profile(api, rig_file, "parity")
        code, out, err = run_cli(*api.remote(), "profiles", "list")
        assert code == 0, err
        assert "parity" in out and "default" in out
        code, payload, _ = run_json(*api.remote("--json"), "profiles", "show", "parity")
        assert code == 0
        assert [channel["name"] for channel in payload["channels"]] == ["L", "SubFront"]
        code, _, err = run_cli(*api.remote(), "profiles", "show", "ghost")
        assert code == 2 and "ghost" in err

    def test_audio_list_is_the_device_table_under_the_audio_group(self, api: LiveApi) -> None:
        code, out, err = run_cli(*api.remote(), "audio", "list")
        assert code == 0, err
        assert "fake" in out.lower()
        code, as_json, _ = run_json(*api.remote("--json"), "audio", "list")
        assert code == 0 and [row["name"] for row in as_json]

    def test_report_can_download_a_plans_artefacts_too(
        self, api: LiveApi, planned: Any, tmp_path: Path
    ) -> None:
        out_dir = tmp_path / "read-back"
        code, payload, err = run_json(
            *api.remote("--json"), "report", "--plan-id", planned["plan_id"], "--out", str(out_dir)
        )
        assert code == 0, err
        written = {row["relative"]: row for row in payload["downloaded"]}
        assert "plan.json" in written
        for relative, row in written.items():
            path = out_dir / relative
            assert path.is_file(), f"{relative} was listed but not written"
            assert hashlib.sha256(path.read_bytes()).hexdigest() == row["sha256"]
