"""The after-commit action runner: act-mcp first, per-job verdicts, honest fallbacks.

``mini-me4.4`` wires ``.github/workflows/*.yml`` - the coverage and benchmark workflows, and
since ``mini-me4.6`` the release one too - to run after every commit through
the act-mcp action runner.  The logic lives in ``scripts/ci/run_workflows.py`` (this repo's
rule: scripts hold the logic, the entry point and the workflow stay thin), so it can be tested
- which is exactly what this module does, against temp workspaces and a fake act-mcp server
instead of a docker daemon.

What is asserted, in order:

* the workspace precondition - no ``.github`` means the ``mact.log`` refusal, not a traceback;
* workflow discovery, matrix expansion and the ``--workflow`` / ``--job`` filters;
* per-job pass/fail parsed out of an act log, with the exit code as the backstop;
* the MCP client: handshake, ``tools/list``, ``tools/call``, JSON *and* SSE replies;
* runner precedence (act-mcp cli -> act-mcp http -> act -> local) and ``--require-mcp``;
* the local fallback: a passing job, a failing job, a job it must not pretend to run;
* the exit codes and ``.ci/summary.json`` a caller (the post-commit hook) actually reads;
* the repo contract: ``run_all.sh``, the hook installer, ``docs/ci.md``, ``.ci`` ignored.

Nothing here runs the repository's own workflows - that would mean running the test suite
inside the test suite.  Temp workspaces hold one-line fake workflows.
"""

from __future__ import annotations

import http.server
import importlib.util
import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from types import ModuleType

import pytest

REPO = Path(__file__).resolve().parents[1]
RUN_ALL = REPO / "scripts/ci/run_all.sh"
RUNNER_SRC = REPO / "scripts/ci/run_workflows.py"
HOOK_SRC = REPO / "scripts/dev/post-commit"
INSTALLER = REPO / "scripts/dev/install-hooks.sh"
DOCS = REPO / "docs/ci.md"


def _load_runner() -> ModuleType:
    """Import scripts/ci/run_workflows.py (scripts/ is not a package)."""
    name = "minirew_run_workflows"
    spec = importlib.util.spec_from_file_location(name, RUNNER_SRC)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


rw = _load_runner()


# ---------------------------------------------------------------------------------------
# fixtures / helpers
# ---------------------------------------------------------------------------------------


def make_workspace(tmp_path: Path, body: str | None = None) -> Path:
    """A workspace with one fake workflow whose steps are one shell line each."""
    if body is None:
        body = 'echo "hi"\n'
    workflow = """
name: Fake
on:
  push:
    branches: ["**"]
  pull_request:
jobs:
  fake:
    name: Fake job
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - name: step one
        run: |
""" + "".join(f"          {line}\n" for line in body.rstrip().splitlines())
    (tmp_path / ".github/workflows").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".github/workflows/fake.yml").write_text(workflow, encoding="utf-8")
    return tmp_path


def run_main(*argv: str) -> int:
    return rw.main(list(argv))


def summary_of(ci_dir: Path) -> dict:
    return json.loads((ci_dir / "summary.json").read_text(encoding="utf-8"))


@pytest.fixture
def fake_act(tmp_path: Path) -> Path:
    """A stand-in for the act-mcp CLI that prints act-shaped job lines."""
    script = tmp_path / "act-mcp"
    script.write_text(
        "#!/usr/bin/env bash\n"
        'echo "act-mcp fake runner, argv: $*"\n'
        'echo "Job Lint and types succeeded"\n'
        'echo "Job Tests and coverage succeeded"\n'
        "exit 0\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


# ---------------------------------------------------------------------------------------
# the workspace precondition (this is what mact.log was about)
# ---------------------------------------------------------------------------------------


def test_no_github_directory_is_the_mact_refusal(tmp_path: Path) -> None:
    with pytest.raises(rw.ConfigError) as excinfo:
        rw.discover_workflows(tmp_path)
    message = str(excinfo.value)
    assert "no `.github` directory" in message
    # The hint act-mcp printed: it is the whole fix, and it is now a checked precondition.
    assert ".github/workflows/*.yml" in message


def test_no_github_directory_exits_2(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert run_main("--workspace", str(tmp_path)) == 2
    assert "no `.github` directory" in capsys.readouterr().err


def test_github_without_workflows_is_still_a_refusal(tmp_path: Path) -> None:
    (tmp_path / ".github/workflows").mkdir(parents=True)
    with pytest.raises(rw.ConfigError, match="no workflow files"):
        rw.discover_workflows(tmp_path)


def test_the_repository_itself_passes_the_precondition() -> None:
    """The condition mact.log recorded no longer applies to this repo."""
    names = [p.name for p in rw.discover_workflows(REPO)]
    assert "ci.yml" in names and "benchmark.yml" in names


# ---------------------------------------------------------------------------------------
# discovery, matrix, filters
# ---------------------------------------------------------------------------------------


def test_discovers_every_workflow_of_the_repository() -> None:
    jobs = rw.load_jobs(rw.discover_workflows(REPO))
    # ci + benchmark gate a commit; security (mini-hv3.4) audits the locked dependencies on every
    # commit and on a weekly schedule; release (mini-me4.6) gates a tag, and `make ci` still plans
    # it - its steps notice they are off a v* tag and report a clean no-op.
    assert {j.workflow for j in jobs} == {
        "benchmark.yml",
        "ci.yml",
        "release.yml",
        "security.yml",
    }
    # The coverage job matrices over Python; every row is a job as far as a runner is concerned.
    coverage = [j for j in jobs if j.job_id == "test"]
    assert len(coverage) >= 2
    assert all(j.matrix.get("python-version") for j in coverage)
    assert all(j.name == "Tests and coverage" for j in coverage)
    # ... and the label is what a human reads, so it carries the row.
    assert any("3.11" in j.label for j in coverage)


def test_matrix_expand_exclude_and_include() -> None:
    job = {
        "strategy": {
            "matrix": {
                "python-version": ["3.11", "3.12"],
                "backend": ["fake", "real"],
                "exclude": [{"python-version": "3.11", "backend": "real"}],
                "include": [{"backend": "fake", "extra": "yes"}],
            }
        }
    }
    rows = rw.expand_matrix(job)
    assert {"python-version": "3.11", "backend": "real"} not in rows
    assert {"python-version": "3.12", "backend": "fake", "extra": "yes"} in [dict(r) for r in rows]


def test_filters_pick_one_workflow_and_one_job(tmp_path: Path) -> None:
    make_workspace(tmp_path)
    jobs = rw.load_jobs(rw.discover_workflows(tmp_path))
    assert rw.select(jobs, ["fake"], []) == jobs
    assert rw.select(jobs, ["fake.yml"], []) == jobs
    assert rw.select(jobs, ["nope"], []) == []
    assert [j.job_id for j in rw.select(jobs, [], ["fake"])] == ["fake"]
    assert rw.select(jobs, [], ["does-not-exist"]) == []


# ---------------------------------------------------------------------------------------
# per-job verdicts out of a runner log
# ---------------------------------------------------------------------------------------

ACT_LOG = """
time="2026-12-25" level=info msg="Using the fake backend"
Job Lint and types succeeded
Job Tests and coverage (1) succeeded
Job Tests and coverage (2) failed
Job Benchmark skipped
"""

FANCY_LOG = """
✖ Job Lint and types
✔ Job Benchmark  1m2s
"""


def test_per_job_pass_fail_comes_from_the_runner_log() -> None:
    jobs = [
        rw.Job("ci.yml", "lint", "Lint and types", ["ubuntu-latest"], {}, []),
        rw.Job("ci.yml", "test", "Tests and coverage", ["ubuntu-latest"], {}, []),
        rw.Job("benchmark.yml", "benchmark", "Benchmark", ["ubuntu-latest"], {}, []),
    ]
    statuses = rw.parse_job_statuses(ACT_LOG, jobs)
    assert statuses["Lint and types"] == rw.PASS
    assert statuses["Tests and coverage"] == rw.FAIL
    assert statuses["Benchmark"] == rw.SKIPPED


def test_fancy_act_marks_are_understood() -> None:
    jobs = [
        rw.Job("ci.yml", "lint", "Lint and types", ["ubuntu-latest"], {}, []),
        rw.Job("benchmark.yml", "benchmark", "Benchmark", ["ubuntu-latest"], {}, []),
    ]
    assert rw.parse_job_statuses(FANCY_LOG, jobs) == {
        "Lint and types": rw.FAIL,
        "Benchmark": rw.PASS,
    }


def test_unparseable_log_yields_nothing_rather_than_an_invented_pass() -> None:
    jobs = [rw.Job("ci.yml", "lint", "Lint and types", ["ubuntu-latest"], {}, [])]
    assert rw.parse_job_statuses("docker: daemon not running\n", jobs) == {}


def test_exit_code_is_the_backstop_when_the_log_says_nothing() -> None:
    jobs = [rw.Job("ci.yml", "lint", "Lint and types", ["ubuntu-latest"], {}, [])]
    log = Path("/tmp/whatever.log")
    results = rw._apply_verdicts("ci.yml", jobs, log, "nothing useful\n", 1, 1.0, "act")
    assert [r.status for r in results] == [rw.FAIL]
    assert "exit code" in results[0].detail


# ---------------------------------------------------------------------------------------
# the MCP client, against a fake act-mcp
# ---------------------------------------------------------------------------------------


class FakeActMcp(http.server.BaseHTTPRequestHandler):
    """The MCP subset run_all needs: initialize, tools/list, tools/call - JSON or SSE."""

    sse = False
    seen: list[dict] = []
    session_header: list[str] = []
    tool_name = "run_workflow"
    fail_tool = False

    def log_message(self, *args: object) -> None:  # silence the default stderr spam
        pass

    def _reply(self, payload: dict) -> None:
        body = json.dumps(payload).encode()
        if self.sse:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(b"event: message\ndata: " + body + b"\n\n")
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:  # noqa: N802 - http.server API
        message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).seen.append(message)
        type(self).session_header.append(self.headers.get("Mcp-Session-Id", ""))
        method, rid = message.get("method"), message.get("id")
        if method == "initialize":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Mcp-Session-Id", "sess-1")
            self.end_headers()
            self.wfile.write(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": rid,
                        "result": {
                            "protocolVersion": "2025-03-26",
                            "serverInfo": {"name": "act-mcp-fake"},
                            "capabilities": {"tools": {}},
                        },
                    }
                ).encode()
            )
            return
        if method == "notifications/initialized":
            self.send_response(202)
            self.end_headers()
            return
        if method == "tools/list":
            schema = {
                "type": "object",
                "properties": {
                    "workspace": {"type": "string"},
                    "workflow": {"type": "string"},
                    "event": {"type": "string"},
                    "dryrun": {"type": "boolean"},
                },
                "required": ["workspace", "workflow"],
            }
            self._reply(
                {
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {
                        "tools": [
                            {"name": "list_workflows", "description": "list"},
                            {
                                "name": self.tool_name,
                                "description": "run one",
                                "inputSchema": schema,
                            },
                        ]
                    },
                }
            )
            return
        if method == "tools/call":
            text = (
                f"ran {message['params']['arguments'].get('workflow')} on "
                f"{message['params']['arguments'].get('workspace')}\n"
                "Job Lint and types succeeded\n"
                "Job Tests and coverage succeeded\n"
            )
            self._reply(
                {
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {
                        "content": [{"type": "text", "text": text}],
                        "isError": bool(self.fail_tool),
                    },
                }
            )
            return
        self._reply({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "no"}})


@pytest.fixture
def act_mcp_server() -> object:
    class Server:
        def __init__(self, handler: type[FakeActMcp]) -> None:
            self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
            self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

        @property
        def url(self) -> str:
            port = self.httpd.server_address[1]
            return f"http://127.0.0.1:{port}/mcp"

        def start(self) -> Server:
            self.thread.start()
            return self

        def stop(self) -> None:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.thread.join(timeout=5)

    servers: list[Server] = []

    def factory(handler: type[FakeActMcp] = FakeActMcp) -> Server:
        handler.seen = []
        handler.session_header = []
        server = Server(handler).start()
        servers.append(server)
        return server

    yield factory

    for server in servers:
        server.stop()


def test_mcp_handshake_and_tool_call(tmp_path: Path, act_mcp_server: object) -> None:
    server = act_mcp_server(FakeActMcp)
    client = rw.McpClient(server.url, timeout=10)
    client.initialize()
    assert client.server_info == "act-mcp-fake"
    assert client.session_id == "sess-1"
    tools = client.list_tools()
    tool = rw.pick_run_tool(tools)
    assert tool["name"] == "run_workflow"
    # The session id from initialize has to ride along on every later request.
    assert FakeActMcp.session_header[1:] == ["sess-1", "sess-1"]
    assert "notifications/initialized" in [m.get("method") for m in FakeActMcp.seen]


def test_mcp_replies_are_parsed_as_json_and_as_sse(tmp_path: Path, act_mcp_server: object) -> None:
    class Sse(FakeActMcp):
        sse = True

    server = act_mcp_server(Sse)
    client = rw.McpClient(server.url, timeout=10)
    client.initialize()
    text, is_error = client.call_tool("run_workflow", {"workspace": "/x", "workflow": "ci.yml"})
    assert is_error is False
    assert "ci.yml" in text and "Lint and types" in text


def test_run_tool_is_picked_from_what_the_server_offers() -> None:
    tools = [{"name": "list_workflows"}, {"name": "run_workflow_local"}]
    assert rw.pick_run_tool(tools)["name"] == "run_workflow_local"
    with pytest.raises(rw.ConfigError, match="ACT_MCP_TOOL"):
        rw.pick_run_tool(tools, wanted="nope")
    with pytest.raises(rw.ConfigError):
        rw.pick_run_tool([])


def test_tool_arguments_follow_the_tools_own_schema(tmp_path: Path) -> None:
    tool = {
        "name": "run_workflow",
        "inputSchema": {"properties": {"repo": {"type": "string"}, "workflow": {"type": "string"}}},
    }
    args = rw.build_tool_args(tool, tmp_path, "ci.yml", [], dryrun=False)
    # Only what the schema declares: `event` is not in this one, so it is not sent.
    assert args == {"repo": str(tmp_path), "workflow": "ci.yml"}
    assert "dryrun" not in args and "job" not in args, "not in the schema, so not sent"

    args = rw.build_tool_args(
        {"name": "x", "inputSchema": {"properties": {}}}, tmp_path, "ci.yml", ["test"], True
    )
    assert args == {}, "an empty schema sends nothing it did not ask for"


def test_act_mcp_args_json_is_the_escape_hatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(
        "ACT_MCP_ARGS_JSON",
        json.dumps({"repoRoot": "{workspace}", "wf": "{workflow}", "hard": {"a": 1}}),
    )
    args = rw.build_tool_args({"name": "x"}, tmp_path, "benchmark.yml", [], dryrun=True)
    assert args["repoRoot"] == str(tmp_path)
    assert args["wf"] == "benchmark.yml"
    assert args["hard"] == {"a": 1}


def test_act_mcp_over_http_runs_both_workflows(
    tmp_path: Path, act_mcp_server: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End to end through MCP: per-job verdicts, exit 0, one call per workflow."""
    workspace = make_workspace(tmp_path, 'echo "ok"\n')
    server = act_mcp_server(FakeActMcp)
    jobs = rw.load_jobs(rw.discover_workflows(workspace))
    log_dir = workspace / ".ci/logs"
    args = rw.parser().parse_args([])
    results = rw.run_with_mcp(server.url, workspace, {j.workflow: [j] for j in jobs}, log_dir, args)
    assert [r.status for r in results] == [rw.PASS]
    assert "act-mcp" in results[0].detail
    called = [m for m in FakeActMcp.seen if m.get("method") == "tools/call"]
    assert len(called) == 1
    assert called[0]["params"]["arguments"]["workflow"] == "fake.yml"
    assert "ran fake.yml" in (log_dir / "fake.log").read_text(encoding="utf-8")


def test_act_mcp_tool_error_is_a_failed_job(
    tmp_path: Path, act_mcp_server: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Broken(FakeActMcp):
        fail_tool = True

    workspace = make_workspace(tmp_path)
    server = act_mcp_server(Broken)
    jobs = rw.load_jobs(rw.discover_workflows(workspace))
    args = rw.parser().parse_args([])
    results = rw.run_with_mcp(
        server.url,
        workspace,
        {j.workflow: [j] for j in jobs},
        workspace / ".ci/logs",
        args,
    )
    assert [r.status for r in results] == [rw.FAIL]


# ---------------------------------------------------------------------------------------
# runner precedence
# ---------------------------------------------------------------------------------------


def test_act_mcp_wins_over_plain_act(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("ACT_MCP_BIN", str(fake_act_script(tmp_path)))
    monkeypatch.setenv("ACT_BIN", "/usr/bin/act")
    runner = rw.detect_runner(REPO)
    assert runner.kind == "act-mcp"
    assert "cli" in runner.detail


def test_act_mcp_http_is_used_when_there_is_no_cli(
    tmp_path: Path, act_mcp_server: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ACT_MCP_BIN", raising=False)
    monkeypatch.setenv("ACT_MCP_URL", act_mcp_server(FakeActMcp).url)
    runner = rw.detect_runner(tmp_path)
    assert runner.kind == "act-mcp"
    assert runner.detail.startswith("mcp http://127.0.0.1")


def test_unreachable_act_mcp_url_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("ACT_MCP_BIN", raising=False)
    monkeypatch.setenv("ACT_MCP_URL", "http://127.0.0.1:1/mcp")
    # An unreachable runner must not become a silent pass: either it raises when required or
    # it says out loud that it is falling back.
    with pytest.raises(rw.ConfigError, match="not reachable"):
        rw.detect_runner(tmp_path, requested="act-mcp")
    runner = rw.detect_runner(tmp_path)
    assert runner.kind == "local"
    assert "not reachable" in capsys.readouterr().err


def test_url_is_read_from_pi_mcp_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ACT_MCP_BIN", raising=False)
    monkeypatch.delenv("ACT_MCP_URL", raising=False)
    (tmp_path / ".pi").mkdir()
    (tmp_path / ".pi/mcp.json").write_text(
        json.dumps({"mcpServers": {"act-mcp": {"url": "http://localhost:1/mcp"}}}), encoding="utf-8"
    )
    assert rw.mcp_url_from_config(tmp_path) == "http://localhost:1/mcp"
    assert rw.detect_runner(tmp_path).kind == "local"  # unreachable -> fallback


def test_require_mcp_refuses_to_fall_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    make_workspace(tmp_path)
    monkeypatch.delenv("ACT_MCP_BIN", raising=False)
    monkeypatch.setenv("ACT_MCP_URL", "http://127.0.0.1:1/mcp")
    with pytest.raises(rw.ConfigError, match="act-mcp"):
        rw.detect_runner(tmp_path, require_mcp=True)
    assert run_main("--workspace", str(tmp_path), "--require-mcp") == 3


def test_plain_act_is_used_when_act_mcp_is_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    act = tmp_path / "act"
    act.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    act.chmod(0o755)
    monkeypatch.delenv("ACT_MCP_BIN", raising=False)
    monkeypatch.setenv("ACT_MCP_URL", "")
    monkeypatch.setenv("ACT_BIN", str(act))
    assert rw.detect_runner(tmp_path).kind == "act"


# -- the daemon act needs (docs/ci.md 3, 3.1: a container without the socket mounted) ----------


def stub_act(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`act` on PATH and no act-mcp, so the act runner is the one that gets chosen."""
    act = tmp_path / "act"
    act.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    act.chmod(0o755)
    monkeypatch.delenv("ACT_MCP_BIN", raising=False)
    monkeypatch.setenv("ACT_MCP_URL", "")
    monkeypatch.setenv("ACT_BIN", str(act))


def test_act_without_a_daemon_says_so(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An act with no engine is not a slow runner, it is one that cannot start a job.

    The dev container's case (`mini-hv3.8`): act is installed, `/var/run/docker.sock` is not
    mounted, and the honest answer belongs next to the runner name rather than 40 seconds later
    in an act log nobody recognises.
    """
    stub_act(tmp_path, monkeypatch)
    monkeypatch.setenv("DOCKER_HOST", f"unix://{tmp_path}/no-such-daemon.sock")
    ok, how = rw.docker_daemon()
    assert not ok and "DOCKER_HOST" in how
    runner = rw.detect_runner(tmp_path)
    assert runner.kind == "act" and runner.notes(), "the caveat went unsaid"
    assert "container engine" in runner.notes()[0]


def test_act_with_a_reachable_daemon_says_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A caveat that prints in the good case is a caveat nobody reads."""
    import socket as _socket

    sock_path = tmp_path / "docker.sock"
    server = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
    server.bind(str(sock_path))
    server.listen(1)
    try:
        stub_act(tmp_path, monkeypatch)
        monkeypatch.setenv("DOCKER_HOST", f"unix://{sock_path}")
        assert rw.docker_daemon()[0] is True
        assert rw.detect_runner(tmp_path).notes() == []
    finally:
        server.close()


def test_a_remote_docker_host_is_believed_not_probed(monkeypatch: pytest.MonkeyPatch) -> None:
    """`--list` must not make a network call, and must not need a daemon to exist either."""
    monkeypatch.setenv("DOCKER_HOST", "tcp://nowhere.invalid:2375")
    ok, how = rw.docker_daemon()
    assert ok and "not probed" in how


def test_list_reports_the_missing_engine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`run_all.sh --list` inside a container with no socket: the workflows, and the note."""
    workspace = make_workspace(tmp_path)
    stub_act(tmp_path, monkeypatch)
    monkeypatch.setenv("DOCKER_HOST", f"unix://{tmp_path}/absent.sock")
    assert run_main("--workspace", str(workspace), "--list", "--no-record") == 0
    out = capsys.readouterr().out
    assert "runner    act" in out, out
    assert "note      act needs a container engine" in out, out


def fake_act_script(tmp_path: Path) -> Path:
    script = tmp_path / "act-mcp-fake"
    script.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    script.chmod(0o755)
    return script


def test_act_mcp_cli_output_becomes_per_job_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fake CLI prints act-shaped lines; run_all has to turn them into verdicts."""
    workspace = make_workspace(tmp_path)
    (workspace / ".github/workflows/ci.yml").write_text(
        (workspace / ".github/workflows/fake.yml").read_text(encoding="utf-8"), encoding="utf-8"
    )
    (workspace / ".github/workflows/fake.yml").unlink()
    script = tmp_path / "act-mcp"
    script.write_text(
        "#!/usr/bin/env bash\necho \"argv: $*\"\necho 'Job Fake job succeeded'\nexit 0\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    monkeypatch.setenv("ACT_MCP_BIN", str(script))
    code = run_main("--workspace", str(workspace))
    assert code == 0
    data = summary_of(workspace / ".ci")
    assert data["runner"] == "act-mcp"
    assert [j["status"] for j in data["jobs"]] == ["pass"]
    assert "argv: run" in (workspace / ".ci/logs/ci.log").read_text(encoding="utf-8")


def test_act_mcp_cli_failure_is_a_failed_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = make_workspace(tmp_path)
    script = tmp_path / "act-mcp"
    script.write_text("#!/usr/bin/env bash\necho 'Job Fake job failed'\nexit 1\n", encoding="utf-8")
    script.chmod(0o755)
    monkeypatch.setenv("ACT_MCP_BIN", str(script))
    assert run_main("--workspace", str(workspace)) == 1
    assert summary_of(workspace / ".ci")["result"] == "FAILED"


def test_act_mcp_cli_call_shape_is_configurable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`$ACT_MCP_CLI_ARGS` restates the call for other builds; an unknown placeholder survives."""
    workspace = make_workspace(tmp_path)
    script = tmp_path / "act-mcp"
    script.write_text(
        '#!/usr/bin/env bash\nprintf "%s\\n" "$@"\necho "Job Fake job succeeded"\n',
        encoding="utf-8",
    )
    script.chmod(0o755)
    monkeypatch.setenv("ACT_MCP_BIN", str(script))
    monkeypatch.setenv(
        "ACT_MCP_CLI_ARGS",
        "run --root {workspace} --wf {workflow} {dryrun} --keep {unknown}",
    )
    assert run_main("--workspace", str(workspace), "--dryrun") == 0
    log = (workspace / ".ci/logs/fake.log").read_text(encoding="utf-8")
    assert f"--root {workspace}" in log
    assert "--wf fake.yml" in log and "--dryrun" in log
    assert "--keep {unknown}" in log, "an unsubstiuted placeholder must survive, not crash"


# ---------------------------------------------------------------------------------------
# the local fallback
# ---------------------------------------------------------------------------------------


def test_local_fallback_runs_the_steps_and_passes(tmp_path: Path) -> None:
    workspace = make_workspace(tmp_path, 'echo "from the job"\n')
    assert run_main("--workspace", str(workspace), "--runner", "local") == 0
    data = summary_of(workspace / ".ci")
    assert data["result"] == "OK"
    assert [j["status"] for j in data["jobs"]] == ["pass"]
    log = (workspace / ".ci/logs/fake__Fake-job.log").read_text(encoding="utf-8")
    assert "from the job" in log
    assert "[skip] actions/checkout@v4" in log  # reported, not silently dropped


def test_local_fallback_reports_a_failing_job(tmp_path: Path) -> None:
    workspace = make_workspace(tmp_path, 'echo "boom" > /dev/null\nexit 3\n')
    assert run_main("--workspace", str(workspace), "--runner", "local") == 1
    data = summary_of(workspace / ".ci")
    assert data["result"] == "FAILED"
    job = data["jobs"][0]
    assert job["status"] == "fail" and "exited 3" in job["detail"]


def test_local_fallback_runs_the_always_steps_after_a_failure(tmp_path: Path) -> None:
    """`if: always()` is honoured locally, because that is where the report blocks live.

    Actions keeps running a step whose `if: always()` after the job went red (mini-hv3.9 puts the
    coverage and benchmark summary blocks behind exactly that), and the local fallback used to stop
    at the first failure - so `make ci` printed those blocks on precisely the runs that did not
    need explaining, and stayed silent on the ones somebody was reading. The verdict is unchanged:
    the job is still the first failure's, and every ordinary step after it is still skipped.
    """
    workspace = make_workspace(tmp_path, 'echo "before the failure"\nexit 3')
    workflow = workspace / ".github/workflows/fake.yml"
    workflow.write_text(
        workflow.read_text(encoding="utf-8")
        + """      - name: report block
        if: always()
        run: echo "the number from the red run"
      - name: an ordinary step after the failure
        run: echo "must not run"
""",
        encoding="utf-8",
    )
    assert run_main("--workspace", str(workspace), "--runner", "local") == 1
    job = summary_of(workspace / ".ci")["jobs"][0]
    assert job["status"] == "fail" and "exited 3" in job["detail"], job
    log = (workspace / ".ci/logs/fake__Fake-job.log").read_text(encoding="utf-8")
    assert "the number from the red run" in log, log
    assert "must not run" not in log, log
    assert "[skip] an ordinary step after the failure" in log, log


def test_local_fallback_refuses_a_hardware_labelled_job(tmp_path: Path) -> None:
    """A udev/USB job is not runnable here and must read as skipped, never as green."""
    workspace = make_workspace(tmp_path)
    workflow = workspace / ".github/workflows/fake.yml"
    workflow.write_text(
        workflow.read_text(encoding="utf-8").replace("ubuntu-latest", "[self-hosted, usb, udev]"),
        encoding="utf-8",
    )
    assert run_main("--workspace", str(workspace), "--runner", "local") == 0
    data = summary_of(workspace / ".ci")
    assert data["jobs"][0]["status"] == "skipped"
    assert "usb" in data["jobs"][0]["detail"]


def test_local_fallback_collapses_a_python_matrix(tmp_path: Path) -> None:
    """One interpreter here, three containers under act: one run, the rest said skipped."""
    workspace = make_workspace(tmp_path, "true\n")
    workflow = workspace / ".github/workflows/fake.yml"
    workflow.write_text(
        workflow.read_text(encoding="utf-8")
        .replace(
            "    name: Fake job\n",
            "    name: Fake job\n"
            "    strategy:\n"
            "      matrix:\n"
            "        python-version: ['3.11', '3.12']\n",
        )
        .replace("        run: |", "        run: |\n          true # matrix"),
        encoding="utf-8",
    )
    assert run_main("--workspace", str(workspace), "--runner", "local") == 0
    statuses = [j["status"] for j in summary_of(workspace / ".ci")["jobs"]]
    assert statuses.count("pass") == 1 and statuses.count("skipped") == 1


def test_step_condition_evaluates_the_expressions_the_workflows_use(tmp_path: Path) -> None:
    job = rw.Job("ci.yml", "test", "Test", ["ubuntu-latest"], {"python-version": "3.12"}, {})
    assert rw._step_condition("always()", job, tmp_path)[0] is True
    assert rw._step_condition("failure()", job, tmp_path)[0] is False
    assert rw._step_condition("${{ matrix.python-version == '3.12' }}", job, tmp_path)[0] is True
    assert rw._step_condition("${{ matrix.python-version == '3.9' }}", job, tmp_path)[0] is False
    (tmp_path / "coverage.xml").write_text("x", encoding="utf-8")
    assert rw._step_condition("hashFiles('coverage.xml')", job, tmp_path)[0] is True
    assert rw._step_condition("hashFiles('nope.*')", job, tmp_path)[0] is False
    # Something this simple evaluator cannot know: run the step, and say the verdict is unsure.
    decide, why = rw._step_condition("needs.foo.outputs.bar == 'yes'", job, tmp_path)
    assert decide is None and "not evaluated" in why


def test_substitute_expands_matrix_and_env(tmp_path: Path) -> None:
    job = rw.Job(
        "ci.yml", "test", "Test", ["ubuntu-latest"], {"python-version": "3.12"}, {}, {"FOO": "bar"}
    )
    assert rw._substitute("UV_PYTHON=${{ matrix.python-version }} ${{ env.FOO }}", job) == (
        "UV_PYTHON=3.12 bar"
    )


# ---------------------------------------------------------------------------------------
# the entry point and the hook that calls it
# ---------------------------------------------------------------------------------------


def test_run_all_sh_is_a_thin_wrapper_around_the_runner() -> None:
    text = RUN_ALL.read_text(encoding="utf-8")
    assert "run_workflows.py" in text
    assert "--workspace" in text
    assert "--dryrun" in text and "--workflow" in text and "--require-mcp" in text
    assert RUN_ALL.stat().st_mode & 0o111, "scripts/ci/run_all.sh must be executable"


def test_run_all_sh_reports_every_workflow_of_this_repository(tmp_path: Path) -> None:
    """`--list` on the real repo: the coverage, benchmark and release jobs, all named."""
    proc = subprocess.run(
        ["bash", str(RUN_ALL), "--list"],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "ci.yml" in proc.stdout and "benchmark.yml" in proc.stdout
    assert "Tests and coverage" in proc.stdout and "Benchmark" in proc.stdout
    assert "release.yml" in proc.stdout and "Gate, build and publish" in proc.stdout


def test_ci_workflow_keeps_the_runner_wiring_visible() -> None:
    """`ci.yml` proves the wiring on every run: `run_all.sh --list` parses, but runs nothing.

    Without it a broken hook stays invisible until someone pushes something the local run
    would have caught.
    """
    text = (REPO / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "bash scripts/ci/run_all.sh --list" in text


def test_ci_dir_is_gitignored() -> None:
    """The scratch directory is scratch - with one committed exception.

    `.ci/*` rather than `.ci/` so that `.ci/audit-ignore.toml` (mini-hv3.4) can be un-ignored:
    git cannot re-include a file whose parent directory is excluded, and an audit exception list
    nobody can `git log` is not an exception list.
    """
    ignored = [
        line.strip() for line in (REPO / ".gitignore").read_text(encoding="utf-8").splitlines()
    ]
    assert ".ci/*" in ignored or ".ci/" in ignored
    assert "!.ci/audit-ignore.toml" in ignored, (
        "the audit's exception file has to be committed: un-ignore it here"
    )
    assert "mact.log" in ignored


def test_hook_source_calls_run_all(tmp_path: Path) -> None:
    text = HOOK_SRC.read_text(encoding="utf-8")
    assert "scripts/ci/run_all.sh" in text
    assert "MACT_HOOK" in text, "there has to be a documented way to skip one commit"


def test_installer_installs_a_working_hook(tmp_path: Path) -> None:
    """A real `git init`, a real install, a real commit: the hook must fire."""
    repo = tmp_path / "repo"
    for rel in (
        "scripts/ci/run_all.sh",
        "scripts/ci/run_workflows.py",
        "scripts/dev/post-commit",
        "scripts/dev/install-hooks.sh",
    ):
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((REPO / rel).read_bytes())
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    env = {**os.environ, "HOME": str(tmp_path)}
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True, env=env
    )
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True, env=env)
    proc = subprocess.run(
        ["bash", str(repo / "scripts/dev/install-hooks.sh")],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    hook = repo / ".git/hooks/post-commit"
    assert hook.stat().st_mode & 0o111
    assert "run_all.sh" in hook.read_text(encoding="utf-8")
    # And idempotent: installing twice still reports "current", not "stale".
    status = subprocess.run(
        ["bash", str(repo / "scripts/dev/install-hooks.sh"), "--status"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )
    assert status.returncode == 0 and "current" in status.stdout, status.stdout
    # A commit with the hook installed must not explode (it is skipped here, not run).
    commit = subprocess.run(
        ["git", "-C", str(repo), "commit", "--allow-empty", "-q", "-m", "hook fires"],
        capture_output=True,
        text=True,
        check=True,
        env={**env, "MACT_HOOK": "0"},
    )
    assert commit.returncode == 0
    assert (
        "skipped"
        in subprocess.run(
            [str(hook)],
            cwd=repo,
            capture_output=True,
            text=True,
            check=True,
            env={**env, "MACT_HOOK": "0"},
        ).stdout
    )


# ---------------------------------------------------------------------------------------
# docs
# ---------------------------------------------------------------------------------------


def test_docs_ci_md_covers_act_usage() -> None:
    text = DOCS.read_text(encoding="utf-8")
    lowered = text.lower()
    for needed in (
        "scripts/ci/run_all.sh",
        "act-mcp",
        "docker",
        "--dryrun",
        "--workflow",
        "install-hooks.sh",
        "udev",
        "label",
        ".ci/",
    ):
        assert needed.lower() in lowered, f"docs/ci.md does not mention {needed}"


def test_docs_ci_md_documents_the_exit_codes_and_the_mact_history() -> None:
    text = DOCS.read_text(encoding="utf-8")
    assert "mact.log" in text, "the no-.github refusal is worth writing down"
    for code in ("`0`", "`1`", "`2`", "`3`"):
        assert code in text, f"docs/ci.md does not document exit code {code}"


def test_docs_ci_md_documents_the_engine_note() -> None:
    """The sentence the runner prints is the sentence the document carries (§3, §3.1)."""
    text = DOCS.read_text(encoding="utf-8")
    assert "act needs a container engine" in text, (
        "docs/ci.md does not carry the note `run_all.sh` prints next to an act runner with no "
        "daemon - which is what a container without /var/run/docker.sock mounts"
    )


def test_makefile_exposes_ci_and_hooks() -> None:
    make = (REPO / "Makefile").read_text(encoding="utf-8")
    assert "run_all.sh" in make
    assert "install-hooks.sh" in make
