"""The web console: it is served, it is self-contained, and it is written against the real API.

``mini-pep.2`` asked for a single-page front end with no build step, so what can rot here is
exactly those three properties - and each gets a test rather than a comment:

* **served**: the document and its assets come out of the package, jailed (`/ui/../` is a
  refusal, not a file), public like ``/docs`` is, and switchable off with ``--no-ui``;
* **self-contained**: every script/stylesheet the document names is shipped beside it, and
  there is no `http(s)://` reference anywhere in it - a console that needs a CDN is a
  console that does not work on a train or a lab network;
* **written against the API**: every ``/api/...`` string the JavaScript calls has to exist
  in the OpenAPI document, and every rig field the editor claims to edit is in the form and
  in the rig model - the drift a front end suffers from is the one where it posts a field
  the server has never heard of.

Plus the two shapes the console is built on: the ``qc`` table on the session resource (the
results and live tables are one request, not one per job) and the ``qc`` object on each
``job_done`` event (the row updates as a sweep ends, not when the run does).
"""

from __future__ import annotations

import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from conftest import bearer, parse_sse, wait_until
from minirew.rig import Rig
from minirew.server import web
from minirew.server.app import API_SCHEMA

AUTH = bearer()
STATIC = web.STATIC_DIR


# ---------------------------------------------------------------------------------
# reading the shipped front end
# ---------------------------------------------------------------------------------


def asset(name: str) -> str:
    return (STATIC / name).read_text(encoding="utf-8")


def source() -> str:
    """Every script and the document, as one string (for the "no CDN" and path checks)."""
    return "\n".join(
        path.read_text(encoding="utf-8")
        for path in sorted(STATIC.iterdir())
        if path.suffix in (".html", ".js", ".css", ".svg")
    )


class Elements(HTMLParser):
    """Every tag/attribute the document actually has (an attribute-set DOM, no dependencies)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tags: list[dict[str, str | None]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        row: dict[str, str | None] = {"tag": tag}
        for key, value in attrs:
            row[key] = value
        self.tags.append(row)

    def ids(self) -> set[str]:
        return {str(row.get("id")) for row in self.tags if row.get("id")}

    def attr_values(self, attribute: str) -> set[str]:
        return {str(row[attribute]) for row in self.tags if attribute in row}


def elements() -> Elements:
    parser = Elements()
    parser.feed(asset("index.html"))
    return parser


def js_constant(name: str) -> list[str]:
    """Pull a `const NAME = [...]` list of strings out of rigform.js (one source of truth)."""
    script = asset("rigform.js")
    match = re.search(rf"const {name} = \[(.*?)\];", script, re.DOTALL)
    assert match, f"rigform.js no longer declares {name}"
    return re.findall(r"'([^']+)'", match.group(1))


def reads_fields(script: str, table: str) -> list[str]:
    """The field list `ui.js` reads back out of one editor table."""
    match = re.search(rf"readRows\('{table}', \[(.*?)\]\)", script, re.DOTALL)
    assert match, f"ui.js no longer reads {table} with a field list"
    return re.findall(r"'([^']+)'", match.group(1))


#: Every column the output table edits, in no particular order.
CHANNEL_COLUMNS = {
    "name",
    "output",
    "kind",
    "group",
    "spl_target_db",
    "enabled",
    "fstart",
    "fend",
    "duration_s",
    "level_dbfs",
    "x",
    "y",
    "z",
    "notes",
}


def openapi_paths(client: TestClient) -> set[str]:
    return set(client.get("/openapi.json").json()["paths"])


# ---------------------------------------------------------------------------------
# the console is served
# ---------------------------------------------------------------------------------


class TestServesTheConsole:
    def test_the_document_is_the_console(self, client: TestClient) -> None:
        response = client.get("/ui")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/html")
        assert "minirew rig console" in response.text

    def test_every_asset_it_names_is_shipped(self, client: TestClient) -> None:
        document = elements()
        named = set()
        for row in document.tags:
            for attribute in ("src", "href"):
                value = row.get(attribute)
                if value and str(value).startswith("/ui/"):
                    named.add(str(value).split("/")[-1])
        assert named, "the document loads no local assets"
        shipped = set(web.asset_names())
        assert named <= shipped, (
            f"the document asks for assets that are not shipped: {named - shipped}"
        )
        # and everything shipped is reachable, so a stale file is not left in the package
        for name in sorted(shipped - {"index.html"}):
            served = client.get(f"/ui/{name}")
            assert served.status_code == 200, name
            assert served.headers["content-type"].split(";")[0] in {
                "text/javascript",
                "text/css",
                "image/svg+xml",
            }

    def test_a_browser_at_the_root_lands_in_the_console(self, client: TestClient) -> None:
        response = client.get(
            "/",
            headers={"accept": "text/html,application/xhtml+xml"},
            follow_redirects=False,
        )
        assert response.status_code == 307
        assert response.headers["location"] == "/ui"
        # and following the redirect gets the console, not the JSON
        assert client.get("/", headers={"accept": "text/html"}).text.startswith("<!doctype html")

    def test_a_script_at_the_root_still_gets_json(self, client: TestClient) -> None:
        payload = client.get("/").json()
        assert payload["api"] == API_SCHEMA
        assert payload["ui"] == "/ui"

    def test_the_console_and_its_assets_need_no_token_but_the_api_does(
        self, client: TestClient
    ) -> None:
        """Public like /docs: the page is not the secret, the calls it makes are."""
        assert client.get("/ui").status_code == 200
        assert client.get("/ui/ui.js").status_code == 200
        assert client.get("/api/profiles").status_code == 401

    def test_asset_paths_stay_inside_the_package(self, client: TestClient) -> None:
        for path in ("/ui/../../etc/passwd", "/ui/%2e%2e/%2e%2e/secrets", "/ui/../server.py"):
            response = client.get(path)
            assert response.status_code in (400, 404), f"{path} -> {response.status_code}"

    def test_an_unknown_asset_is_a_404_with_the_envelope(self, client: TestClient) -> None:
        response = client.get("/ui/nope.js")
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "not_found"

    def test_the_console_can_be_switched_off(self, api_root: Path, make_api_client: Any) -> None:
        quiet = make_api_client(api_root, settings={"ui": False})
        assert quiet.get("/ui").status_code == 404
        assert quiet.get("/").json()["ui"] is None
        assert quiet.get("/api/health").status_code == 200

    def test_nothing_in_the_console_comes_from_a_network(self, client: TestClient) -> None:
        """No CDN, no build step: the page must work on a laptop with the network down."""
        text = source()
        external = re.findall(r'(?:src|href)\s*=\s*["\']https?://[^"\']+', text)
        assert external == [], f"the console reaches out to the network: {external}"
        assert "import " not in asset("ui.js"), "a module import would need a build step"

    def test_the_console_is_keyboard_and_phone_shaped(self) -> None:
        document = asset("index.html")
        assert 'name="viewport"' in document
        assert 'id="help"' in document and "keyboard" in asset("ui.js")
        assert "44px" in asset("style.css"), "tap targets are the size a thumb can hit"


# ---------------------------------------------------------------------------------
# the profile editor really is in there (the CI render check's unit-test half)
# ---------------------------------------------------------------------------------


class TestProfileEditorIsRendered:
    def test_the_editor_controls_are_all_present(self) -> None:
        ids = elements().ids()
        for required in (
            "profile-editor",
            "profile-select",
            "btn-new-profile",
            "btn-save-profile",
            "btn-delete-profile",
            "channel-rows",
            "position-rows",
            "btn-measure-all",
            "live-rows",
            "live-progress",
            "result-cards",
            "token-input",
        ):
            assert required in ids, f"the console has no #{required}"

    def test_the_rig_fields_the_form_reads_are_the_fields_the_document_has(self) -> None:
        """Three-way: what rigform.js writes, what the markup exposes, what Rig accepts."""
        scalar = set(js_constant("SCALAR_KEYS"))
        assert scalar, "rigform.js declares no scalar fields"
        exposed = elements().attr_values("data-key")
        assert exposed == scalar | {"smoothing"}, (
            f"markup and rigform.js disagree about the form: "
            f"markup-only {exposed - scalar - {'smoothing'}}, form-only "
            f"{scalar - exposed}"
        )
        rig_fields = set(Rig.__dataclass_fields__)
        assert scalar <= rig_fields, (
            f"the editor edits keys Rig does not know: {scalar - rig_fields}"
        )

    def test_the_channel_and_position_columns_match_the_row_builders(self) -> None:
        """The table headers, the row builder and the reader have to agree, or a column lies."""
        document = asset("index.html")
        heads = re.findall(r"<thead>(.*?)</thead>", document, re.DOTALL)
        assert len(heads) >= 2, "the editor's tables have no headers"
        assert len(re.findall(r"<th", heads[0])) == 12, "the output table lost or gained a column"
        assert len(re.findall(r"<th", heads[1])) == 6, "the mic-position table lost a column"
        assert set(reads_fields(asset("ui.js"), "#channel-rows")) == CHANNEL_COLUMNS
        assert set(reads_fields(asset("ui.js"), "#position-rows")) == {
            "name",
            "x",
            "y",
            "z",
            "note",
        }

    def test_the_editor_shows_the_flex_ht_routing_it_promises(self) -> None:
        script = asset("ui.js")
        assert "FLEX_OUTPUTS" in script, "the output column is not the Flex HT's output list"
        assert "Flex HT output number" in script


# ---------------------------------------------------------------------------------
# the console and the API agree
# ---------------------------------------------------------------------------------


class TestConsoleAgainstTheApi:
    def test_every_api_call_the_scripts_make_exists(self, client: TestClient) -> None:
        paths = openapi_paths(client)
        referenced = set(re.findall(r"/api/[a-z0-9_/{}-]*", source()))
        assert referenced, "no /api calls found in the console - did the scripts move?"
        for reference in sorted(referenced):
            trimmed = reference.rstrip("/")
            assert any(
                api == trimmed or api.startswith(trimmed + "/") or trimmed.startswith(api + "/")
                for api in paths
            ), f"{reference} is called by the console but is not in the OpenAPI document"

    def test_the_calls_the_ticket_promised_are_among_them(self, client: TestClient) -> None:
        text = source()
        referenced = {
            reference.rstrip("/") for reference in re.findall(r"/api/[a-z0-9_/{}-]*", text)
        }
        for expected in (
            "/api/health",
            "/api/version",
            "/api/profiles",
            "/api/sessions",
            "/api/devices",
        ):
            assert expected in referenced, f"the console never calls {expected}"
        # the two routes built by concatenation: the plot payload and the SSE stream
        assert "/plots/" in text and "/events" in text
        assert any("/plots/{job}" in path for path in openapi_paths(client))

    def test_the_vocabularies_the_dropdowns_are_built_from_are_served(
        self, client: TestClient
    ) -> None:
        version = client.get("/api/version", headers=AUTH).json()
        assert version["channel_kinds"] == ["satellite", "sub", "full"]
        assert "1/6" in version["smoothing_options"]
        assert "clipped" in version["qc_verdicts"]
        assert version["ui"] == "/ui"

    def test_the_device_probe_feeds_the_device_field(self, client: TestClient) -> None:
        devices = client.get("/api/devices", headers=AUTH).json()
        names = {device["name"] for device in devices["devices"]}
        assert {"Flex HT (fake)", "UMIK-2 (fake)"} <= names


# ---------------------------------------------------------------------------------
# the two live shapes the console is built on
# ---------------------------------------------------------------------------------


class TestConsoleData:
    def test_the_session_resource_carries_a_qc_row_per_job(self, client: TestClient) -> None:
        started = client.post(
            "/api/sessions", headers=AUTH, json={"channels": ["L", "R"], "positions": ["mlp"]}
        ).json()
        session_id = started["session_id"]
        client.app.state.hub.wait(session_id, timeout=90)  # type: ignore[attr-defined]
        session = client.get(f"/api/sessions/{session_id}", headers=AUTH).json()
        rows = {row["job"]: row for row in session["qc"]}
        assert set(rows) == {"L@mlp", "R@mlp"}
        for row in rows.values():
            assert row["verdict"] == "ok"
            assert row["peak_dbfs"] < -10.0 and row["snr_db"] > 20.0
            assert row["spl_db"] is not None and row["channel"] in {"L", "R"}
            assert "artifacts" in row

    def test_the_stream_says_the_verdict_as_each_sweep_ends(
        self,
        api_root: Path,
        gate: Any,
        gate_factory: Any,
        make_api_client: Any,
    ) -> None:
        client = make_api_client(api_root, backend_factory=gate_factory)
        started = client.post(
            "/api/sessions", headers=AUTH, json={"channels": ["L"], "positions": ["mlp"]}
        ).json()
        session_id = started["session_id"]
        assert wait_until(lambda: gate_factory.state["last"] is not None)
        gate.set()
        assert wait_until(
            lambda: client.get("/api/health").json()["active_session"] is None, timeout=60
        )
        events = parse_sse(client.get(f"/api/sessions/{session_id}/events", headers=AUTH).text)
        done = [event for event in events if event["event"] == "job_done"]
        assert len(done) == 1
        qc = done[0]["data"]["qc"]
        assert qc["verdict"] == "ok"
        assert qc["peak_dbfs"] is not None and qc["snr_db"] is not None
        assert qc["job"] == "L@mlp" and qc["status"] == "done"
        # the plain numbers the event already carried are still there (nothing renamed)
        assert done[0]["data"]["spl"] == qc["spl_db"]

    def test_a_failed_job_tells_the_operator_what_to_check(
        self, api_root: Path, make_api_client: Any
    ) -> None:
        """A rig naming an output the backend does not have is the common real failure."""

        class TwoOutputs:
            """The Flex HT here only has outputs 1-2, so the sub's sweep cannot play."""

            def __init__(self, inner: Any) -> None:
                self.inner = inner

            def play_capture(self, playback: Any, **kwargs: Any) -> Any:
                if playback[:, 5].any():  # output 6 - the sub on the fixture rig
                    raise RuntimeError("output 6 is not present on this backend")
                return self.inner.play_capture(playback, **kwargs)

            def __getattr__(self, item: str) -> Any:
                return getattr(self.inner, item)

        from minirew.fake import fake_backend_for

        def factory(rig: Any, context: Any) -> Any:
            return TwoOutputs(fake_backend_for(rig))

        client = make_api_client(api_root, backend_factory=factory)
        started = client.post(
            "/api/sessions",
            headers=AUTH,
            json={"channels": ["L", "SubFront"], "positions": ["mlp"]},
        ).json()
        session_id = started["session_id"]
        client.app.state.hub.wait(session_id, timeout=90)  # type: ignore[attr-defined]
        session = client.get(f"/api/sessions/{session_id}", headers=AUTH).json()
        by_job = {row["job"]: row for row in session["qc"]}
        assert by_job["L@mlp"]["verdict"] == "ok"
        assert by_job["SubFront@mlp"]["verdict"] == "failed"
        assert "check the cable" in by_job["SubFront@mlp"]["note"]

    def test_the_run_list_a_refresh_rebuilds_from_is_there(self, client: TestClient) -> None:
        started = client.post(
            "/api/sessions", headers=AUTH, json={"channels": ["L"], "positions": ["mlp"]}
        ).json()
        client.app.state.hub.wait(started["session_id"], timeout=90)  # type: ignore[attr-defined]
        listing = client.get("/api/sessions", headers=AUTH).json()
        assert listing["sessions"], "the console's run list would be empty"
        assert listing["sessions"][-1]["session_id"] == started["session_id"]


class TestTheDevicePanel:
    """The box panel (`mini-pep.7`): five controls, no opinions of its own.

    The console's rule has always been that it renders what the server has. On this panel that
    rule is a safety property rather than a style rule: the source list, the slot list and the
    refusal are all things only the server - and, behind it, upstream's tables - knows, and a
    panel that guessed is exactly the thing ADR 0004 warns about: a control that writes a silent
    zero because the browser thought it knew what the box could do.
    """

    def test_the_panel_lives_in_the_history_tab(self) -> None:
        html = asset("index.html")
        history = html.split('id="panel-history"', 1)[1]
        assert 'id="device-fields"' in history.split("</section>", 1)[0], (
            "the box panel belongs beside the store panel: both are 'what minirew knows right now'"
        )

    def test_every_control_it_wires_up_is_in_the_document(self) -> None:
        script = asset("ui.js")
        html = asset("index.html")
        wanted = set(re.findall(r"#(?:btn-)?device-[a-z-]+", script))
        assert len(wanted) >= 9, sorted(wanted)
        made_by_js = set(re.findall(r"id: '([a-z-]+)'", script))
        for selector in sorted(wanted):
            if selector[1:] in made_by_js:
                continue  # a node the panel renders itself (the labels table's save button)
            assert f'id="{selector[1:]}"' in html, f"{selector} is wired but not in index.html"

    def test_a_write_goes_through_the_one_function_that_shows_a_refusal(self) -> None:
        """Every device write is a `deviceAsk`, so the gate's sentence always reaches the page."""
        script = asset("ui.js")
        body = script.split("function installDevicePanel()", 1)[1].split(
            "async function deviceAsk", 1
        )[0]
        assert body.count("deviceAsk(") >= 6, "every button in the panel should route a write"
        assert "api.patch" not in body and "api.post" not in body, (
            "a device write that bypasses deviceAsk cannot show why it was refused"
        )
        assert "device_write_gated" in script, "the refusal is the interesting answer"
        assert "cli_commands" in script, "and it shows what would have been sent"

    def test_the_panel_invents_no_vocabulary(self) -> None:
        """Source names come from the server - the browser has no list of its own."""
        script = asset("ui.js")
        for word in ("Toslink", "Spdif", "Hdmi", "Analog", "NotInstalled"):
            assert word not in script, f"{word} belongs in minirew.device, not the browser"

    def test_the_source_control_is_disabled_when_the_box_cannot_be_switched(self) -> None:
        script = asset("ui.js")
        assert "changeable" in script and "selectValues('#device-source'" in script

    def test_the_labels_are_renamed_through_the_store_route(self, client: TestClient) -> None:
        """The one write on this panel that needs no daemon, no gate and no permission."""
        assert "/api/device/labels" in asset("ui.js")
        assert {"get", "patch"} <= set(
            client.get("/openapi.json").json()["paths"]["/api/device/labels"]
        )

    def test_the_html_says_writes_are_refused_by_default(self) -> None:
        """Not a hidden danger: the panel says so where the operator reads it."""
        html = asset("index.html").lower()
        assert "refus" in html or "gated" in html


def test_the_web_module_knows_its_own_package_data() -> None:
    """A wheel built without the static directory would 404 forever; say it here instead."""
    assert STATIC.is_dir()
    shipped = set(web.asset_names())
    assert {"index.html", "ui.js", "api.js", "style.css"} <= shipped
    for name in shipped:
        assert web.read_asset(name).is_file()
    assert Path(web.STATIC_DIR).name == "static"


# ---------------------------------------------------------------------------------
# the CI wiring the acceptance criteria ask for
# ---------------------------------------------------------------------------------

REPO = Path(__file__).resolve().parent.parent
WORKFLOW = REPO / ".github" / "workflows" / "ci.yml"
WEB_CHECK = REPO / "scripts" / "ci" / "web_check.sh"
WEB_SMOKE = REPO / "scripts" / "ci" / "web_ui_smoke.py"
WEB_RENDER = REPO / "scripts" / "ci" / "web_render_check.js"


class TestCiWiring:
    """The ticket asks CI for a smoke test that renders the editor and drives a measurement."""

    def test_the_workflow_runs_the_console_check(self) -> None:
        text = WORKFLOW.read_text(encoding="utf-8")
        assert "bash scripts/ci/web_check.sh" in text, "the console check is not in CI"
        # Node is a language dependency of the render half, so it is pinned explicitly
        # (the action, by commit: tests/test_ci_contract.py polices the SHA pin)
        assert "actions/setup-node@" in text, "node is used implicitly; pin it with the action"
        # ... and every run step is still a single scripts/ci call (the CI contract)
        assert "run: npm " not in text, "workflow logic belongs in scripts/ci"
        assert "bash scripts/ci/jsdom_install.sh" in text

    def test_the_check_script_runs_both_halves(self) -> None:
        text = WEB_CHECK.read_text(encoding="utf-8")
        assert "web_ui_smoke.py" in text, "the live SSE smoke is not run"
        assert "web_render_check.js" in text, "the DOM render check is not run"
        assert "node --check" in text, "the scripts are not syntax-checked"

    def test_the_smoke_covers_the_acceptance_path(self) -> None:
        """Render the editor, save a 7-output profile, stream a sweep, read the plots back."""
        text = WEB_SMOKE.read_text(encoding="utf-8")
        for marker in ("EDITOR_MARKERS", "/api/profiles", "/events", "plots/", "job_done"):
            assert marker in text, f"the smoke no longer touches {marker}"
        assert "follow_redirects=True" in text, "a browser follows / to /ui; so must the smoke"

    def test_the_smoke_covers_the_optimise_path(self) -> None:
        """mini-pep.3: plan over HTTP, download everything, hand the preset to the reader."""
        text = WEB_SMOKE.read_text(encoding="utf-8")
        for marker in (
            "/api/optimize",
            "/api/plans",
            "artifacts",
            "/verify",
            'params={"sha"',
            "sha256",
            "content-disposition",
            "config_io import loads",
            "active_peq",
        ):
            assert marker in text, f"the smoke no longer touches {marker!r}"
        # and the DOM half renders the optimise screen, not just the rig editor
        js = WEB_RENDER.read_text(encoding="utf-8")
        for marker in ("planview.js", "plan-cards", "plan-downloads", "btn-verify-session"):
            assert marker in js, f"the render check no longer covers {marker!r}"

    def test_the_render_check_drives_the_real_page(self) -> None:
        text = WEB_RENDER.read_text(encoding="utf-8")
        assert "index.html" in text and "STATIC" in text
        assert "getContext" in text, "the plot canvases are not instrumented"
        assert "EventSource" in text, "the stream is not replayed into the page"
        assert "SKIP" in text, "without jsdom the check must skip, not fail the build"

    def test_the_render_check_reports_on_a_run_of_the_smoke(self) -> None:
        """Skip cleanly when there are no fixtures, so a bare runner is not red."""
        if shutil.which("node") is None:
            pytest.skip("node is not installed")
        result = subprocess.run(
            ["node", str(WEB_RENDER), str(REPO / ".ci" / "no-such-fixtures")],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        assert result.returncode in (0, 3), result.stdout + result.stderr
        assert "SKIP" in result.stdout or "checks" in result.stdout
