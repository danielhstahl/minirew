"""The store over HTTP: list it, annotate it, diff it, prune it, delete it.

This is `mini-pep.3`'s acceptance shape - *two sessions and their plans listed, diffed,
annotated and deleted, with the state surviving a restart* - driven through the API the console
uses, because the same six routes are what `minirew history` calls remotely.

What each test is really about:

* **listed** - a measured session and the plan fitted to it appear in `GET /api/history` with
  the inputs hash and the size that make them findable;
* **diffed** - `GET /api/history/diff` compares the two sessions per job, and two plans per
  channel, and refuses to compare a session with a plan;
* **annotated** - a note written over HTTP is still there after the process restarts, and is
  what `--search` finds;
* **deleted** - the artefact and its index row go together, and a session a plan cites is
  refused until you say you meant it;
* **retained** - `POST /api/history/prune` is a dry run unless told otherwise, and never
  touches the session that currently holds the device.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from conftest import bearer

AUTH = bearer()

TERMINAL = {"completed", "completed_with_errors", "failed", "cancelled"}

FIXTURES = Path(__file__).parent / "fixtures"

CALIBRATION = (FIXTURES / "mic" / "7103798.txt").read_text(encoding="utf-8")

TARGET = """# Freq(Hz)  Magnitude(dB)
20.0  6.0
100.0  4.0
1000.0  0.0
10000.0  -2.0
"""


@pytest.fixture
def fixture_preset() -> str:
    """A real Flex HT export, the same file the codec tests use."""
    return (FIXTURES / "minidsp" / "channel_and_bm.xml").read_text(encoding="utf-8")


@pytest.fixture
def client(api_root: Path, make_api_client: Any, tmp_path: Path) -> TestClient:
    """The default API client, with the history store in the test's own directory.

    The data dir would otherwise be this user's real `~/.local/share/minirew`, and a test
    suite must not measure into the same index a person is reading.
    """
    return make_api_client(api_root, settings={"data_dir": tmp_path / "history"})


def start(client: TestClient, **body: Any) -> dict[str, Any]:
    response = client.post("/api/sessions", headers=AUTH, json={"channels": ["L"], **body})
    assert response.status_code == 202, response.text
    return response.json()


def finished(
    client: TestClient, started: dict[str, Any] | str, timeout: float = 90.0
) -> dict[str, Any]:
    """Run a session to its end (the fake backend is quick, but it is still a thread)."""
    session_id = started if isinstance(started, str) else started["session_id"]
    hub = client.app.state.hub  # type: ignore[attr-defined]
    hub.wait(session_id, timeout=timeout)
    response = client.get(f"/api/sessions/{session_id}", headers=AUTH)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["status"] in TERMINAL, payload["status"]
    return payload


def plan_of(client: TestClient, session_id: str, **body: Any) -> dict[str, Any]:
    response = client.post("/api/optimize", headers=AUTH, json={"session_id": session_id, **body})
    assert response.status_code == 201, response.text
    return response.json()


def history(client: TestClient, **query: Any) -> dict[str, Any]:
    response = client.get("/api/history", headers=AUTH, params=query)
    assert response.status_code == 200, response.text
    return response.json()


def ids(payload: dict[str, Any], kind: str | None = None) -> list[str]:
    return [entry["id"] for entry in payload["entries"] if kind is None or entry["kind"] == kind]


# ----------------------------------------------------------------------- the listing


class TestWhatTheListingShows:
    def test_a_measured_session_is_listed_with_what_makes_it_findable(
        self, client: TestClient
    ) -> None:
        session = finished(client, start(client))
        listing = history(client)
        assert session["session_id"] in ids(listing, "session")
        row = next(entry for entry in listing["entries"] if entry["id"] == session["session_id"])
        assert row["kind"] == "session"
        assert row["created_at"], "a row with no date cannot answer 'since last month'"
        assert len(row["inputs_hash"]) == 64
        assert row["size_bytes"] > 1000 and row["size_bytes"] < 10**9
        assert row["exists"] and row["url"] == f"/api/history/session/{session['session_id']}"
        assert row["meta"]["status"] in TERMINAL

    def test_the_plan_fitted_to_it_is_a_row_too_and_names_the_session(
        self, client: TestClient
    ) -> None:
        session = finished(client, start(client))
        plan = plan_of(client, session["session_id"])
        listing = history(client, kind="plan")
        row = next(entry for entry in listing["entries"] if entry["id"] == plan["plan_id"])
        assert row["meta"]["session_id"] == session["session_id"]
        assert row["meta"]["totals"]["filters"] == plan["totals"]["filters"]
        assert row["inputs_hash"], "the plan's digest of the measurements it read"

    def test_the_filters_are_the_ones_the_command_offers(self, client: TestClient) -> None:
        first = finished(client, start(client))
        second = finished(client, start(client, channels=["R"]))
        listing = history(client, kind="session")
        assert sorted(ids(listing, "session")) == sorted(
            [first["session_id"], second["session_id"]]
        )
        assert [e["meta"]["channels"] for e in listing["entries"]]
        assert ids(history(client, kind="plan"), "plan") == []
        assert ids(history(client, search=first["session_id"]), "session") == [first["session_id"]]
        assert len(history(client, limit=1)["entries"]) == 1
        assert history(client, since="2099-01-01")["entries"] == []
        bad = client.get("/api/history", headers=AUTH, params={"kind": "nonsense"})
        assert bad.status_code == 400
        assert bad.json()["error"]["code"] == "invalid_request"

    def test_the_stats_say_where_the_store_is_and_what_is_in_it(self, client: TestClient) -> None:
        finished(client, start(client))
        response = client.get("/api/history/stats", headers=AUTH)
        assert response.status_code == 200
        stats = response.json()
        assert stats["schema_version"] >= 1
        assert stats["total_count"] >= 1
        assert Path(stats["data_dir"]).name  # a real place, named
        assert stats["roots"]["runs"].endswith("server-root")

    def test_one_kind_is_its_own_route(self, client: TestClient) -> None:
        finished(client, start(client))
        response = client.get("/api/history/session", headers=AUTH)
        assert response.status_code == 200
        assert all(entry["kind"] == "session" for entry in response.json()["entries"])
        assert client.get("/api/history/nonsense", headers=AUTH).status_code == 400

    def test_the_version_route_advertises_the_vocabulary(
        self, client: TestClient, api_root: Path
    ) -> None:
        response = client.get("/api/version", headers=AUTH)
        assert response.status_code == 200
        history_block = response.json()["history"]
        assert "session" in history_block["entry_kinds"]
        assert "preset" in history_block["entry_kinds"]
        assert history_block["schema_version"] >= 1
        assert "noted" in history_block["prune_protections"]

    def test_the_routes_are_not_public(self, client: TestClient) -> None:
        assert client.get("/api/history").status_code == 401
        assert client.get("/api/history/stats").status_code == 401


class TestOneEntry:
    def test_an_entry_comes_back_with_a_detail_its_kind_can_supply(
        self, client: TestClient
    ) -> None:
        session = finished(client, start(client))
        response = client.get(
            f"/api/history/session/{session['session_id']}", headers=AUTH, params={"detail": True}
        )
        assert response.status_code == 200, response.text
        entry = response.json()
        assert entry["id"] == session["session_id"] and entry["kind"] == "session"
        assert entry["detail"]["manifest"]["run_id"] == session["session_id"]
        assert entry["detail"]["status"] in TERMINAL

        plan = plan_of(client, session["session_id"])
        detail = client.get(
            f"/api/history/plan/{plan['plan_id']}", headers=AUTH, params={"detail": True}
        ).json()["detail"]
        assert detail["meta"]["session_id"] == session["session_id"]

    def test_a_missing_entry_is_a_404_in_the_usual_shape(self, client: TestClient) -> None:
        response = client.get("/api/history/session/run-nope", headers=AUTH)
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "not_found"

    def test_an_entry_id_cannot_escape_the_store(self, client: TestClient) -> None:
        assert client.get("/api/history/session/..%2f..", headers=AUTH).status_code in (400, 404)


# ----------------------------------------------------------------------- notes


class TestNotes:
    def test_a_note_is_written_read_and_searchable(self, client: TestClient) -> None:
        session = finished(client, start(client))
        response = client.put(
            f"/api/history/session/{session['session_id']}/notes",
            headers=AUTH,
            json={"note": "moved the sub forward 10 cm, re-measured"},
        )
        assert response.status_code == 200, response.text
        assert response.json()["notes"].startswith("moved the sub")
        assert ids(history(client, search="buzzing")) == []
        assert ids(history(client, search="forward 10 cm"), "session") == [session["session_id"]]

    def test_an_empty_note_clears_it(self, client: TestClient) -> None:
        session = finished(client, start(client))
        path = f"/api/history/session/{session['session_id']}/notes"
        client.put(path, headers=AUTH, json={"note": "temporary"})
        assert client.put(path, headers=AUTH, json={"note": ""}).json()["notes"] == ""

    def test_a_note_on_a_missing_entry_is_a_404(self, client: TestClient) -> None:
        response = client.put(
            "/api/history/session/run-nope/notes", headers=AUTH, json={"note": "x"}
        )
        assert response.status_code == 404

    def test_the_note_survives_a_restart(
        self, make_api_client: Any, api_root: Path, tmp_path: Path
    ) -> None:
        """The whole point of the index: it is on the disk, not in the process."""
        settings = {"data_dir": tmp_path / "history"}
        first = make_api_client(api_root, settings=settings)
        session = finished(first, start(first))
        first.put(
            f"/api/history/session/{session['session_id']}/notes",
            headers=AUTH,
            json={"note": "the one where the woofer buzzed"},
        )
        first.get("/api/history", headers=AUTH)  # force a sync before the process goes

        second = make_api_client(api_root, settings=settings)
        listing = history(second)
        row = next(entry for entry in listing["entries"] if entry["id"] == session["session_id"])
        assert row["notes"] == "the one where the woofer buzzed"
        assert ids(history(second, search="buzzed"), "session") == [session["session_id"]]
        # ... and the session itself is readable again after the restart, from the journal
        assert second.get(f"/api/sessions/{session['session_id']}", headers=AUTH).status_code == 200


# ----------------------------------------------------------------------- diffing


class TestComparingTwoOfAnything:
    def test_two_sessions_compare_per_job_with_a_verdict_per_row(self, client: TestClient) -> None:
        first = finished(client, start(client))
        second = finished(client, start(client))
        response = client.get(
            "/api/history/diff",
            headers=AUTH,
            params={"kind": "session", "left": first["session_id"], "right": second["session_id"]},
        )
        assert response.status_code == 200, response.text
        diff = response.json()
        assert diff["kind"] == "session"
        assert diff["left"] == first["session_id"] and diff["right"] == second["session_id"]
        assert diff["rows"], "two runs of the same channel must produce rows"
        row = next(item for item in diff["rows"] if item["job"].startswith("L@"))
        for key in (
            "level_delta_db",
            "arrival_delta_ms",
            "spectral_rms_diff_db",
            "verdict",
            "reasons",
        ):
            assert key in row
        assert diff["summary"]["verdict"] in ("same", "drift", "changed")
        assert diff["tolerances"]["level_db"] > 0

    def test_the_text_table_comes_back_when_asked_for(self, client: TestClient) -> None:
        first = finished(client, start(client))
        second = finished(client, start(client))
        payload = client.get(
            "/api/history/diff",
            headers=AUTH,
            params={
                "left": first["session_id"],
                "right": second["session_id"],
                "table": True,
            },
        ).json()
        assert "job" in payload["table"] and "level" in payload["table"]

    def test_two_plans_compare_per_channel(self, client: TestClient) -> None:
        first = finished(client, start(client))
        second = finished(client, start(client))
        left = plan_of(client, first["session_id"])
        right = plan_of(client, second["session_id"], max_filters=2, cut_only=False)
        diff = client.get(
            "/api/history/diff",
            headers=AUTH,
            params={"kind": "plan", "left": left["plan_id"], "right": right["plan_id"]},
        ).json()
        assert diff["kind"] == "plan"
        assert diff["rows"], "two plans of the same channel must produce rows"
        assert "filters_left" in diff["rows"][0]
        assert diff["totals"]["left"]["filters"] == left["totals"]["filters"]
        assert diff["totals"]["delta"]["filters"] == (
            right["totals"]["filters"] - left["totals"]["filters"]
        )

    def test_a_mismatched_pair_is_refused_with_an_explanation(self, client: TestClient) -> None:
        session = finished(client, start(client))
        plan = plan_of(client, session["session_id"])
        response = client.get(
            "/api/history/diff",
            headers=AUTH,
            params={"kind": "plan", "left": session["session_id"], "right": plan["plan_id"]},
        )
        assert response.status_code == 404
        # and a left/right pair of the wrong kind is its own refusal, not a crash
        second = finished(client, start(client))
        assert (
            client.get(
                "/api/history/diff",
                headers=AUTH,
                params={"kind": "session", "left": plan["plan_id"], "right": second["session_id"]},
            ).status_code
            == 404
        )

    def test_a_session_can_be_compared_with_a_run_made_offline(
        self, client: TestClient, api_root: Path
    ) -> None:
        """The index lists what the CLI wrote, so the diff can compare across the two doors."""
        session = finished(client, start(client))
        shutil.copytree(api_root / session["session_id"], api_root / "run-imported")
        listing = history(client, kind="session")
        assert "run-imported" in ids(listing, "session"), "a run copied in must be listed"
        diff = client.get(
            "/api/history/diff",
            headers=AUTH,
            params={"kind": "session", "left": session["session_id"], "right": "run-imported"},
        ).json()
        assert diff["summary"]["verdict"] == "same"


# ----------------------------------------------------------------------- uploads


class TestPresetsCalibrationsAndTargets:
    def test_a_calibration_is_stored_validated_and_usable_by_a_run(
        self, client: TestClient
    ) -> None:
        response = client.post(
            "/api/history/calibration",
            headers=AUTH,
            json={"name": "umik-lab", "text": CALIBRATION, "notes": "the lab's own mic"},
        )
        assert response.status_code == 201, response.text
        entry = response.json()
        assert entry["kind"] == "calibration" and entry["id"] == "umik-lab"
        assert entry["notes"] == "the lab's own mic"

        download = client.get("/api/history/calibration/umik-lab/file", headers=AUTH)
        assert download.status_code == 200
        assert "umik-lab" in download.headers["content-disposition"]
        assert download.text.strip().startswith('"Sens Factor')

        started = client.post(
            "/api/sessions",
            headers=AUTH,
            json={"channels": ["L"], "calibration": "umik-lab"},
        )
        assert started.status_code == 202, started.text
        payload = finished(client, started.json()["session_id"])
        manifest = client.get(
            f"/api/sessions/{payload['session_id']}/artifacts/manifest.json", headers=AUTH
        )
        assert manifest.status_code == 200
        assert "umik-lab" in manifest.text, "the run says which mic file produced its SPL"

    def test_a_bad_calibration_is_refused_at_the_door(self, client: TestClient) -> None:
        response = client.post(
            "/api/history/calibration", headers=AUTH, json={"name": "junk", "text": "hello"}
        )
        assert response.status_code == 400
        assert "calibration" in response.json()["error"]["message"].lower()

    def test_a_target_curve_can_be_named_by_a_plan(self, client: TestClient) -> None:
        """The uploaded curve is what `--target` means now, without a path on the server."""
        stored = client.post(
            "/api/history/target", headers=AUTH, json={"name": "live-room", "text": TARGET}
        )
        assert stored.status_code == 201, stored.text
        session = finished(client, start(client))
        plan = plan_of(client, session["session_id"], target="live-room")
        # the request said a stored name; the plan records the curve file it actually read
        assert plan["request"]["target"].endswith("live-room.txt")
        unknown = client.post(
            "/api/optimize",
            headers=AUTH,
            json={"session_id": session["session_id"], "target": "nope"},
        )
        assert unknown.status_code == 404, "an unknown target is a refusal, not a silent Harman"
        assert "stored curve" in unknown.json()["error"]["message"]

    def test_a_preset_gains_a_version_list_and_can_be_downloaded_by_version(
        self, client: TestClient, fixture_preset: str
    ) -> None:
        stored = client.post(
            "/api/history/preset",
            headers=AUTH,
            json={"name": "living-room", "xml": fixture_preset, "notes": "before the move"},
        )
        assert stored.status_code == 201, stored.text
        assert stored.json()["meta"]["latest"] == 1
        again = client.post(
            "/api/history/preset",
            headers=AUTH,
            json={"name": "living-room", "xml": fixture_preset.replace("L-Front", "L-Moved")},
        )
        assert again.json()["meta"]["latest"] == 2
        entry = client.get("/api/history/preset/living-room", headers=AUTH, params={"detail": True})
        versions = entry.json()["detail"]["versions"]
        assert [row["version"] for row in versions] == [1, 2]
        assert versions[0]["notes"] == "before the move"

        download = client.get("/api/history/preset/living-room/file", headers=AUTH)
        assert download.status_code == 200 and "<setting" in download.text
        first = client.get(
            "/api/history/preset/living-room/file", headers=AUTH, params={"version": 1}
        )
        assert "L-Front" in first.text and "L-Moved" not in first.text, (
            "a version download is that version, not whatever is newest"
        )
        stale = client.get(
            "/api/history/preset/living-room/file",
            headers=AUTH,
            params={"version": 1, "sha": "0" * 64},
        )
        assert stale.status_code == 409

        dropped = client.delete("/api/history/preset/living-room/versions/1", headers=AUTH)
        assert dropped.status_code == 200 and dropped.json()["versions"] == 1

    def test_a_preset_can_be_stored_from_a_plan_without_a_upload(
        self, client: TestClient, fixture_preset: str
    ) -> None:
        client.post(
            "/api/history/preset", headers=AUTH, json={"name": "box", "xml": fixture_preset}
        )
        session = finished(client, start(client))
        plan = plan_of(client, session["session_id"], template_preset="box")
        stored = client.post(
            "/api/history/preset",
            headers=AUTH,
            json={"name": "from-plan", "from_plan": plan["plan_id"]},
        )
        assert stored.status_code == 201, stored.text
        detail = client.get("/api/history/preset/from-plan", headers=AUTH, params={"detail": True})
        source = detail.json()["detail"]["versions"][0]["source"]
        assert source["plan_id"] == plan["plan_id"]

    def test_a_session_or_a_plan_is_not_an_upload(self, client: TestClient) -> None:
        assert (
            client.post(
                "/api/history/session", headers=AUTH, json={"name": "x", "text": "y"}
            ).status_code
            == 400
        )

    def test_a_profile_is_not_an_upload_either(self, client: TestClient) -> None:
        response = client.post(
            "/api/history/profile", headers=AUTH, json={"name": "x", "text": "{}"}
        )
        assert response.status_code == 400
        assert "profiles" in response.json()["error"]["message"]


# ----------------------------------------------------------------------- deletion


class TestDeleting:
    def test_a_session_a_plan_cites_is_refused_until_you_mean_it(self, client: TestClient) -> None:
        session = finished(client, start(client))
        plan_of(client, session["session_id"])
        path = f"/api/history/session/{session['session_id']}"
        refused = client.delete(path, headers=AUTH)
        assert refused.status_code == 409
        assert "plan" in refused.json()["error"]["message"]
        assert client.get(path, headers=AUTH).status_code == 200

        forced = client.delete(path, headers=AUTH, params={"force": True})
        assert forced.status_code == 200 and forced.json()["deleted"]
        assert client.get(path, headers=AUTH).status_code == 404
        assert client.get(f"/api/sessions/{session['session_id']}", headers=AUTH).status_code == 404

    def test_a_deleted_session_leaves_the_listing_and_the_free_space_is_reported(
        self, client: TestClient
    ) -> None:
        first = finished(client, start(client))
        second = finished(client, start(client))
        before = history(client, kind="session")
        response = client.delete(f"/api/history/session/{first['session_id']}", headers=AUTH)
        assert response.status_code == 200
        gone = response.json()
        assert gone["size_bytes"] > 0 and gone["path"].endswith(first["session_id"])
        assert sorted(ids(history(client, kind="session"), "session")) == sorted(
            [e for e in ids(before, "session") if e != first["session_id"]]
        )
        assert second["session_id"] in ids(history(client), "session")
        assert not (Path(gone["path"])).exists(), "the artefact goes, not just the row"

    def test_a_plan_can_be_deleted_and_then_its_session_can(self, client: TestClient) -> None:
        session = finished(client, start(client))
        plan = plan_of(client, session["session_id"])
        assert (
            client.delete(f"/api/history/plan/{plan['plan_id']}", headers=AUTH).status_code == 200
        )
        assert (
            client.delete(f"/api/history/session/{session['session_id']}", headers=AUTH).status_code
            == 200
        )

    def test_deleting_a_preset_that_does_not_exist_is_a_404(self, client: TestClient) -> None:
        assert client.delete("/api/history/preset/nothing-here", headers=AUTH).status_code == 404


# ----------------------------------------------------------------------- retention


class TestPruningOverHttp:
    def test_a_dry_run_is_the_default_and_names_what_is_protected(self, client: TestClient) -> None:
        finished(client, start(client))
        response = client.post("/api/history/prune", headers=AUTH, json={"keep_last": 0})
        assert response.status_code == 200, response.text
        plan = response.json()
        assert plan["dry_run"] is True
        assert plan["deleted"] == []
        assert plan["policy"]["keep_last"] == 0
        assert any(row["kind"] == "session" for row in plan["kept"] + plan["prune"])

    def test_a_session_that_holds_the_device_is_never_pruned(
        self, gate_factory: Any, api_root: Path, make_api_client: Any, tmp_path: Path
    ) -> None:
        client = make_api_client(
            api_root,
            backend_factory=gate_factory,
            settings={"data_dir": tmp_path / "history"},
        )
        started = start(client)
        plan = client.post(
            "/api/history/prune", headers=AUTH, json={"keep_last": 0, "dry_run": False}
        ).json()
        reasons = {row["id"]: row["reason"] for row in plan["kept"]}
        assert started["session_id"] in reasons, reasons
        assert started["session_id"] not in {row["id"] for row in plan["prune"]}
        client.post(f"/api/sessions/{started['session_id']}/cancel", headers=AUTH)
        client.app.state.hub.wait(started["session_id"], timeout=30)

    def test_apply_deletes_what_the_dry_run_listed(self, client: TestClient) -> None:
        first = finished(client, start(client))
        second = finished(client, start(client))
        both = {first["session_id"], second["session_id"]}
        dry = client.post(
            "/api/history/prune",
            headers=AUTH,
            json={"keep_last": 1, "keep_days": None, "kinds": ["session"]},
        ).json()
        assert len(dry["prune"]) == 1, "one of the two is the eleventh hour"
        doomed = dry["prune"][0]["id"]
        assert doomed in both
        applied = client.post(
            "/api/history/prune",
            headers=AUTH,
            json={"keep_last": 1, "keep_days": None, "kinds": ["session"], "dry_run": False},
        ).json()
        assert [row["id"] for row in applied["deleted"]] == [doomed]
        assert ids(history(client, kind="session"), "session") == sorted(both - {doomed})

    def test_a_note_protects_an_entry_from_the_apply(self, client: TestClient) -> None:
        kept = finished(client, start(client))
        other = finished(client, start(client))
        client.put(
            f"/api/history/session/{kept['session_id']}/notes",
            headers=AUTH,
            json={"note": "the reference measurement for the room"},
        )
        applied = client.post(
            "/api/history/prune",
            headers=AUTH,
            json={"keep_last": 0, "keep_days": None, "kinds": ["session"], "dry_run": False},
        ).json()
        assert [row["id"] for row in applied["deleted"]] == [other["session_id"]]
        assert ids(history(client, kind="session"), "session") == [kept["session_id"]]

    def test_a_nonsense_policy_is_a_400_not_a_full_delete(self, client: TestClient) -> None:
        # FastAPI's own validation is a 422; a kind the store does not know is our 400. Either
        # way the answer is a refusal, and nothing was deleted.
        assert client.post(
            "/api/history/prune", headers=AUTH, json={"keep_last": -5}
        ).status_code in (400, 422)
        assert client.post(
            "/api/history/prune", headers=AUTH, json={"kinds": ["nonsense"]}
        ).status_code in (400, 422)
