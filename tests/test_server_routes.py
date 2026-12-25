"""The route surface the ticket promises: devices, profiles, OpenAPI, and ``minirew serve``.

Companion to ``test_server_api.py`` (auth, envelope, logging, system routes) and
``test_server_sessions.py`` (the measurement lifecycle). What lives here is the part a web
front end reads before it can start a measurement:

* ``GET /api/devices`` - what hardware is there and who is holding it, *without* taking it;
* ``GET/POST/DELETE /api/profiles`` - the rig definitions, including the ticket's "no
  channels means the reference rig's" default;
* the OpenAPI document, because the front end is written against it and a route that is
  missing from it is a route that does not exist for whoever writes the next screen;
* the CLI's ``serve`` options, including ``--print-config`` (a deployment smoke test that
  must not bind a socket) and the refusal to serve a routable address without a token.

Everything runs in-process against :class:`~minirew.audio_io.FakeBackend`.
"""

from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from conftest import bearer, wait_until
from minirew.server.quality import qc_summary

AUTH = bearer()


def run_cli(*argv: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "minirew.cli", *argv],
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
        check=False,
    )


def body(response: Any) -> dict[str, Any]:
    return json.loads(response.stdout) if response.stdout.strip() else {}


# ---------------------------------------------------------------------------------
# GET /api/devices
# ---------------------------------------------------------------------------------


class TestDevices:
    def test_the_fake_world_reports_both_devices(self, client: TestClient) -> None:
        payload = client.get("/api/devices", headers=AUTH).json()
        assert payload["backend"] == "fake"
        by_name = {device["name"]: device for device in payload["devices"]}
        assert set(by_name) == {"Flex HT (fake)", "UMIK-2 (fake)"}
        assert (
            by_name["UMIK-2 (fake)"]["inputs"] == 1 and by_name["UMIK-2 (fake)"]["umik"] == "umik2"
        )
        assert by_name["Flex HT (fake)"]["outputs"] >= 4
        assert payload["count"] == 2

    def test_reading_the_devices_never_takes_the_device(
        self, api_root: Any, gate: Any, gate_factory: Any, make_api_client: Any
    ) -> None:
        """The front end polls this while a run is going; polling must not lock anyone out."""
        client = make_api_client(api_root, backend_factory=gate_factory)
        started = client.post(
            "/api/sessions",
            headers=AUTH,
            json={"run_id": "in-flight", "channels": ["L"], "positions": ["mlp"]},
        )
        session_id = started.json()["session_id"]
        assert wait_until(lambda: client.get("/api/health").json()["active_session"] == session_id)
        # The probe builds its own backend and closes it, so it must not disturb the one the
        # run is sitting on - which is what this checks, by name rather than by ``state``.
        assert wait_until(lambda: gate_factory.state["last"] is not None)
        held = gate_factory.state["last"]
        for _ in range(3):
            assert client.get("/api/devices", headers=AUTH).status_code == 200
        assert client.get("/api/health").json()["active_session"] == session_id
        assert len(held.entered) <= 1, "probing disturbed the run in flight"
        gate.set()
        client.app.state.hub.wait(session_id, timeout=60.0)  # type: ignore[attr-defined]
        assert client.get("/api/health").json()["active_session"] is None
        # and a second session is accepted the moment the first lets go
        again = client.post(
            "/api/sessions",
            headers=AUTH,
            json={"run_id": "second", "channels": ["R"], "positions": ["mlp"]},
        )
        assert again.status_code == 202
        gate.set()
        client.app.state.hub.wait("second", timeout=60.0)  # type: ignore[attr-defined]

    def test_the_backend_name_comes_from_the_settings(self, api_root: Any) -> None:
        """So an operator reading /api/devices knows which world those names came from."""
        from minirew.server import ServerSettings, create_app

        client = TestClient(create_app(ServerSettings.resolve(root=api_root, token="secret")))
        assert client.get("/api/devices", headers=bearer("secret")).json()["backend"] == "fake"


# ---------------------------------------------------------------------------------
# /api/profiles
# ---------------------------------------------------------------------------------


class TestProfiles:
    def test_the_builtin_profile_is_listed_without_anything_on_disk(
        self, client: TestClient
    ) -> None:
        payload = client.get("/api/profiles", headers=AUTH).json()
        assert payload["default"] == "default"
        assert [row["name"] for row in payload["profiles"]] == ["default"]
        assert payload["profiles"][0]["builtin"] is True

    def test_a_profile_post_stores_the_document_and_lists_it(self, client: TestClient) -> None:
        response = client.post(
            "/api/profiles",
            headers=AUTH,
            json={"name": "home", "rig": {"channels": ["L", "R"], "positions": ["mlp"]}},
        )
        assert response.status_code == 201, response.text
        assert response.json()["name"] == "home"
        listing = client.get("/api/profiles", headers=AUTH).json()
        assert {row["name"] for row in listing["profiles"]} == {"default", "home"}
        assert listing["count"] == 2

        fetched = client.get("/api/profiles/home", headers=AUTH)
        assert fetched.status_code == 200
        assert fetched.json()["summary"]["channels"] == ["L", "R"]

        assert client.delete("/api/profiles/home", headers=AUTH).json() == {"deleted": "home"}
        assert client.get("/api/profiles/home", headers=AUTH).status_code == 404

    def test_a_profile_can_be_posted_as_a_bare_rig_document(self, client: TestClient) -> None:
        response = client.post(
            "/api/profiles",
            headers=AUTH,
            json={"name": "bare", "channels": ["L", "R"], "positions": ["mlp"]},
        )
        assert response.status_code == 201, response.text
        assert client.get("/api/profiles/bare", headers=AUTH).json()["summary"]["channels"] == [
            "L",
            "R",
        ]

    def test_a_name_with_no_channels_gets_the_reference_rigs_ones(self, client: TestClient) -> None:
        """ "Start from the reference rig" is a name and nothing else."""
        reference = client.app.state.profiles.default_rig  # type: ignore[attr-defined]
        response = client.post("/api/profiles", headers=AUTH, json={"name": "from-reference"})
        assert response.status_code == 201, response.text
        summary = client.get("/api/profiles/from-reference", headers=AUTH).json()["summary"]
        assert summary["channels"] == [channel.name for channel in reference.channels]
        assert summary["positions"] == list(reference.position_names)

    def test_replace_false_makes_an_existing_profile_a_conflict(self, client: TestClient) -> None:
        document = {"name": "dup", "rig": {"channels": ["L"], "positions": ["mlp"]}}
        assert client.post("/api/profiles", headers=AUTH, json=document).status_code == 201
        again = client.post("/api/profiles", headers=AUTH, json=document)
        assert again.status_code == 201, "replacing is the default; a profile is editable"
        strict = client.post("/api/profiles", headers=AUTH, json={**document, "replace": False})
        assert strict.status_code == 409
        assert strict.json()["error"]["code"] == "profile_exists"

    def test_a_profile_without_a_name_is_a_400_not_an_anonymous_profile(
        self, client: TestClient
    ) -> None:
        response = client.post("/api/profiles", headers=AUTH, json={})
        assert response.status_code == 400
        envelope = response.json()["error"]
        assert envelope["code"] == "invalid_request"
        assert "name" in envelope["message"]

    def test_a_profile_is_usable_as_a_session_immediately(self, client: TestClient) -> None:
        client.post(
            "/api/profiles",
            headers=AUTH,
            json={"name": "measure-me", "rig": {"channels": ["L"], "positions": ["mlp"]}},
        )
        response = client.post(
            "/api/sessions",
            headers=AUTH,
            json={"run_id": "from-profile", "profile": "measure-me"},
        )
        assert response.status_code == 202, response.text
        assert response.json()["profile"] == "measure-me"
        client.app.state.hub.wait("from-profile", timeout=60.0)  # type: ignore[attr-defined]
        detail = client.get("/api/sessions/from-profile", headers=AUTH).json()
        assert detail["status"] == "completed"
        assert [job["id"] for job in detail["jobs"]] == ["L@mlp"]


# ---------------------------------------------------------------------------------
# the OpenAPI document the front end is written against
# ---------------------------------------------------------------------------------


class TestOpenApi:
    def test_every_route_the_ticket_promises_is_in_the_document(self, client: TestClient) -> None:
        spec = client.get("/openapi.json").json()
        paths = spec["paths"]
        for path, verbs in {
            "/api/health": ["get"],
            "/api/version": ["get"],
            "/api/devices": ["get"],
            "/api/profiles": ["get", "post"],
            "/api/profiles/{name}": ["get", "delete"],
            "/api/sessions": ["get", "post"],
            "/api/sessions/{session_id}": ["get"],
            "/api/sessions/{session_id}/cancel": ["post"],
            "/api/sessions/{session_id}/events": ["get"],
            "/api/sessions/{session_id}/artifacts": ["get"],
            "/api/sessions/{session_id}/artifacts/{path}": ["get"],
            "/api/optimize": ["post"],
            "/api/plans": ["get"],
            "/api/plans/{plan_id}": ["get"],
            "/api/plans/{plan_id}/artifacts": ["get"],
            "/api/plans/{plan_id}/artifacts/{kind}": ["get"],
            "/api/plans/{plan_id}/files/{path}": ["get"],
            "/api/plans/{plan_id}/verify": ["post"],
            "/api/plans/{plan_id}/verification": ["get"],
        }.items():
            assert path in paths, f"{path} is missing from the OpenAPI document"
            for verb in verbs:
                assert verb in paths[path], f"{path} has no {verb.upper()}"

    def test_the_document_describes_the_token_and_the_tags(self, client: TestClient) -> None:
        spec = client.get("/openapi.json").json()
        schemes = spec["components"]["securitySchemes"]
        scheme = next(iter(schemes.values()))
        assert scheme["type"] == "http" and scheme["scheme"] == "bearer"
        tags = {tag["name"] for tag in spec.get("tags", [])}
        assert {"system", "profiles", "sessions", "optimizer", "ui"} <= tags
        # Every route says whether it needs the token, and the unauthenticated set is
        # exactly the things that are not secrets: the index, the healthcheck and the
        # console itself (its own calls still carry the token - mini-pep.2).
        unauthenticated = {"/", "/api/health", "/ui", "/ui/{asset}"}
        for path, operations in spec["paths"].items():
            for verb, operation in operations.items():
                security = operation.get("security") or spec.get("security")
                if path in unauthenticated:
                    continue
                assert security, f"{verb.upper()} {path} is documented as unauthenticated"
        assert unauthenticated <= set(spec["paths"]), "a public route vanished from the document"

    def test_the_error_envelope_is_a_documented_schema(self, client: TestClient) -> None:
        spec = client.get("/openapi.json").json()
        schemas = spec["components"]["schemas"]
        assert "ErrorModel" in schemas and "ErrorBody" in schemas
        assert set(schemas["ErrorBody"]["required"]) >= {"code", "message", "status"}
        documented = spec["paths"]["/api/sessions/{session_id}"]["get"]["responses"]
        assert {"400", "401", "404", "409"} <= set(documented)
        example = documented["409"]["content"]["application/json"]["example"]
        assert example["error"]["code"] == "device_busy"
        assert spec["components"]["securitySchemes"], "the token must be in the document"

    def test_the_docs_are_up_without_a_token(self, client: TestClient) -> None:
        """Documentation is not a secret; the data behind it is."""
        assert client.get("/docs").status_code == 200
        assert client.get("/openapi.json").status_code == 200
        assert client.get("/api/sessions").status_code == 401


# ---------------------------------------------------------------------------------
# POST /api/optimize and the plans it writes
# ---------------------------------------------------------------------------------


def measure(client: TestClient, run_id: str) -> dict[str, Any]:
    """A finished three-channel session: enough for a plan (a sub and two satellites)."""
    started = client.post(
        "/api/sessions",
        headers=AUTH,
        json={"run_id": run_id, "channels": ["L", "R", "SubFront"], "positions": ["mlp"]},
    )
    assert started.status_code == 202, started.text
    client.app.state.hub.wait(run_id, timeout=120.0)  # type: ignore[attr-defined]
    detail = client.get(f"/api/sessions/{run_id}", headers=AUTH).json()
    assert detail["status"] == "completed", detail
    return detail


class TestQualityChecks:
    """``GET /api/quality-checks``: the QC gate for a run nobody is watching any more.

    The session resource already carries ``qc``, but it lives in the hub's memory; a script
    that wants to gate on a run from an hour ago - or a CI job - asks this route, which reads
    the run directory.  The point of the test is that the two answers agree, because they come
    from the same :func:`~minirew.server.quality.qc_rows_for`.
    """

    def test_a_finished_session_answers_with_the_table_and_the_gate(
        self, client: TestClient
    ) -> None:
        detail = measure(client, "qc-checks")
        response = client.get(
            "/api/quality-checks", params={"session_id": "qc-checks"}, headers=AUTH
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["session_id"] == "qc-checks"
        assert body["count"] == len(detail["jobs"])
        assert {row["channel"] for row in body["checks"]} == {"L", "R", "SubFront"}
        # The gate is the summary of these rows, not a second opinion.
        assert body["ok"] is qc_summary(body["checks"])["ok"]
        assert body["counts"]
        assert [row["verdict"] for row in body["checks"]] == [
            row["verdict"] for row in detail["qc"]
        ]

    def test_the_run_directory_holds_the_same_table_the_route_returned(
        self, client: TestClient, api_root: Path
    ) -> None:
        measure(client, "qc-journal")
        body = client.get(
            "/api/quality-checks", params={"session_id": "qc-journal"}, headers=AUTH
        ).json()
        stored = json.loads((api_root / "qc-journal" / "verdicts.json").read_text(encoding="utf-8"))
        assert stored["run_id"] == "qc-journal"
        assert stored["ok"] is body["ok"]
        assert [row["verdict"] for row in stored["checks"]] == [
            row["verdict"] for row in body["checks"]
        ]

    def test_a_session_has_to_be_named(self, client: TestClient) -> None:
        assert client.get("/api/quality-checks", headers=AUTH).status_code == 422

    def test_a_session_that_does_not_exist_is_a_404(self, client: TestClient) -> None:
        response = client.get("/api/quality-checks", params={"session_id": "ghost"}, headers=AUTH)
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "not_found"

    def test_it_needs_the_token_like_every_other_read(self, client: TestClient) -> None:
        response = client.get("/api/quality-checks", params={"session_id": "x"})
        assert response.status_code == 401


class TestPlans:
    def test_a_measured_session_plans_and_the_artefacts_come_back(self, client: TestClient) -> None:
        measure(client, "to-plan")
        response = client.post(
            "/api/optimize", headers=AUTH, json={"session_id": "to-plan", "plots": False}
        )
        assert response.status_code == 201, response.text
        body = response.json()
        assert body["session_id"] == "to-plan"
        plan_id = body["plan_id"]
        assert {"plan", "report", "html"} <= {row["kind"] for row in body["artifacts"]}
        assert body["channels"], "the plan named no channels"

        # the same plan through the read-back routes
        assert plan_id in [
            row["plan_id"] for row in client.get("/api/plans", headers=AUTH).json()["plans"]
        ]
        stored = client.get(f"/api/plans/{plan_id}", headers=AUTH)
        assert stored.status_code == 200
        assert {
            row["kind"]
            for row in client.get(f"/api/plans/{plan_id}/artifacts", headers=AUTH).json()[
                "artifacts"
            ]
        } >= {"plan", "report"}

        document = client.get(f"/api/plans/{plan_id}/files/plan.json", headers=AUTH)
        assert document.status_code == 200
        assert json.loads(document.text)["channels"], "plan.json carries no channels"
        by_kind = client.get(f"/api/plans/{plan_id}/artifacts/plan", headers=AUTH)
        assert by_kind.status_code == 200
        assert by_kind.json() == json.loads(document.text), "kind and path must be the same file"

    def test_planning_needs_a_session_that_exists(self, client: TestClient) -> None:
        response = client.post("/api/optimize", headers=AUTH, json={"session_id": "never-ran"})
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "not_found"

    def test_a_plan_id_is_yours_once_and_a_second_one_is_a_conflict(
        self, client: TestClient
    ) -> None:
        measure(client, "named-plan")
        first = client.post(
            "/api/optimize",
            headers=AUTH,
            json={"session_id": "named-plan", "plan_id": "my-plan", "plots": False},
        )
        assert first.status_code == 201, first.text
        again = client.post(
            "/api/optimize",
            headers=AUTH,
            json={"session_id": "named-plan", "plan_id": "my-plan", "plots": False},
        )
        assert again.status_code == 409
        assert again.json()["error"]["code"] in {"plan_exists", "conflict"}

    def test_an_unknown_plan_is_404_on_every_route(self, client: TestClient) -> None:
        for path in ("/api/plans/nope", "/api/plans/nope/artifacts", "/api/plans/nope/files/x"):
            assert client.get(path, headers=AUTH).status_code == 404, path


# ---------------------------------------------------------------------------------
# minirew serve
# ---------------------------------------------------------------------------------


class TestServeCommand:
    def test_print_config_reports_the_resolution_without_binding(self, tmp_path: Any) -> None:
        import os

        env = {
            **os.environ,
            "MINIREW_API_TOKEN": "envtok",
            "MINIREW_API_PORT": "9",
            "MINIREW_API_ROOT": str(tmp_path),
        }
        result = run_cli("serve", "--print-config", env=env)
        assert result.returncode == 0, result.stderr
        payload = body(result)
        assert payload["port"] == 9, "the flag/env precedence is what the banner will say"
        assert payload["auth"] is True
        assert payload["root"] == str(tmp_path)
        assert payload["ui"] is True and payload["ui_url"] == "/ui"
        assert "token" not in payload, "the secret is never part of the published settings"

    def test_the_console_can_be_left_off_from_the_command_line(self, tmp_path: Any) -> None:
        """`--no-ui` is the answer to "I only want the API on this box"."""
        result = run_cli("serve", "--no-ui", "--print-config", "--root", str(tmp_path))
        assert result.returncode == 0, result.stderr
        payload = body(result)
        assert payload["ui"] is False and payload["ui_url"] is None

    def test_the_banner_points_at_the_console_too(self) -> None:
        from minirew.server import ServerSettings
        from minirew.server.app import banner_text

        lines = io.StringIO()
        banner_text(ServerSettings.resolve(root="runs", token="t"), stream=lines)
        text = lines.getvalue()
        assert "console at /ui" in text
        assert "docs at /docs" in text

        quiet = io.StringIO()
        banner_text(ServerSettings.resolve(root="runs", token="t", ui=False), stream=quiet)
        assert "API only" in quiet.getvalue()

    def test_a_routable_bind_without_a_token_is_refused(self) -> None:
        import os

        env = {key: value for key, value in os.environ.items() if key != "MINIREW_API_TOKEN"}
        result = run_cli("serve", "--bind", "0.0.0.0", "--print-config", env=env)
        assert result.returncode != 0
        combined = result.stdout + result.stderr
        assert "token" in combined.lower(), combined

    def test_a_flag_beats_the_environment_because_someone_typed_it(self, tmp_path: Any) -> None:
        import os

        env = {**os.environ, "MINIREW_API_PORT": "5000", "MINIREW_API_ROOT": str(tmp_path)}
        result = run_cli("serve", "--port", "9", "--token", "flagtok", "--print-config", env=env)
        assert result.returncode == 0, result.stderr
        payload = body(result)
        assert payload["port"] == 9, "a typed flag beats the environment"
        assert payload["auth"] is True

    def test_serving_a_directory_that_does_not_exist_makes_it(self, tmp_path: Any) -> None:
        """Settings own the directory creation: uvicorn's lifespan runs after the bind."""
        from minirew.server import ServerSettings

        root = tmp_path / "fresh"
        settings = ServerSettings.resolve(root=root, token="t")
        settings.validate()
        assert not root.exists()
        settings.ensure_dirs()
        assert settings.runs_dir.is_dir() and settings.profiles_dir.is_dir()
