"""The optimiser over HTTP: editable constraints, content-addressed artefacts, verification.

``mini-pep.3`` is the ticket that puts the optimiser behind the console, and the three things
it adds to the API each get their own test class here:

**Constraints** (``filter count / cut-only / frequency range``) are request fields that fold
into the same ``[optimizer]`` model the CLI reads, so there is one validator for both doors -
and the resolved values come back on the plan, because a screen that shows what the operator
*asked for* rather than what the fitter *used* is a screen that lies.

**Content-addressed artefacts**: every artefact row carries the SHA-256 of the bytes behind
it, the download filename repeats the first twelve hex of it, and ``?sha=`` is how a client
says what it already has.  The reason is specific to this artefact set: the Flex HT preset is
a file people *flash*, and a browser handing over a cached preset after the plan moved
underneath it is how you end up playing last week's EQ.

**Verification**: the plan is a prediction, and the only honest way to finish the loop is to
re-measure and compare.  ``POST /api/plans/{id}/verify`` reads the new session with no
filters fitted, so the comparison is measured-vs-predicted against one target, and writes the
answer into the plan directory as evidence.

The Flex HT XML test is the acceptance criterion in ``mini-pep.3``: the downloaded preset is
handed to the same reader ``minirew xml inspect`` uses, so "downloads work" means "downloads
load", not "downloads are bytes".
"""

from __future__ import annotations

import hashlib
import json
import xml.etree.ElementTree as ElementTree
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from conftest import API_TOKEN, bearer

AUTH = bearer()
REPO = Path(__file__).resolve().parent.parent
TEMPLATE_PATH = REPO / "tests" / "fixtures" / "minidsp" / "Flex HTx-settings-2.xml"


def measure(client: TestClient, run_id: str, channels: list[str] | None = None) -> dict[str, Any]:
    """A finished session, planned from the fixture rig (one satellite by default)."""
    started = client.post(
        "/api/sessions",
        headers=AUTH,
        json={
            "run_id": run_id,
            "channels": channels or ["L"],
            "positions": ["mlp"],
            "kinds": ["ir"],
        },
    )
    assert started.status_code == 202, started.text
    client.app.state.hub.wait(run_id, timeout=180.0)  # type: ignore[attr-defined]
    detail = client.get(f"/api/sessions/{run_id}", headers=AUTH).json()
    assert detail["status"] == "completed", detail
    return detail


@pytest.fixture
def plan(client: TestClient) -> dict[str, Any]:
    """One measured satellite, planned once (the cheap plan every test below reads)."""
    measure(client, "plan-me")
    response = client.post(
        "/api/optimize", headers=AUTH, json={"session_id": "plan-me", "plots": False}
    )
    assert response.status_code == 201, response.text
    return response.json()


# ---------------------------------------------------------------------------------
# constraints
# ---------------------------------------------------------------------------------


class TestConstraints:
    def test_the_constraints_on_the_plan_are_the_ones_the_fit_used(
        self, client: TestClient, plan: dict[str, Any]
    ) -> None:
        default = plan["constraints"]
        assert default["cut_only"] is True, "the shipped policy is cut-only"
        assert default["max_filters_per_output"] > 0
        assert default["min_frequency_hz"] < default["max_frequency_hz"]
        assert default["asked"]["session_id"] == "plan-me"

    def test_the_three_ticket_constraints_change_the_plan_and_come_back(
        self, client: TestClient
    ) -> None:
        measure(client, "constrained")
        response = client.post(
            "/api/optimize",
            headers=AUTH,
            json={
                "session_id": "constrained",
                "plots": False,
                "max_filters": 1,
                "cut_only": False,
                "min_frequency_hz": 300.0,
                "max_frequency_hz": 3000.0,
            },
        )
        assert response.status_code == 201, response.text
        body = response.json()
        constraints = body["constraints"]
        assert constraints["max_filters_per_output"] == 1
        assert constraints["cut_only"] is False
        assert constraints["min_frequency_hz"] == 300.0
        assert constraints["max_frequency_hz"] == 3000.0
        # ...and the plan document itself says the same, so plan.json is self-describing
        limits = body["plan"]["limits"]
        assert limits["max_filters_per_output"] == 1
        assert limits["cut_only"] is False
        assert limits["min_frequency_hz"] == 300.0
        assert limits["max_frequency_hz"] == 3000.0
        for entry in body["plan"]["channels"]:
            assert len(entry["peq"]) <= 1, "the filter-count constraint did not reach the fitter"
            for entry_filter in entry["peq"]:
                assert 300.0 <= entry_filter["freq_hz"] <= 3000.0, "the band constraint moved"

    def test_cut_only_is_a_constraint_the_fitter_respects_and_boost_is_a_choice(
        self, client: TestClient
    ) -> None:
        measure(client, "cuts")
        cuts = client.post(
            "/api/optimize",
            headers=AUTH,
            json={"session_id": "cuts", "plots": False, "cut_only": True},
        ).json()
        assert all(
            f["gain_db"] <= 0.0 for entry in cuts["plan"]["channels"] for f in entry["peq"]
        ), "a cut-only plan produced a boost"
        assert cuts["constraints"]["cut_only"] is True

    def test_a_reversed_frequency_range_is_refused_before_anything_is_fitted(
        self, client: TestClient
    ) -> None:
        response = client.post(
            "/api/optimize",
            headers=AUTH,
            json={
                "session_id": "plan-me",
                "plots": False,
                "min_frequency_hz": 4000.0,
                "max_frequency_hz": 100.0,
            },
        )
        assert response.status_code == 422, response.text
        assert response.json()["error"]["code"] == "invalid_request"

    def test_constraints_are_recorded_for_the_plan_list(self, client: TestClient) -> None:
        measure(client, "listed")
        client.post(
            "/api/optimize",
            headers=AUTH,
            json={
                "session_id": "listed",
                "plots": False,
                "plan_id": "listed-plan",
                "max_filters": 2,
            },
        )
        rows = client.get("/api/plans", headers=AUTH).json()["plans"]
        row = next(row for row in rows if row["plan_id"] == "listed-plan")
        assert row["constraints"]["max_filters_per_output"] == 2
        detail = client.get("/api/plans/listed-plan", headers=AUTH).json()
        assert detail["constraints"]["max_filters_per_output"] == 2

    def test_a_zero_filter_constraint_is_a_plan_with_no_eq(self, client: TestClient) -> None:
        measure(client, "noeq")
        body = client.post(
            "/api/optimize",
            headers=AUTH,
            json={"session_id": "noeq", "plots": False, "max_filters": 0},
        ).json()
        assert body["totals"]["filters"] == 0
        assert body["constraints"]["max_filters_per_output"] == 0


# ---------------------------------------------------------------------------------
# content-addressed artefacts
# ---------------------------------------------------------------------------------


def artefacts(client: TestClient, plan_id: str) -> list[dict[str, Any]]:
    response = client.get(f"/api/plans/{plan_id}/artifacts", headers=AUTH)
    assert response.status_code == 200, response.text
    return response.json()["artifacts"]


class TestContentAddressedArtefacts:
    def test_every_artefact_row_carries_a_digest_of_its_own_bytes(
        self, client: TestClient, plan: dict[str, Any]
    ) -> None:
        plan_id = plan["plan_id"]
        rows = artefacts(client, plan_id)
        assert rows, "the plan wrote no artefacts"
        for row in rows:
            downloaded = client.get(f"/api/plans/{plan_id}/files/{row['path']}", headers=AUTH)
            assert downloaded.status_code == 200, row["path"]
            digest = hashlib.sha256(downloaded.content).hexdigest()
            assert row["sha256"] == digest, row["path"]
            assert row["digest"] == digest[:12]
            assert row["download_name"] == (
                f"{Path(row['name']).stem}-{digest[:12]}{Path(row['name']).suffix}"
            )
            assert f"sha={digest[:12]}" in row["url"]

    def test_a_download_is_offered_under_its_content_addressed_name(
        self, client: TestClient, plan: dict[str, Any]
    ) -> None:
        plan_id = plan["plan_id"]
        response = client.get(f"/api/plans/{plan_id}/artifacts/plan", headers=AUTH)
        assert response.status_code == 200
        row = next(row for row in artefacts(client, plan_id) if row["kind"] == "plan")
        assert response.headers["content-disposition"] == (
            f'attachment; filename="{row["download_name"]}"'
        )
        assert row["download_name"] == f"plan-{row['digest']}.json"
        assert response.headers["digest"] == f"sha-256={row['sha256']}"
        assert response.headers["cache-control"] == "public, max-age=31536000, immutable"
        assert json.loads(response.text)["schema"] == "minirew-optimizer-plan/1"

    def test_the_kind_and_the_path_url_are_the_same_bytes_under_the_same_name(
        self, client: TestClient, plan: dict[str, Any]
    ) -> None:
        plan_id = plan["plan_id"]
        row = next(row for row in artefacts(client, plan_id) if row["kind"] == "report")
        by_kind = client.get(f"/api/plans/{plan_id}/artifacts/report", headers=AUTH)
        by_path = client.get(row["url"], headers=AUTH)
        assert by_kind.content == by_path.content
        assert by_kind.headers["content-disposition"] == by_path.headers["content-disposition"], (
            "two names for the same content is how a stale copy survives"
        )

    def test_a_sha_that_does_not_match_is_a_refusal_not_a_file(
        self, client: TestClient, plan: dict[str, Any]
    ) -> None:
        plan_id = plan["plan_id"]
        stale = client.get(
            f"/api/plans/{plan_id}/artifacts/plan", headers=AUTH, params={"sha": "0" * 12}
        )
        assert stale.status_code == 409
        assert stale.json()["error"]["code"] == "artefact_changed"
        assert stale.json()["error"]["details"]["expected"] == "0" * 12
        by_path = client.get(
            f"/api/plans/{plan_id}/files/plan.json", headers=AUTH, params={"sha": "0" * 64}
        )
        assert by_path.status_code == 409

    def test_a_garbage_sha_is_a_400(self, client: TestClient, plan: dict[str, Any]) -> None:
        response = client.get(
            f"/api/plans/{plan['plan_id']}/artifacts/plan", headers=AUTH, params={"sha": "nope"}
        )
        assert response.status_code == 400
        assert "hex" in response.json()["error"]["message"]

    def test_an_agreed_sha_is_accepted_and_the_name_follows_it(
        self, client: TestClient, plan: dict[str, Any]
    ) -> None:
        plan_id = plan["plan_id"]
        row = next(row for row in artefacts(client, plan_id) if row["kind"] == "plan")
        response = client.get(
            f"/api/plans/{plan_id}/files/plan.json", headers=AUTH, params={"sha": row["digest"]}
        )
        assert response.status_code == 200
        assert row["download_name"] in response.headers["content-disposition"]
        # a full 64-hex digest is as good as the short one
        full = client.get(
            f"/api/plans/{plan_id}/artifacts/plan", headers=AUTH, params={"sha": row["sha256"]}
        )
        assert full.status_code == 200

    def test_a_replan_gets_its_own_name_for_its_own_bytes(self, client: TestClient) -> None:
        measure(client, "twice")
        first = client.post(
            "/api/optimize",
            headers=AUTH,
            json={"session_id": "twice", "plots": False, "max_filters": 2},
        ).json()
        second = client.post(
            "/api/optimize",
            headers=AUTH,
            json={"session_id": "twice", "plots": False, "max_filters": 6},
        ).json()
        assert first["plan_id"] != second["plan_id"]
        for payload in (first, second):
            row = next(row for row in payload["artifacts"] if row["kind"] == "rew:L")
            assert (
                row["digest"]
                == hashlib.sha256(client.get(row["url"], headers=AUTH).content).hexdigest()[:12]
            )

    def test_a_rew_artefact_is_named_by_channel_and_downloadable(
        self, client: TestClient, plan: dict[str, Any]
    ) -> None:
        plan_id = plan["plan_id"]
        kinds = {row["kind"] for row in artefacts(client, plan_id)}
        assert "rew:L" in kinds
        response = client.get(f"/api/plans/{plan_id}/artifacts/rew:L", headers=AUTH)
        assert response.status_code == 200, response.text
        assert "Freq Hz, Gain dB, Q" in response.text


# ---------------------------------------------------------------------------------
# the Flex HT preset, read back by the reader that matters
# ---------------------------------------------------------------------------------


class TestFlexPresetDownload:
    def test_a_plan_without_a_template_does_not_offer_an_xml(
        self, client: TestClient, plan: dict[str, Any]
    ) -> None:
        response = client.get(f"/api/plans/{plan['plan_id']}/artifacts/xml", headers=AUTH)
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "not_found"

    def test_the_xml_download_parses_with_the_reader_and_carries_the_plans_filters(
        self, client: TestClient
    ) -> None:
        """The acceptance criterion: the XML download loads in the Flex HT reader."""
        from minirew.minidsp.config_io import loads

        measure(client, "with-preset")
        template = TEMPLATE_PATH.read_text(encoding="utf-8")
        body = client.post(
            "/api/optimize",
            headers=AUTH,
            json={
                "session_id": "with-preset",
                "plots": False,
                "template_xml": template,
                "plan_id": "preset-plan",
            },
        )
        assert body.status_code == 201, body.text
        payload = body.json()
        assert "xml" in {row["kind"] for row in payload["artifacts"]}
        row = next(row for row in payload["artifacts"] if row["kind"] == "xml")

        download = client.get("/api/plans/preset-plan/artifacts/xml", headers=AUTH)
        assert download.status_code == 200
        assert download.headers["content-type"].startswith("application/xml")
        assert download.headers["content-disposition"] == (
            f'attachment; filename="{row["download_name"]}"'
        )
        assert f"-{row['digest']}" in download.headers["content-disposition"]

        # 1. it is XML at all
        ElementTree.fromstring(download.content)
        # 2. it is a Flex HT preset, as read by the same reader `minirew xml inspect` uses
        config = loads(download.content, source="preset-plan")
        assert config.channels, "the reader found no channels in the downloaded preset"
        # 3. it carries the plan's PEQ on the channel the plan fitted
        document = payload["plan"]
        planned = next(entry for entry in document["channels"] if entry["channel"] == "L")
        assert planned["peq"], "the plan fitted nothing, so this proves nothing"
        on_device = config.channel(int(planned["output"])).active_peq
        assert len(on_device) == len(planned["peq"]), (
            f"the preset carries {len(on_device)} PEQ slots, the plan {len(planned['peq'])}"
        )
        for slot, planned_filter in zip(on_device, planned["peq"], strict=True):
            assert slot.freq_hz == pytest.approx(planned_filter["freq_hz"], abs=0.01)
            assert slot.q == pytest.approx(planned_filter["q"], abs=0.01)
            # the device stores gain on its own grid (mini-yyl.3), so the preset is the plan
            # quantised - a tenth of a dB is the step, not sloppiness in the writer
            assert slot.boost_db == pytest.approx(planned_filter["gain_db"], abs=0.11)
        # and the stored bytes are the ones the digest promised
        assert hashlib.sha256(download.content).hexdigest() == row["sha256"]

    def test_a_template_path_the_server_can_see_works_too(self, client: TestClient) -> None:
        measure(client, "path-template")
        body = client.post(
            "/api/optimize",
            headers=AUTH,
            json={
                "session_id": "path-template",
                "plots": False,
                "template": str(TEMPLATE_PATH),
            },
        ).json()
        assert "xml" in {row["kind"] for row in body["artifacts"]}

    def test_a_template_the_server_cannot_find_is_a_404(self, client: TestClient) -> None:
        response = client.post(
            "/api/optimize",
            headers=AUTH,
            json={"session_id": "plan-me", "plots": False, "template": "/nope/none.xml"},
        )
        assert response.status_code == 404


# ---------------------------------------------------------------------------------
# verification: measure again, compare, keep the evidence
# ---------------------------------------------------------------------------------


class TestVerification:
    def verify(self, client: TestClient, plan_id: str, **body: Any) -> dict[str, Any]:
        response = client.post(
            f"/api/plans/{plan_id}/verify",
            headers=AUTH,
            json={"session_id": "plan-me", **body},
        )
        assert response.status_code == 201, response.text
        return response.json()

    def test_a_remeasurement_comes_back_with_the_three_curves_per_channel(
        self, client: TestClient, plan: dict[str, Any]
    ) -> None:
        record = self.verify(client, plan["plan_id"])
        assert record["plan_id"] == plan["plan_id"]
        assert record["session_id"] == "plan-me"
        assert record["schema"] == "minirew-plan-verification/1"
        rows = {row["channel"]: row for row in record["rows"]}
        assert set(rows) == {"L"}
        row = rows["L"]
        assert row["n_filters"] >= 0
        for key in ("rms_measured_db", "rms_predicted_db", "rms_measured_post_eq_db"):
            assert row[key] is not None, f"{key} missing - the comparison would be a guess"
        assert row["rms_measured_db"] >= row["rms_predicted_db"] - 1.0, (
            "the plan's own fit should not be worse than its raw measurement"
        )
        assert row["delta_db"] is not None
        assert row["verdict"] in {"as-planned", "better", "worse", "no-fit", "unverified"}
        # the curves the console draws: planned (measured/target/predicted) and post-EQ
        planned = row["curves"]["planned"]
        for key in ("freqs", "measured_db", "target_db", "corrected_db"):
            assert planned[key], f"no {key} curve"
        post = row["curves"]["post_eq"]
        assert post["freqs"] and post["measured_db"] and post["target_db"]
        assert len(post["measured_db"]) == len(post["freqs"])
        assert record["summary"]["channels"] == 1
        assert record["smoothing"], "the band the curves were read at has to be stated"

    def test_the_verification_is_kept_in_the_plan_and_on_the_list(
        self, client: TestClient, plan: dict[str, Any]
    ) -> None:
        plan_id = plan["plan_id"]
        record = self.verify(client, plan_id, verify_id="first")
        again = client.get(f"/api/plans/{plan_id}/verification", headers=AUTH)
        assert again.status_code == 200
        listing = again.json()
        assert listing["count"] == 1
        assert listing["latest"]["verify_id"] == "first"
        assert listing["verifications"][0]["summary"] == record["summary"]
        # the verification is itself a downloadable artefact, content-addressed like the rest
        rows = artefacts(client, plan_id)
        row = next(row for row in rows if row["kind"] == "verification")
        download = client.get(f"/api/plans/{plan_id}/artifacts/verification", headers=AUTH)
        assert download.status_code == 200
        assert download.headers["content-disposition"] == (
            f'attachment; filename="{row["download_name"]}"'
        )
        assert json.loads(download.text)["verifications"][0]["verify_id"] == "first"
        # ...and advertised where the plan is
        detail = client.get(f"/api/plans/{plan_id}", headers=AUTH).json()
        assert detail["verification"]["verify_id"] == "first"
        assert detail["verification"]["session_id"] == "plan-me"
        row_in_list = next(
            row
            for row in client.get("/api/plans", headers=AUTH).json()["plans"]
            if row["plan_id"] == plan_id
        )
        assert row_in_list["verifications"] == 1

    def test_a_second_verification_keeps_the_history(
        self, client: TestClient, plan: dict[str, Any]
    ) -> None:
        plan_id = plan["plan_id"]
        self.verify(client, plan_id, verify_id="first")
        self.verify(client, plan_id, verify_id="second")
        listing = client.get(f"/api/plans/{plan_id}/verification", headers=AUTH).json()
        assert listing["count"] == 2
        assert [row["verify_id"] for row in listing["verifications"]] == ["first", "second"]
        assert listing["latest"]["verify_id"] == "second"

    def test_the_tolerance_moves_the_verdict_and_not_the_numbers(
        self, client: TestClient, plan: dict[str, Any]
    ) -> None:
        generous = self.verify(client, plan["plan_id"], tolerance_db=24.0)
        strict = self.verify(client, plan["plan_id"], tolerance_db=0.01)
        one = generous["rows"][0]
        two = strict["rows"][0]
        assert one["rms_measured_post_eq_db"] == two["rms_measured_post_eq_db"]
        assert one["delta_db"] == two["delta_db"]
        assert one["verdict"] == "as-planned"
        assert two["verdict"] == "worse", (
            "with no tolerance, a fake rig that never loaded the preset must not read as a win"
        )
        assert strict["summary"]["verdict"] == "worse"
        assert strict["summary"]["counts"]["worse"] == 1

    def test_a_repeated_verify_id_is_a_conflict(
        self, client: TestClient, plan: dict[str, Any]
    ) -> None:
        self.verify(client, plan["plan_id"], verify_id="once")
        response = client.post(
            f"/api/plans/{plan['plan_id']}/verify",
            headers=AUTH,
            json={"session_id": "plan-me", "verify_id": "once"},
        )
        assert response.status_code == 409

    def test_verifying_needs_a_session_that_exists(
        self, client: TestClient, plan: dict[str, Any]
    ) -> None:
        response = client.post(
            f"/api/plans/{plan['plan_id']}/verify",
            headers=AUTH,
            json={"session_id": "never-ran"},
        )
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "not_found"

    def test_a_plan_that_never_verified_says_so(
        self, client: TestClient, plan: dict[str, Any]
    ) -> None:
        response = client.get(f"/api/plans/{plan['plan_id']}/verification", headers=AUTH)
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "not_found"
        assert client.get("/api/plans/nope/verification", headers=AUTH).status_code == 404

    def test_a_verification_can_narrow_itself_to_some_channels(self, client: TestClient) -> None:
        measure(client, "subplan", channels=["L", "SubFront"])
        planned = client.post(
            "/api/optimize",
            headers=AUTH,
            json={"session_id": "subplan", "plots": False, "plan_id": "two-channel"},
        ).json()
        assert set(planned["channels"]) == {"L", "SubFront"}
        record = client.post(
            "/api/plans/two-channel/verify",
            headers=AUTH,
            json={"session_id": "subplan", "channels": ["L"]},
        )
        assert record.status_code == 201, record.text
        assert [row["channel"] for row in record.json()["rows"]] == ["L"]

    def test_the_qc_of_the_verifying_run_travels_with_it(
        self, client: TestClient, plan: dict[str, Any]
    ) -> None:
        record = self.verify(client, plan["plan_id"])
        row = record["rows"][0]
        assert row["qc_verdict"] == "ok", "the fixture sweep is a clean one; the row must say so"


# ---------------------------------------------------------------------------------
# what the API advertises
# ---------------------------------------------------------------------------------


class TestAdvertisedVocabulary:
    def test_version_names_the_verification_verdicts_and_artefact_kinds(
        self, client: TestClient
    ) -> None:
        version = client.get("/api/version", headers=AUTH).json()
        assert "verification" in version["plan_artefact_kinds"]
        assert "as-planned" in version["verification_verdicts"]
        assert "worse" in version["verification_verdicts"]

    def test_the_new_routes_are_in_the_openapi_document(self, client: TestClient) -> None:
        paths = client.get("/openapi.json").json()["paths"]
        assert "post" in paths["/api/plans/{plan_id}/verify"]
        assert "get" in paths["/api/plans/{plan_id}/verification"]

    def test_every_new_route_needs_the_token(self, client: TestClient) -> None:
        assert client.post("/api/plans/x/verify", json={}).status_code in (401, 422)
        assert client.get("/api/plans/x/verification").status_code == 401

    def test_a_verify_body_naming_an_unknown_field_is_refused(self, client: TestClient) -> None:
        response = client.post(
            "/api/plans/whatever/verify", headers=AUTH, json={"session": "plan-me"}
        )
        assert response.status_code == 422


def test_no_token_no_business(client: TestClient) -> None:
    assert client.get("/api/plans").status_code == 401
    assert client.get("/api/plans/x/verification").status_code == 401
    assert API_TOKEN  # the fixture really is authenticated
