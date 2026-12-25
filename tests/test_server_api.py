"""The control API's contract: auth, the error envelope, the system routes, the log line.

These are the acceptance-criteria tests for the parts of ``mini-pep.1`` that are not a
measurement - ``401 unless the bearer token matches``, the ``machine-readable error
envelope``, ``structured logging`` and ``OpenAPI served at /docs``.  The measurement-shaped
ones (the happy path, the ``409`` device lock, SSE event ordering) live in
``tests/test_server_sessions.py`` and ``tests/test_server_sse.py``.

Everything here runs against a server whose audio is injected (``make_api_client``), so the
whole file is hardware-free, and every failure is asserted as an *envelope* rather than a
string match: ``code`` is the API's promise, ``message`` is prose.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from conftest import API_TOKEN, bearer
from minirew.config import AppConfig
from minirew.errors import ConfigError, PlanningError
from minirew.logging import get_logger
from minirew.server import ServerSettings, create_app
from minirew.server.auth import check_token
from minirew.server.errors import ApiError, classify, error_payload
from minirew.server.settings import ENV_API_TOKEN

#: Routes that must answer without any credential at all (health probes) - and only these.
PUBLIC_PATHS = ("/", "/api/health", "/docs", "/openapi.json", "/redoc")


class RecordHandler(logging.Handler):
    """Collects records straight off the ``minirew.server`` logger."""

    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


def envelope(response: Any) -> dict[str, Any]:
    """The ``error`` object of a failed response (and a loud failure if it is not one)."""
    payload = response.json()
    assert "error" in payload, f"not an error envelope: {payload}"
    error = payload["error"]
    assert {"code", "message", "status"} <= set(error), error
    assert error["status"] == response.status_code
    return error


# ---------------------------------------------------------------------------------
# auth: 401 unless the bearer token matches
# ---------------------------------------------------------------------------------


class TestBearerAuth:
    def test_health_is_the_only_unauthenticated_api_route(self, client: TestClient) -> None:
        assert client.get("/api/health").status_code == 200
        for path in (
            "/api/devices",
            "/api/version",
            "/api/sessions",
            "/api/profiles",
            "/api/plans",
        ):
            assert client.get(path).status_code == 401, path

    def test_a_missing_token_is_401_with_a_bearer_challenge(self, client: TestClient) -> None:
        response = client.get("/api/devices")
        assert response.status_code == 401
        error = envelope(response)
        assert error["code"] == "unauthorized"
        assert response.headers["www-authenticate"].startswith("Bearer")

    def test_a_wrong_token_is_401_and_says_the_same_thing(self, client: TestClient) -> None:
        response = client.get("/api/sessions", headers=bearer("not-the-token"))
        assert response.status_code == 401
        assert envelope(response)["code"] == "unauthorized"
        # and it is logged: a fumbled token is an operational signal, not silence
        handler = attach_server_log()
        try:
            client.get("/api/sessions", headers=bearer("nope"))
        finally:
            detach_server_log(handler)
        assert any("bearer token" in record.getMessage() for record in handler.records)

    def test_the_right_token_works_everywhere(self, client: TestClient) -> None:
        for path in (
            "/api/devices",
            "/api/version",
            "/api/sessions",
            "/api/profiles",
            "/api/plans",
        ):
            assert client.get(path, headers=bearer()).status_code == 200, path

    def test_a_request_with_no_token_configured_passes(
        self, api_root: Path, make_api_client: Any
    ) -> None:
        open_server = make_api_client(api_root, token=None)
        assert open_server.get("/api/sessions").status_code == 200
        assert open_server.get("/api/health").json()["auth"] is False

    def test_query_token_is_accepted_only_on_the_stream(
        self, client: TestClient, api_root: Path, make_api_client: Any
    ) -> None:
        """``?access_token=`` exists for ``EventSource`` and for nothing else."""
        assert client.get("/api/sessions", params={"access_token": API_TOKEN}).status_code == 401
        session = client.post(
            "/api/sessions",
            headers=bearer(),
            json={"channels": ["L"], "positions": ["mlp"]},
        ).json()
        hub = client.app.state.hub  # type: ignore[attr-defined]
        hub.wait(session["session_id"])
        response = client.get(
            f"/api/sessions/{session['session_id']}/events", params={"access_token": API_TOKEN}
        )
        assert response.status_code == 200
        assert "text/event-stream" in response.headers["content-type"]
        assert client.get(f"/api/sessions/{session['session_id']}/events").status_code == 401

    def test_check_token_is_constant_time_and_rejects_every_mismatch(self) -> None:
        settings = ServerSettings(token="hunter2")
        check_token(settings, "hunter2")
        for bad in (None, "", "hunter", "HUNTER2", "hunter2 "):
            with pytest.raises(ApiError) as excinfo:
                check_token(settings, bad)
            assert excinfo.value.status_code == 401
        # ...and with auth off nothing is refused
        check_token(ServerSettings(token=None), None)


# ---------------------------------------------------------------------------------
# the error envelope
# ---------------------------------------------------------------------------------


class TestErrorEnvelope:
    def test_unknown_route_and_wrong_verb_use_the_envelope(self, client: TestClient) -> None:
        assert envelope(client.get("/api/not-a-thing", headers=bearer()))["code"] == "not_found"
        assert (
            envelope(client.delete("/api/health", headers=bearer()))["code"] == "method_not_allowed"
        )

    def test_an_invalid_body_lists_the_fields_that_broke(self, client: TestClient) -> None:
        response = client.post(
            "/api/sessions",
            headers=bearer(),
            json={"channels": ["L"], "level_dbfs": 5.0, "surprise": True},
        )
        assert response.status_code == 422
        error = envelope(response)
        fields = {problem["field"] for problem in error["details"]["errors"]}
        assert {"level_dbfs", "surprise"} <= fields

    def test_a_library_error_becomes_a_status_and_a_code(self, client: TestClient) -> None:
        # PlanningError (an unknown channel in the rig) is the CLI's usual refusal, and the
        # API has to say it with a number rather than a traceback.
        response = client.post("/api/sessions", headers=bearer(), json={"channels": ["nope"]})
        assert response.status_code == 400
        error = envelope(response)
        assert error["code"] == "invalid_plan"
        assert "nope" in error["message"]

    def test_classify_maps_the_library_hierarchy_onto_statuses(self) -> None:
        assert classify(ConfigError("x")) == (400, "invalid_config")
        assert classify(PlanningError("x")) == (400, "invalid_plan")
        assert classify(MinirewProbe().backend_error()) == (503, "backend_unavailable")
        assert classify(MinirewProbe().device_error()) == (503, "device_not_found")
        assert classify(MinirewProbe().cancelled()) == (409, "session_cancelled")
        assert classify(MinirewProbe().other()) == (500, "internal_error")

    def test_error_payload_shape(self) -> None:
        payload = error_payload("nope", "gone", status=404, details={"a": 1}, request_id="r1")
        assert payload == {
            "error": {
                "code": "nope",
                "message": "gone",
                "status": 404,
                "details": {"a": 1},
                "request_id": "r1",
            }
        }

    def test_every_response_carries_a_request_id(self, client: TestClient) -> None:
        response = client.get("/api/health")
        assert response.headers["x-request-id"]
        failed = client.get("/api/nope", headers=bearer())
        assert failed.headers["x-request-id"]
        assert envelope(failed)["request_id"] == failed.headers["x-request-id"]


class MinirewProbe:
    """Tiny factory of library errors, so :func:`classify` is tested on real instances."""

    def backend_error(self) -> Exception:
        from minirew.errors import BackendError

        return BackendError("no such card")

    def device_error(self) -> Exception:
        from minirew.errors import DeviceNotFoundError

        return DeviceNotFoundError("no UMIK-2")

    def cancelled(self) -> Exception:
        from minirew.errors import SessionCancelled

        return SessionCancelled("cancelled")

    def other(self) -> Exception:
        from minirew.errors import MinirewError

        return MinirewError("something else")


# ---------------------------------------------------------------------------------
# structured logging
# ---------------------------------------------------------------------------------


def attach_server_log() -> RecordHandler:
    handler = RecordHandler()
    logger = get_logger("server")
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    return handler


def detach_server_log(handler: RecordHandler) -> None:
    logger = get_logger("server")
    logger.removeHandler(handler)
    logger.setLevel(logging.NOTSET)
    handler.close()


class TestStructuredLogging:
    def test_one_line_per_api_request_with_the_useful_fields(self, client: TestClient) -> None:
        handler = attach_server_log()
        try:
            client.get("/api/health")
            client.get("/api/nope", headers=bearer())
        finally:
            detach_server_log(handler)
        lines = [record for record in handler.records if "-> " in record.getMessage()]
        assert len(lines) == 2
        first = lines[0].extra_fields  # type: ignore[attr-defined]
        assert first["method"] == "GET"
        assert first["path"] == "/api/health"
        assert first["status"] == 200
        assert first["duration_ms"] >= 0
        assert first["request_id"]
        assert lines[1].extra_fields["status"] == 404  # type: ignore[attr-defined]

    def test_health_polls_can_be_switched_off(self, api_root: Path, make_api_client: Any) -> None:
        quiet = make_api_client(api_root, settings={"log_requests": False})
        handler = attach_server_log()
        try:
            quiet.get("/api/health")
        finally:
            detach_server_log(handler)
        assert [record for record in handler.records if "-> " in record.getMessage()] == []


# ---------------------------------------------------------------------------------
# system routes, OpenAPI, and the settings policy
# ---------------------------------------------------------------------------------


class TestSystemRoutes:
    def test_index_points_at_the_docs(self, client: TestClient) -> None:
        payload = client.get("/").json()
        assert payload["docs"] == "/docs"
        assert payload["api"] == "minirew-api/1"

    def test_health_reports_the_live_shape(self, client: TestClient) -> None:
        payload = client.get("/api/health").json()
        assert payload["status"] == "ok"
        assert payload["auth"] is True
        assert payload["active_session"] is None
        assert payload["uptime_s"] >= 0

    def test_version_shares_the_vocabularies_a_client_switches_on(self, client: TestClient) -> None:
        payload = client.get("/api/version", headers=bearer()).json()
        assert payload["measurement_kinds"] == ["level", "sweep", "ir"]
        assert "session_cancelled" in payload["event_types"]
        assert "cancelled" in payload["session_statuses"]
        assert "plan" in payload["plan_artefact_kinds"]

    def test_devices_comes_from_the_injected_backend(self, client: TestClient) -> None:
        payload = client.get("/api/devices", headers=bearer()).json()
        assert payload["backend"] == "fake"
        names = {device["name"] for device in payload["devices"]}
        assert "UMIK-2 (fake)" in names
        assert any(device["umik"] == "umik2" for device in payload["devices"])

    def test_openapi_and_docs_are_served(self, client: TestClient) -> None:
        assert client.get("/docs").status_code == 200
        schema = client.get("/openapi.json").json()
        assert schema["info"]["title"] == "minirew control API"
        # the bearer scheme is advertised, so /docs' Authorize box works
        assert "HTTPBearer" in json.dumps(schema["components"]["securitySchemes"])
        for path in ("/api/sessions", "/api/profiles", "/api/optimize", "/api/plans/{plan_id}"):
            assert path in schema["paths"], path


class TestServerSettings:
    def test_precedence_is_argument_then_environment_then_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(ENV_API_TOKEN, "from-env")
        settings = ServerSettings.resolve(root=tmp_path, token="from-flag")
        assert settings.token == "from-flag"
        assert ServerSettings.resolve(root=tmp_path).token == "from-env"
        monkeypatch.delenv(ENV_API_TOKEN)
        from_file = ServerSettings.resolve(root=tmp_path, config=AppConfig())
        assert from_file.token is None
        assert from_file.bind == "127.0.0.1"
        assert from_file.port == 8080

    def test_directories_hang_off_the_run_root(self, tmp_path: Path) -> None:
        settings = ServerSettings.resolve(root=tmp_path / "srv")
        assert settings.runs_dir == tmp_path / "srv"
        assert settings.profiles_dir == tmp_path / "srv" / "profiles"
        assert settings.plans_dir == tmp_path / "srv" / "plans"
        settings.ensure_dirs()
        assert settings.profiles_dir.is_dir()

    def test_a_routable_bind_without_a_token_is_refused(self) -> None:
        with pytest.raises(ConfigError, match="without a bearer token"):
            ServerSettings(bind="0.0.0.0", port=9000, token=None).validate()
        # ...unless the operator says the network is trusted
        assert (
            ServerSettings(bind="0.0.0.0", port=9000, token=None, allow_unauthenticated=True)
            .validate()
            .port
            == 9000
        )
        # loopback without a token is the documented local default
        assert ServerSettings(bind="127.0.0.1", token=None).validate() is not None

    def test_a_bad_port_or_bind_is_a_config_error(self) -> None:
        with pytest.raises(ConfigError, match="port"):
            ServerSettings.resolve(root="runs", port="not-a-number")
        with pytest.raises(ConfigError, match="port"):
            ServerSettings(bind="127.0.0.1", port=70000).validate()

    def test_public_dict_never_leaks_the_token(self) -> None:
        payload = ServerSettings(token="secret").public_dict()
        assert payload["auth"] is True
        assert "secret" not in json.dumps(payload)

    def test_create_app_validates_and_creates_its_directories(self, tmp_path: Path) -> None:
        settings = ServerSettings.resolve(root=tmp_path / "fresh")
        app = create_app(settings)
        assert app.state.settings.runs_dir.is_dir()
        assert app.state.profiles.directory.is_dir()
        assert app.state.plans.plans_dir.is_dir()


def test_uvicorn_kwargs_keep_our_logging_and_the_dev_reload_target() -> None:
    from minirew.server.app import uvicorn_kwargs

    settings = ServerSettings(bind="127.0.0.1", port=8123)
    kwargs = uvicorn_kwargs(settings)
    assert kwargs == {"host": "127.0.0.1", "port": 8123, "log_config": None}
    dev = uvicorn_kwargs(settings, dev=True)
    assert dev["reload"] is True and dev["factory"] is True
