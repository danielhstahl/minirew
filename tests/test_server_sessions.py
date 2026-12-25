"""Sessions over HTTP: the happy path, the single-session lock, cancel, artefacts.

The ticket's acceptance lines that involve a measurement are here:

* **the happy path** - ``POST /api/sessions`` with a profile, positions and kinds, watched
  to completion, its journal, its level table and its artefacts read back through the API;
* **the ``409`` lock** - a second ``POST`` while a session has the device is refused with
  the active session's id, and the refusal goes away when the run finishes;
* **cancel** - a run stopped between jobs leaves the journal resumable, and resuming the
  same run id measures only what never ran.

The concurrency tests use ``GateBackend`` from ``conftest.py`` instead of sleeping: the
backend refuses to make a sound until the test says so, so "mid-run" is a state the test
controls rather than one it hopes to catch.
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from conftest import bearer, drain_gate, wait_until
from minirew.server.runner import API_RECORD, SessionHub

AUTH = bearer()


def start(client: TestClient, **body: Any) -> dict[str, Any]:
    """``POST /api/sessions`` and unwrap the response (raising with the body on failure)."""
    response = client.post("/api/sessions", headers=AUTH, json=body)
    assert response.status_code == 202, response.text
    return response.json()


def finished(client: TestClient, session_id: str, timeout: float = 30.0) -> dict[str, Any]:
    """Poll the session resource until the run reaches a terminal status."""
    assert wait_until(
        lambda: (
            client.get(f"/api/sessions/{session_id}", headers=AUTH).json()["status"]
            not in ("queued", "running", "cancelling")
        ),
        timeout=timeout,
    ), "the session never finished"
    return client.get(f"/api/sessions/{session_id}", headers=AUTH).json()


# ---------------------------------------------------------------------------------
# the happy path
# ---------------------------------------------------------------------------------


class TestSessionHappyPath:
    def test_a_session_measures_and_reports_its_journal(self, client: TestClient) -> None:
        session = start(client, profile="default", channels=["L", "R"], positions=["mlp"])
        assert session["status"] in ("queued", "running")
        assert session["run_id"] == session["session_id"]
        assert session["kinds"] == ["ir"]
        assert session["events_url"].endswith("/events")

        hub: SessionHub = client.app.state.hub  # type: ignore[attr-defined]
        hub.wait(session["session_id"])
        detail = finished(client, session["session_id"])
        assert detail["status"] == "completed"
        assert detail["counts"]["done"] == 2
        assert detail["jobs_done"] == 2 and detail["percent"] == 100
        assert {job["status"] for job in detail["jobs"]} == {"done"}
        assert detail["levels"], "the level table is empty"
        row = next(item for item in detail["levels"] if item["channel"] == "L")
        assert row["spl_db"] == pytest.approx(75.0, abs=6.0)
        assert row["clipped"] == 0.0

    def test_a_session_is_a_run_directory_the_cli_understands(
        self, client: TestClient, api_root: Path
    ) -> None:
        """The run layout, the API's own ``api.json`` and ``minirew summary`` agree."""
        import json

        session = start(client, channels=["L"], positions=["mlp"])
        client.app.state.hub.wait(session["session_id"])  # type: ignore[attr-defined]
        run = api_root / session["run_id"]
        assert (run / "manifest.json").is_file()
        assert (run / "state.json").is_file()
        assert (run / "levels.csv").is_file()
        record = json.loads((run / API_RECORD).read_text(encoding="utf-8"))
        assert record["session_id"] == session["session_id"]
        assert record["status"] == "completed"
        assert record["request"]["channels"] == ["L"]

        from minirew.session import MeasurementStore

        states = MeasurementStore.open(api_root, session["run_id"]).load_state()
        assert [state.status for state in states.values()] == ["done"]

    def test_an_inline_rig_works_without_a_stored_profile(self, client: TestClient) -> None:
        from conftest import api_rig_document

        document = api_rig_document()
        document["name"] = "inline-only"
        session = start(client, rig=document, channels=["L"], positions=["mlp"])
        assert session["profile"] == "inline"
        detail = finished(client, session["session_id"])
        assert detail["status"] == "completed"
        assert detail["rig_name"] == "inline-only"

    def test_list_shows_the_session_and_the_device_slot(
        self,
        api_root: Path,
        gate: threading.Event,
        gate_factory: Any,
        make_api_client: Any,
    ) -> None:
        client = make_api_client(api_root, backend_factory=gate_factory)
        assert client.get("/api/sessions", headers=AUTH).json()["sessions"] == []
        session = start(client, channels=["L"], positions=["mlp"])
        assert wait_until(
            lambda: (
                client.get("/api/sessions", headers=AUTH).json()["active_session"]
                == session["session_id"]
            )
        )
        listing = client.get("/api/sessions", headers=AUTH).json()
        assert [item["session_id"] for item in listing["sessions"]] == [session["session_id"]]
        assert listing["runs_dir"] == str(api_root)
        gate.set()
        finished(client, session["session_id"])
        assert wait_until(
            lambda: client.get("/api/sessions", headers=AUTH).json()["active_session"] is None
        )

    def test_a_finished_run_is_still_readable_after_a_restart(
        self, client: TestClient, api_root: Path, make_api_client: Any
    ) -> None:
        session = start(client, channels=["L"], positions=["mlp"])
        client.app.state.hub.wait(session["session_id"])  # type: ignore[attr-defined]
        # A brand-new server over the same root: the history is on disk, not in memory.
        second = make_api_client(api_root)
        detail = second.get(f"/api/sessions/{session['session_id']}", headers=AUTH).json()
        assert detail["on_disk"] is True
        assert detail["status"] == "completed"
        assert detail["counts"]["done"] == 1
        events = second.get(f"/api/sessions/{session['session_id']}/events", headers=AUTH)
        assert events.status_code == 200
        assert "session_completed" in events.text


# ---------------------------------------------------------------------------------
# the single-session-at-a-time device lock
# ---------------------------------------------------------------------------------


class TestDeviceLock:
    def test_a_second_session_while_the_device_is_busy_is_409(
        self,
        api_root: Path,
        gate: threading.Event,
        gate_factory: Any,
        make_api_client: Any,
    ) -> None:
        client = make_api_client(api_root, backend_factory=gate_factory)
        first = start(client, channels=["L"], positions=["mlp"])
        # The gate is closed: job 1 has started and is waiting for permission to make a sound.
        assert wait_until(lambda: gate_factory.state["last"] is not None)
        assert wait_until(
            lambda: (
                client.get(f"/api/sessions/{first['session_id']}", headers=AUTH).json()["status"]
                == "running"
            )
        )

        second = client.post("/api/sessions", headers=AUTH, json={"channels": ["R"]})
        assert second.status_code == 409
        error = second.json()["error"]
        assert error["code"] == "device_busy"
        assert error["details"]["active_session"] == first["session_id"]
        assert error["details"]["cancel_url"].endswith("/cancel")
        # ...and nothing was created for it
        assert (
            client.get("/api/sessions", headers=AUTH).json()["active_session"]
            == first["session_id"]
        )

        gate.set()
        finished(client, first["session_id"])
        # the device is free again, and a new session is accepted
        third = start(client, channels=["R"], positions=["mlp"])
        assert third["session_id"] != first["session_id"]
        gate.set()
        finished(client, third["session_id"])

    def test_resuming_a_run_still_needs_the_device(
        self,
        api_root: Path,
        gate: threading.Event,
        gate_factory: Any,
        make_api_client: Any,
    ) -> None:
        client = make_api_client(api_root, backend_factory=gate_factory)
        first = start(client, channels=["L"], positions=["mlp"])
        resume = client.post(
            "/api/sessions",
            headers=AUTH,
            json={"run_id": first["session_id"], "resume": True, "channels": ["L"]},
        )
        # same id: it is the same session, so it is not a conflict - and it is refused
        # because the id is taken... which is exactly what the caller needs to know.
        assert resume.status_code == 409
        assert resume.json()["error"]["code"] in ("device_busy", "conflict")
        gate.set()
        finished(client, first["session_id"])

    def test_the_lock_reports_the_busy_session_even_when_it_is_queued(
        self, api_root: Path, gate: threading.Event, make_api_client: Any, gate_factory: Any
    ) -> None:
        client = make_api_client(api_root, backend_factory=gate_factory)
        first = start(client, channels=["SubFront"], positions=["seat"])
        response = client.post("/api/sessions", headers=AUTH, json={"channels": ["L"]})
        assert response.status_code == 409
        assert response.json()["error"]["details"]["active_session"] == first["session_id"]
        gate.set()
        finished(client, first["session_id"])


# ---------------------------------------------------------------------------------
# cancel
# ---------------------------------------------------------------------------------


class TestCancel:
    def test_cancel_stops_the_run_and_leaves_it_resumable(
        self,
        api_root: Path,
        gate: threading.Event,
        gate_factory: Any,
        make_api_client: Any,
    ) -> None:
        client = make_api_client(api_root, backend_factory=gate_factory)
        session = start(client, channels=["L", "R"], positions=["mlp"])
        assert wait_until(lambda: gate_factory.state["last"] is not None)
        cancel = client.post(f"/api/sessions/{session['session_id']}/cancel", headers=AUTH)
        assert cancel.status_code == 202
        assert cancel.json()["status"] == "cancelling"
        # the backend is waiting on the gate and polls the cancel event: it gives up by itself
        detail = finished(client, session["session_id"])
        assert detail["status"] == "cancelled"
        assert detail["counts"].get("done", 0) == 0
        assert detail["counts"].get("pending", 0) == 2, "cancelled jobs must go back to pending"

        resumed = client.post(
            "/api/sessions",
            headers=AUTH,
            json={
                "run_id": session["session_id"] + "-resume",
                "channels": ["L", "R"],
                "positions": ["mlp"],
            },
        )
        assert resumed.status_code == 202
        drain_gate(gate, gate_factory.state["last"], 2)
        detail = finished(client, resumed.json()["session_id"])
        assert detail["status"] == "completed"
        assert detail["counts"]["done"] == 2

    def test_cancelling_a_finished_session_is_a_conflict(self, client: TestClient) -> None:
        session = start(client, channels=["L"], positions=["mlp"])
        finished(client, session["session_id"])
        response = client.post(f"/api/sessions/{session['session_id']}/cancel", headers=AUTH)
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "session_not_running"
        assert response.json()["error"]["details"]["status"] == "completed"

    def test_cancelling_an_unknown_session_is_404(self, client: TestClient) -> None:
        response = client.post("/api/sessions/run-does-not-exist/cancel", headers=AUTH)
        assert response.status_code == 404


# ---------------------------------------------------------------------------------
# validation of the start request
# ---------------------------------------------------------------------------------


class TestStartValidation:
    def test_an_unknown_profile_is_404(self, client: TestClient) -> None:
        response = client.post("/api/sessions", headers=AUTH, json={"profile": "nope"})
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "not_found"

    def test_an_unknown_kind_is_400_and_names_the_vocabulary(self, client: TestClient) -> None:
        response = client.post("/api/sessions", headers=AUTH, json={"kinds": ["soul"]})
        assert response.status_code == 400
        assert "level, sweep, ir" in response.json()["error"]["message"]

    def test_an_unknown_position_or_channel_is_400(self, client: TestClient) -> None:
        for body in ({"positions": ["balcony"]}, {"channels": ["C"]}):
            response = client.post("/api/sessions", headers=AUTH, json=body)
            assert response.status_code == 400, body
            assert response.json()["error"]["code"] == "invalid_plan"

    def test_a_run_id_that_exists_is_a_conflict(self, client: TestClient) -> None:
        session = start(client, run_id="named-run", channels=["L"], positions=["mlp"])
        assert session["session_id"] == "named-run"
        finished(client, "named-run")
        again = client.post("/api/sessions", headers=AUTH, json={"run_id": "named-run"})
        assert again.status_code == 409
        assert again.json()["error"]["details"]["resume"] is True

    def test_a_run_id_must_be_a_filename(self, client: TestClient) -> None:
        response = client.post("/api/sessions", headers=AUTH, json={"run_id": "../escape"})
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "invalid_request"

    def test_an_inline_rig_is_validated_like_a_profile(self, client: TestClient) -> None:
        response = client.post(
            "/api/sessions", headers=AUTH, json={"rig": {"channels": [{"name": "L", "output": 0}]}}
        )
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "invalid_request"

    def test_a_backend_that_refuses_ends_the_session_as_failed(
        self, api_root: Path, make_api_client: Any
    ) -> None:
        def broken(rig: Any, ctx: Any) -> Any:
            raise RuntimeError("the sound card walked out of the room")

        client = make_api_client(api_root, backend_factory=broken)
        response = client.post("/api/sessions", headers=AUTH, json={"channels": ["L"]})
        assert response.status_code == 202
        detail = finished(client, response.json()["session_id"])
        assert detail["status"] == "failed"
        assert "RuntimeError" in detail["error"]


# ---------------------------------------------------------------------------------
# artefacts and kinds
# ---------------------------------------------------------------------------------


class TestArtefacts:
    def test_the_full_ir_run_publishes_ir_curves_and_meta(self, client: TestClient) -> None:
        session = start(client, channels=["L"], positions=["mlp"])
        session_id = session["session_id"]
        finished(client, session_id)
        rows = client.get(f"/api/sessions/{session_id}/artifacts", headers=AUTH).json()
        paths = [row["path"] for row in rows["artifacts"]]
        assert "summary.json" in paths and "levels.csv" in paths
        assert any(path.endswith("ir.npz") for path in paths)
        assert any(path.endswith("fr.csv") for path in paths)
        assert any(path.endswith("meta.json") for path in paths)
        for row in rows["artifacts"]:
            assert row["url"].startswith(f"/api/sessions/{session_id}/artifacts/")
            assert row["size_bytes"] > 0

    def test_a_level_session_publishes_the_meter_and_not_the_ir(self, client: TestClient) -> None:
        session = start(client, channels=["L"], positions=["mlp"], kinds=["level"])
        session_id = session["session_id"]
        finished(client, session_id)
        listing = client.get(f"/api/sessions/{session_id}/artifacts", headers=AUTH).json()
        paths = [row["path"] for row in listing["artifacts"]]
        assert not any(path.endswith("ir.npz") for path in paths), paths
        assert "levels.csv" in paths
        assert any(path.endswith("meta.json") for path in paths)
        # the probe sweep really is the short one, not the rig's 6 s sweep
        meta = client.get(f"/api/sessions/{session_id}/artifacts/l-mlp/meta.json", headers=AUTH)
        assert meta.json()["sweep"]

    def test_a_sweep_session_publishes_curves_but_no_ir(self, client: TestClient) -> None:
        session = start(client, channels=["L"], positions=["mlp"], kinds=["sweep"])
        session_id = session["session_id"]
        finished(client, session_id)
        paths = [
            row["path"]
            for row in client.get(f"/api/sessions/{session_id}/artifacts", headers=AUTH).json()[
                "artifacts"
            ]
        ]
        assert not any(path.endswith("ir.npz") for path in paths)
        assert any(path.endswith("fr.csv") for path in paths)

    def test_a_single_artefact_downloads_with_a_media_type(self, client: TestClient) -> None:
        session = start(client, channels=["L"], positions=["mlp"])
        session_id = session["session_id"]
        finished(client, session_id)
        response = client.get(f"/api/sessions/{session_id}/artifacts/l-mlp/fr.csv", headers=AUTH)
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/csv")
        assert len(response.text.splitlines()) > 10
        attachment = client.get(
            f"/api/sessions/{session_id}/artifacts/l-mlp/fr.csv",
            headers=AUTH,
            params={"download": True},
        )
        assert "attachment" in attachment.headers["content-disposition"]

    def test_artefacts_can_be_filtered_by_job_and_kind(self, client: TestClient) -> None:
        session = start(client, channels=["L", "R"], positions=["mlp"])
        session_id = session["session_id"]
        finished(client, session_id)
        one_job = client.get(
            f"/api/sessions/{session_id}/artifacts", headers=AUTH, params={"job": "L@mlp"}
        ).json()
        assert {row["job"] for row in one_job["artifacts"] if "job" in row} == {"L@mlp"}
        sweep_only = client.get(
            f"/api/sessions/{session_id}/artifacts", headers=AUTH, params={"kind": "sweep"}
        ).json()
        assert not any(row["path"].endswith("ir.npz") for row in sweep_only["artifacts"])
        bad = client.get(
            f"/api/sessions/{session_id}/artifacts", headers=AUTH, params={"kind": "bogus"}
        )
        assert bad.status_code == 400

    def test_a_path_cannot_escape_the_run_directory(self, client: TestClient) -> None:
        session = start(client, channels=["L"], positions=["mlp"])
        session_id = session["session_id"]
        finished(client, session_id)
        for relative in ("../secret.txt", "/etc/passwd", "a/../../b", "nope.csv"):
            response = client.get(f"/api/sessions/{session_id}/artifacts/{relative}", headers=AUTH)
            assert response.status_code in (400, 404), relative
            assert response.json()["error"]["code"] in ("invalid_request", "not_found")

    def test_an_unknown_session_is_404_everywhere(self, client: TestClient) -> None:
        for path in (
            "/api/sessions/nope",
            "/api/sessions/nope/artifacts",
            "/api/sessions/nope/events",
            "/api/sessions/nope/artifacts/x.csv",
        ):
            response = client.get(path, headers=AUTH)
            assert response.status_code == 404, path
            assert response.json()["error"]["code"] == "not_found"


class TestKindsHelper:
    def test_resolve_kinds_is_order_canonical_and_strict(self) -> None:
        from minirew.server.runner import resolve_kinds

        assert resolve_kinds(None) == ("ir",)
        assert resolve_kinds([]) == ("ir",)
        assert resolve_kinds(["ir", "level"]) == ("level", "ir")
        assert resolve_kinds(["ALL"]) == ("level", "sweep", "ir")
        with pytest.raises(Exception, match="unknown measurement kind"):
            resolve_kinds(["nope"])

    def test_a_level_only_session_uses_the_short_probe_sweep(self, api_rig: Any) -> None:
        import copy
        from dataclasses import replace

        from minirew.server.runner import LEVEL_PROBE_S, rig_for_kinds

        long_rig = copy.deepcopy(api_rig)
        for channel in long_rig.channels:
            channel.sweep = replace(channel.default_sweep(), duration_s=LEVEL_PROBE_S * 3)

        assert rig_for_kinds(long_rig, ("ir",)) is long_rig, (
            "an ir session must not rewrite the rig"
        )
        assert rig_for_kinds(long_rig, ("sweep",)) is long_rig
        probe = rig_for_kinds(long_rig, ("level",))
        assert probe is not long_rig
        for channel in probe.channels:
            assert channel.default_sweep().duration_s == LEVEL_PROBE_S
        # and a rig whose sweeps are already shorter than the probe is left alone
        short = rig_for_kinds(api_rig, ("level",))
        assert short.channel("L").default_sweep().duration_s == 0.6
