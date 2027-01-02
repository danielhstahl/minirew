#!/usr/bin/env python3
"""Run this repository's GitHub Actions workflows after every commit - through act-mcp.

The project rule this implements: *if an MCP action runner exists, run the coverage and the
benchmark workflows after every commit*.  ``scripts/ci/run_all.sh`` is the entry point (and
``make ci``), ``scripts/dev/install-hooks.sh`` wires it into a post-commit hook.

Runner selection (first one that works wins, ``--runner`` forces one):

1. ``act-mcp`` as a CLI       - ``$ACT_MCP_BIN``, else ``act-mcp``/``mact`` on PATH
2. ``act-mcp`` over MCP/HTTP  - ``$ACT_MCP_URL``, else the ``act-mcp`` entry in ``.pi/mcp.json``
3. ``act`` (nektos/act)       - plain local act
4. ``local``                  - run each job's ``run:`` steps on this host, no containers

(4) exists because act needs a docker daemon and - for the USB/udev-touching steps - a real
device; a machine without docker still gets an honest verdict for both workflows instead of
a silent no-op.  It is a fallback, not a replacement: no isolation, no other Python versions,
and ``uses:`` steps it cannot emulate are reported as ``skipped`` with a reason.

Everything writes to ``.ci/`` (gitignored): one log per job, ``.ci/summary.json`` with the
per-job verdicts, ``.ci/last-run.json`` as the heartbeat (which commit this run checked, on
which runner, with what result and how long it took - ``scripts/ci/hook_status.sh`` reads
it), and ``.ci/artifacts/`` for what an ``upload-artifact`` step would have
uploaded.  The exit code is the point: **0** everything passed, **1** something failed,
**2** the workspace is not runnable (the ``mact.log`` "no ``.github`` directory" case),
**3** the required act-mcp runner is not reachable (``--require-mcp``).

Useful with: ``--list`` (what would run, on which runner), ``--dryrun``, ``--workflow ci``
(one workflow only), ``--job test``.  ``--no-record`` / ``MINIREW_HEARTBEAT=0`` runs without
writing the heartbeat.

Nothing here reimplements Actions: this only *launches* the two workflows that
``.github/workflows/*.yml`` declare, and those delegate to ``scripts/ci/*.sh`` like every
other job in this repository.
"""

from __future__ import annotations

import argparse
import fnmatch
import glob
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]

# The wording act-mcp itself used when this repo had no .github (see mact.log); kept as the
# message of ConfigError so a broken workspace reads the same way from every tool.
WORKSPACE_HINT = "point --workspace at the repository root that contains .github/workflows/*.yml"

PASS, FAIL, SKIPPED = "pass", "fail", "skipped"

#: ``runs-on`` values the local fallback can actually serve.  Anything else (self-hosted,
#: hardware, udev/USB labels) is reported skipped - under act those need --self-hosted or a
#: --platform mapping, and under --dryrun act only plans them.
LOCAL_RUNS_ON = {"ubuntu-latest", "ubuntu-24.04", "ubuntu-22.04", "ubuntu-latest-16-core"}

#: act-mcp argument names, best guess first.  The real surface is read from the tool's
#: inputSchema at runtime; these are only used to pick which schema key means what.
ARG_KEYS = {
    "workspace": (
        "workspace",
        "workspace_path",
        "repo",
        "repo_path",
        "project",
        "directory",
        "path",
    ),
    "workflow": ("workflow", "workflow_file", "workflow_path", "file", "workflow_name"),
    "event": ("event", "trigger", "on"),
    "job": ("job", "job_id", "job_name", "jobs"),
    "dryrun": ("dryrun", "dry_run", "dry", "plan_only"),
}

DEFAULT_TIMEOUT = float(os.environ.get("CI_JOB_TIMEOUT", "1800"))


class ConfigError(RuntimeError):
    """The workspace or the requested runner cannot be used at all (exit 2/3)."""


# ---------------------------------------------------------------------------------------
# results
# ---------------------------------------------------------------------------------------


@dataclass
class JobResult:
    """One job (or one whole workflow, for the runners that cannot report per job)."""

    workflow: str
    job: str
    status: str
    detail: str = ""
    seconds: float = 0.0
    log: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "workflow": self.workflow,
            "job": self.job,
            "status": self.status,
            "detail": self.detail,
            "seconds": round(self.seconds, 2),
            "log": self.log,
        }


@dataclass
class Runner:
    """Which action runner we settled on, and why."""

    kind: str  # act-mcp | act | local
    detail: str = ""
    argv: list[str] = field(default_factory=list)
    caveat: str = ""

    def label(self) -> str:
        return f"{self.kind} ({self.detail})" if self.detail else self.kind

    def notes(self) -> list[str]:
        """Anything worth saying *next to* the runner name - a caveat, never a failure."""
        return [self.caveat] if self.caveat else []


# ---------------------------------------------------------------------------------------
# the workflows
# ---------------------------------------------------------------------------------------


def discover_workflows(root: Path) -> list[Path]:
    """Every ``.github/workflows/*.yml`` in the repo, sorted.

    This is the check whose absence produced ``mact.log``: without ``.github`` act-mcp
    refuses the workspace, so say so with the same hint rather than a stack trace.
    """
    gh = root / ".github"
    if not gh.is_dir():
        raise ConfigError(
            f"workspace {root} has no `.github` directory, so there are no GitHub Actions "
            f"workflows to run\n  fix: {WORKSPACE_HINT}"
        )
    found = sorted(p for ext in ("yml", "yaml") for p in (gh / "workflows").glob(f"*.{ext}"))
    if not found:
        raise ConfigError(
            f"{gh / 'workflows'} exists but holds no workflow files\n  fix: {WORKSPACE_HINT}"
        )
    return found


def workflow_name(path: Path) -> str:
    return path.name


def workflow_matches(path: Path, wanted: str) -> bool:
    """``ci``, ``ci.yml`` and ``.github/workflows/ci.yml`` all select ci.yml."""
    return wanted in (path.name, path.stem, str(path)) or fnmatch.fnmatch(path.name, wanted)


def load_workflow(path: Path) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: not a mapping")
    return data


def expand_matrix(job: dict[str, Any]) -> list[dict[str, str]]:
    """Matrix rows this job runs as - Actions semantics, reduced to what we can honour.

    A product over the list-valued axes, minus ``exclude``, plus ``include`` (merged into
    matching rows, otherwise appended).  ``include`` entries that introduce a new axis value
    create a row, which is the part people actually use.
    """
    strategy = job.get("strategy") or job.get("matrix") or {}
    matrix = strategy.get("matrix") or {}
    axes = {
        k: v for k, v in matrix.items() if isinstance(v, list) and k not in ("include", "exclude")
    }
    if not axes:
        rows: list[dict[str, str]] = [{}]
    else:
        rows = [{}]
        for key, values in axes.items():
            rows = [{**row, key: value} for row in rows for value in values]

    def row_matches(row: dict[str, str], probe: dict[str, Any]) -> bool:
        return all(str(row.get(k)) == str(v) for k, v in probe.items() if k in axes)

    for probe in matrix.get("exclude") or []:
        rows = [row for row in rows if not row_matches(row, probe)]

    for probe in matrix.get("include") or []:
        known = {k: v for k, v in probe.items() if k in axes}
        if known and any(row_matches(row, known) for row in rows):
            for row in rows:
                if row_matches(row, known):
                    row.update({k: str(v) for k, v in probe.items()})
        else:
            rows.append({k: str(v) for k, v in probe.items()})
    return rows or [{}]


@dataclass
class Job:
    """A job as it will actually run: one matrix row each."""

    workflow: str
    job_id: str
    name: str
    runs_on: list[str]
    matrix: dict[str, str]
    steps: list[dict[str, Any]]
    env: dict[str, Any] = field(default_factory=dict)
    if_expr: str = ""

    @property
    def label(self) -> str:
        if self.matrix:
            row = ", ".join(f"{k}={v}" for k, v in sorted(self.matrix.items()))
            return f"{self.name} ({row})"
        return self.name

    @property
    def label_slug(self) -> str:
        """A filesystem-safe form of :attr:`label`, for log file names."""
        return re.sub(r"[^A-Za-z0-9._-]+", "-", self.label)


def load_jobs(paths: list[Path]) -> list[Job]:
    """Every job of every workflow, expanded over its matrix."""
    jobs: list[Job] = []
    for path in paths:
        data = load_workflow(path)
        for job_id, job in (data.get("jobs") or {}).items():
            job = job or {}
            steps = [s for s in (job.get("steps") or []) if isinstance(s, dict)]
            runs_on = job.get("runs-on") or job.get("runs_on") or "ubuntu-latest"
            if not isinstance(runs_on, list):
                runs_on = [str(runs_on)]
            env = {**(data.get("env") or {}), **(job.get("env") or {})}
            for row in expand_matrix(job):
                jobs.append(
                    Job(
                        workflow=workflow_name(path),
                        job_id=str(job_id),
                        name=str(job.get("name") or job_id),
                        runs_on=[str(x) for x in runs_on],
                        matrix=row,
                        steps=steps,
                        env=env,
                        if_expr=str(job.get("if") or ""),
                    )
                )
    return jobs


def select(jobs: list[Job], workflows: list[str], only: list[str]) -> list[Job]:
    """Filter by workflow (``--workflow``, repeatable) and job id/name (``--job``)."""
    out = jobs
    if workflows:
        out = [j for j in out if any(workflow_matches(Path(j.workflow), w) for w in workflows)]
    if only:
        needles = [w.lower() for w in only]
        out = [j for j in out if any(n in j.job_id.lower() or n in j.name.lower() for n in needles)]
    return out


# ---------------------------------------------------------------------------------------
# runner detection
# ---------------------------------------------------------------------------------------


def _expand_env(text: str) -> str:
    return re.sub(
        r"\$\{(\w+)\}", lambda m: os.environ.get(m.group(1), ""), os.path.expandvars(text)
    )


def mcp_url_from_config(root: Path, wanted: str = "act-mcp") -> str:
    """The url of the act-mcp entry in ``.pi/mcp.json`` (or ``""``).

    ``$ACT_MCP_URL`` wins: the project file is gitignored and machine-local, so CI and odd
    layouts override it there instead of editing the config.
    """
    override = os.environ.get("ACT_MCP_URL", "").strip()
    if override:
        return _expand_env(override)
    for cfg in (root / ".pi" / "mcp.json", root / ".pi" / "mcp.yaml"):
        if not cfg.is_file():
            continue
        try:
            if cfg.suffix == ".json":
                data = json.loads(cfg.read_text(encoding="utf-8"))
            else:
                data = yaml.safe_load(cfg.read_text(encoding="utf-8")) or {}
        except (ValueError, yaml.YAMLError, OSError) as exc:
            print(f"note: cannot read {cfg}: {exc}", file=sys.stderr)
            continue
        servers = (data or {}).get("mcpServers") or {}
        for name, entry in servers.items():
            if wanted not in name.lower():
                continue
            url = str((entry or {}).get("url") or "").strip()
            if url:
                return _expand_env(url)
    return ""


def reachable(url: str, timeout: float = 1.0) -> bool:
    """Can we open a TCP connection to the MCP endpoint? (No HTTP request: cheap and quiet.)"""
    parts = urllib.parse.urlparse(url)
    host = parts.hostname
    if not host:
        return False
    port = parts.port or (443 if parts.scheme == "https" else 80)
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def act_mcp_binary() -> str:
    """The act-mcp CLI, or ``""``.  ``$ACT_MCP_BIN`` overrides what is on PATH."""
    env = os.environ.get("ACT_MCP_BIN", "").strip()
    if env:
        found = shutil.which(env) or (env if Path(env).is_file() else "")
        if not found:
            print(f"note: ACT_MCP_BIN={env} not found", file=sys.stderr)
        return found
    for name in ("act-mcp", "mact"):
        found = shutil.which(name)
        if found:
            return found
    return ""


def act_binary() -> str:
    env = os.environ.get("ACT_BIN", "").strip()
    if env:
        return shutil.which(env) or (env if Path(env).is_file() else "")
    return shutil.which("act") or ""


def docker_daemon() -> tuple[bool, str]:
    """Is a docker-compatible daemon reachable?  ``(yes/no, how it was decided)``.

    ``act`` runs every job as a container, so without a daemon it is not a slow runner, it is a
    runner that cannot start one - the case docs/ci.md 3 warns about for a container that has no
    ``/var/run/docker.sock`` mounted (docs/ci.md 3.1, the dev container).  Cheap and local on
    purpose: a socket stat, not ``docker info``, because this is called on the ``--list`` path
    too, where nothing may start a container or wait on a daemon that is not there.
    """
    host = os.environ.get("DOCKER_HOST", "").strip()
    if host:
        if host.startswith("unix://"):
            path = Path(host[len("unix://") :])
            return path.is_socket(), f"$DOCKER_HOST={host}"
        # tcp:// and ssh:// endpoints are the caller's business; probing one is a network call.
        return True, f"$DOCKER_HOST={host} (not probed)"
    candidates = [
        Path("/var/run/docker.sock"),
        Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp")) / "podman" / "podman.sock",
    ]
    for sock in candidates:
        if sock.is_socket():
            return True, f"socket {sock}"
    return (
        False,
        "no docker socket and no $DOCKER_HOST (mount /var/run/docker.sock, or --runner local)",
    )


def act_caveat() -> str:
    """The sentence that goes under a chosen ``act`` runner when its daemon is not there.

    Empty when there is nothing to say.  This is reporting, not policy: the runner is still the
    one that was asked for (``--runner act`` means act), but a box that cannot start a job
    container hears it before act spends a minute saying the same thing less clearly.
    """
    ok, how = docker_daemon()
    if ok:
        return ""
    return f"act needs a container engine and none is reachable here: {how} (docs/ci.md 3)"


def requested_runner(explicit: str = "") -> str:
    """The runner the caller asked for: ``--runner`` wins, then ``$MINIREW_RUNNER``.

    The environment form is what the post-commit hook passes down (and what a test uses to
    pin a runner without restating the whole command line); an empty answer means "auto",
    which is the same thing as asking nothing.
    """
    return (explicit or os.environ.get("MINIREW_RUNNER", "")).strip()


def detect_runner(root: Path, requested: str = "", require_mcp: bool = False) -> Runner:
    """Pick the runner.  act-mcp first, always - that is the rule this file exists for."""
    requested = requested_runner(requested)
    requested = {"mcp": "act-mcp", "mact": "act-mcp", "actmcp": "act-mcp"}.get(requested, requested)
    if requested not in ("", "act-mcp", "act", "local"):
        raise ConfigError(f"--runner must be one of act-mcp, act, local (got {requested!r})")

    if requested in ("", "act-mcp"):
        binary = act_mcp_binary()
        if binary:
            return Runner("act-mcp", f"cli {binary}", [binary])
        url = mcp_url_from_config(root)
        if url:
            if reachable(url):
                return Runner("act-mcp", f"mcp {url}", [url])
            reason = f"configured {url} is not reachable"
        else:
            reason = (
                "none configured: no $ACT_MCP_BIN, no act-mcp/mact on PATH, "
                "no act-mcp url in .pi/mcp.json"
            )
        if requested == "act-mcp" or require_mcp:
            raise ConfigError(
                f"the act-mcp runner is unusable ({reason})\n"
                "  fix: start act-mcp or point ACT_MCP_URL at it; otherwise run with "
                "--runner act or --runner local"
            )
        # Never a silent downgrade: the verdict below came from something else.
        print(f"note: no act-mcp runner available ({reason}); falling back", file=sys.stderr)

    if requested in ("", "act"):
        act = act_binary()
        if act:
            return Runner("act", act, [act], caveat=act_caveat())
        if requested == "act":
            raise ConfigError("no `act` on PATH (fix: install nektos/act, or set ACT_BIN)")

    return Runner("local", f"host {sys.version_info.major}.{sys.version_info.minor}.x")


def _fmt(template: str, **values: str) -> str:
    """``str.format`` that leaves an unknown ``{placeholder}`` alone instead of raising."""

    class Safe(dict[str, str]):
        def __missing__(self, key: str) -> str:
            return "{" + key + "}"

    return template.format_map(Safe(values))


# ---------------------------------------------------------------------------------------
# turning a runner's log into per-job verdicts
# ---------------------------------------------------------------------------------------

#: act prints `Job <name> succeeded|failed|skipped` (logrus) and `✔ Job <name> ...` /
#: `✖ Job <name> (1)` (the fancy renderer); act-mcp forwards whatever act said.
JOB_LINE = re.compile(
    r"(?im)^\s*(?P<mark>[+\-x✗✖✔✓√]|\*+)?\s*\bjob\b\s+(?P<name>.+?)\s*"
    r"(?:\(\d+\)\s*)?(?P<verdict>succeeded|failed|skipped|error|warning)?\s*$"
)


#: however a runner spells the outcome, it lands on PASS / FAIL / SKIPPED.
VERDICT_WORDS = {
    "succeeded": PASS,
    "success": PASS,
    "passed": PASS,
    "ok": PASS,
    "warning": PASS,
    "failed": FAIL,
    "failure": FAIL,
    "errored": FAIL,
    "error": FAIL,
    "skipped": SKIPPED,
    "skipping": SKIPPED,
}


def parse_job_statuses(text: str, jobs: list[Job]) -> dict[str, str]:
    """Map job label -> verdict from a runner's log.  Empty when the log says nothing.

    Unreliable parsing must never invent a pass: an unparsed log falls back to the exit code
    of the whole workflow, applied to every job it should have run.
    """
    by_label: dict[str, str] = {}
    known = {j.name.lower(): j.name for j in jobs}
    known.update({j.job_id.lower(): j.name for j in jobs})
    for match in JOB_LINE.finditer(text):
        verdict = (match.group("verdict") or "").strip().lower()
        raw = match.group("name").strip().strip("'\"")
        if not verdict:
            mark = (match.group("mark") or "").strip()
            verdict = {"✔": PASS, "✓": PASS, "√": PASS, "✖": FAIL, "✗": FAIL, "-": FAIL}.get(
                mark, ""
            )
        verdict = VERDICT_WORDS.get(verdict, verdict)
        if verdict not in (PASS, FAIL, SKIPPED):
            continue
        needle = raw.lower()
        name = known.get(needle)
        if name is None:
            for key, label in known.items():
                if needle.startswith(key):
                    name = label
                    break
        if name is not None:
            by_label[name] = verdict
    return by_label


# ---------------------------------------------------------------------------------------
# minimal streamable-HTTP MCP client (stdlib only)
# ---------------------------------------------------------------------------------------


class McpClient:
    """Just enough MCP over streamable HTTP to list tools and call one.

    Replies arrive as either JSON or ``text/event-stream``; both are handled, as is the
    ``Mcp-Session-Id`` a server hands out at ``initialize``.
    """

    PROTOCOL = "2025-03-26"

    def __init__(self, url: str, timeout: float = 300.0, name: str = "minirew-run-all") -> None:
        self.url = url
        self.timeout = timeout
        self.name = name
        self.session_id = ""
        self._id = 0
        self.server_info = ""

    def _post(self, payload: dict[str, Any], expect_reply: bool = True) -> dict[str, Any] | None:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": self.PROTOCOL,
        }
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        request = urllib.request.Request(
            self.url, data=json.dumps(payload).encode(), headers=headers, method="POST"
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                body = response.read().decode("utf-8", "replace")
                self.session_id = response.headers.get("Mcp-Session-Id", self.session_id)
                ctype = response.headers.get("Content-Type", "")
        except urllib.error.HTTPError as exc:  # a JSON-RPC error still carries a body
            body = exc.read().decode("utf-8", "replace")
            ctype = exc.headers.get("Content-Type", "")
        except OSError as exc:
            raise ConfigError(f"act-mcp {self.url}: {exc}") from exc
        if not expect_reply:
            return None
        for candidate in _jsonrpc_messages(body, ctype):
            if candidate.get("id") == payload.get("id"):
                if candidate.get("error"):
                    err = candidate["error"]
                    raise ConfigError(f"act-mcp {payload.get('method')}: {err}")
                return candidate.get("result") or {}
        raise ConfigError(f"act-mcp sent no reply to {payload.get('method')}")

    def _call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any] | None:
        self._id += 1
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": self._id, "method": method}
        if params is not None:
            payload["params"] = params
        return self._post(payload)

    def initialize(self) -> None:
        result = self._call(
            "initialize",
            {
                "protocolVersion": self.PROTOCOL,
                "capabilities": {},
                "clientInfo": {"name": self.name, "version": "1"},
            },
        )
        self.server_info = str((result or {}).get("serverInfo", {}).get("name", ""))
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"}, expect_reply=False)

    def list_tools(self) -> list[dict[str, Any]]:
        result = self._call("tools/list") or {}
        return list(result.get("tools") or [])

    def call_tool(self, name: str, arguments: dict[str, Any]) -> tuple[str, bool]:
        """Return ``(text, is_error)``; tool errors are answers, not protocol errors."""
        result = self._call("tools/call", {"name": name, "arguments": arguments}) or {}
        chunks = [
            str(block.get("text", ""))
            for block in result.get("content") or []
            if isinstance(block, dict)
        ]
        if result.get("structuredContent"):
            chunks.append(json.dumps(result["structuredContent"], indent=2))
        return "\n".join(chunks), bool(result.get("isError"))


def _jsonrpc_messages(body: str, content_type: str) -> list[dict[str, Any]]:
    """Decode a JSON or SSE body into JSON-RPC messages."""
    if not body.strip():
        return []
    if "text/event-stream" not in content_type:
        try:
            parsed = json.loads(body)
        except ValueError:
            return []
        return parsed if isinstance(parsed, list) else [parsed]
    out: list[dict[str, Any]] = []
    for line in body.splitlines():
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if not data or data == "[DONE]":
            continue
        try:
            out.append(json.loads(data))
        except ValueError:
            continue
    return out


def pick_run_tool(tools: list[dict[str, Any]], wanted: str = "") -> dict[str, Any]:
    """The tool that runs a workflow - by name, because act-mcp's surface varies by build."""
    if not tools:
        raise ConfigError("the act-mcp server exposed no tools")
    names = [str(t.get("name", "")) for t in tools]
    if wanted:
        for tool in tools:
            if str(tool.get("name")) == wanted:
                return tool
        raise ConfigError(f"ACT_MCP_TOOL={wanted!r} not offered; tools are: {', '.join(names)}")
    for pattern in (r"run[_-]?workflow", r"\brun\b.*workflow", r"workflow", r"\brun\b"):
        for tool, name in zip(tools, names, strict=True):
            if re.search(pattern, name, re.I):
                return tool
    raise ConfigError(f"no run-workflow tool among: {', '.join(names)} (set ACT_MCP_TOOL)")


def build_tool_args(
    tool: dict[str, Any], workspace: Path, workflow: str, jobs: list[str], dryrun: bool
) -> dict[str, Any]:
    """Arguments for the run tool, shaped by its own inputSchema.

    Only keys the schema declares are sent; ``$ACT_MCP_ARGS_JSON`` adds/overrides with
    ``{workspace}``, ``{workflow}``, ``{name}`` placeholders (``{name}`` = workflow file
    stem) for whatever that build calls things.
    """
    schema = tool.get("inputSchema") or {}
    props = {str(k): str(v) for k, v in (schema.get("properties") or {}).items()}
    required = [str(k) for k in (schema.get("required") or [])]
    candidates = {**props, **{k: k for k in required}}
    args: dict[str, Any] = {}
    for slot, value in (
        ("workspace", str(workspace)),
        ("workflow", workflow),
        ("event", os.environ.get("ACT_EVENT", "push")),
        ("dryrun", dryrun),
    ):
        for key in ARG_KEYS[slot]:
            if key in candidates:
                if slot == "dryrun" and not dryrun:
                    break
                args[key] = value
                break
    if jobs and len(jobs) == 1:
        for key in ARG_KEYS["job"]:
            if key in candidates:
                args[key] = jobs[0]
                break
    extra = os.environ.get("ACT_MCP_ARGS_JSON", "").strip()
    if extra:
        name = Path(workflow).stem
        for key, value in json.loads(extra).items():
            if isinstance(value, str):
                value = _fmt(value, workspace=str(workspace), workflow=workflow, name=name)
            args[key] = value
    return args


# ---------------------------------------------------------------------------------------
# runners
# ---------------------------------------------------------------------------------------


def _rel(path: Path | str) -> str:
    """Repo-relative path: the table and summary.json read the same on any machine."""
    try:
        return os.path.relpath(str(path), str(ROOT))
    except ValueError:  # different drive, exotic path
        return str(path)


def _tail(text: str, lines: int = 12) -> str:
    keep = [ln for ln in text.strip().splitlines() if ln.strip()]
    return " | ".join(keep[-lines:])[:600]


def _apply_verdicts(
    workflow: str,
    jobs: list[Job],
    log_path: Path,
    text: str,
    returncode: int,
    seconds: float,
    runner: str,
) -> list[JobResult]:
    """Per-job pass/fail from a runner log, with the exit code as the backstop."""
    statuses = parse_job_statuses(text, jobs)
    results: list[JobResult] = []
    for job in jobs:
        status = statuses.get(job.name)
        detail = f"{runner}"
        if status is None:
            status = PASS if returncode == 0 else FAIL
            detail += ", verdict from the workflow exit code"
        results.append(
            JobResult(
                workflow=workflow,
                job=job.label,
                status=status,
                detail=detail,
                seconds=seconds,
                log=_rel(log_path),
            )
        )
    if returncode != 0 and all(r.status == PASS for r in results):
        for result in results:
            result.status = FAIL
            result.detail += f", {runner} exit {returncode}"
        if not text.strip():
            for result in results:
                result.detail += " (no output)"
    return results


def run_with_act(
    runner: Runner, kind: str, jobs_by_workflow: dict[str, list[Job]], log_dir: Path, args
) -> list[JobResult]:
    """``act`` directly, or the act-mcp CLI: same argv, one log per workflow."""
    results: list[JobResult] = []
    event = os.environ.get("ACT_EVENT", "push")
    for workflow, jobs in jobs_by_workflow.items():
        argv = list(runner.argv)
        if kind == "act":
            argv += [
                event,
                "--workspace",
                str(ROOT),
                "--workflow",
                str(ROOT / ".github/workflows" / workflow),
            ]
            if args.dryrun:
                argv.append("--dryrun")
            if args.job and len(args.job) == 1:
                argv += ["--job", args.job[0]]
            argv += shlex.split(os.environ.get("ACT_EXTRA_ARGS", ""))
        else:
            # The act-mcp CLI: `run --workspace <root> --workflow <file>` is the shape its
            # own error message implies; $ACT_MCP_CLI_ARGS restates it for other builds.
            template = shlex.split(
                os.environ.get(
                    "ACT_MCP_CLI_ARGS", "run --workspace {workspace} --workflow {workflow}"
                )
            )
            for token in template:
                if token == "{dryrun}":
                    if args.dryrun:
                        argv.append("--dryrun")
                    continue
                argv.append(
                    _fmt(
                        token,
                        workspace=str(ROOT),
                        workflow=workflow,
                        name=Path(workflow).stem,
                        root=str(ROOT),
                    )
                )
            if args.dryrun and "--dryrun" not in argv:
                argv.append("--dryrun")
        log_path = log_dir / f"{Path(workflow).stem}.log"
        argv = [a for a in argv if a]
        results += _spawn(
            argv,
            log_path,
            workflow,
            jobs,
            runner.label(),
        )
    return results


def _spawn(
    argv: list[str], log_path: Path, workflow: str, jobs: list[Job], runner: str
) -> list[JobResult]:
    """Run argv in the repo, log everything, turn the log into per-job verdicts."""
    started = time.time()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    header = f"$ {' '.join(argv)}\n(cwd {ROOT})\n\n"
    with log_path.open("w", encoding="utf-8") as log:
        log.write(header)
        log.flush()
        try:
            proc = subprocess.run(
                argv,
                cwd=str(ROOT),
                stdout=log,
                stderr=subprocess.STDOUT,
                timeout=DEFAULT_TIMEOUT,
                check=False,
            )
            returncode = proc.returncode
        except FileNotFoundError:
            log.write(f"\n{argv[0]}: not found\n")
            returncode = 127
        except subprocess.TimeoutExpired:
            log.write(f"\ntimed out after {DEFAULT_TIMEOUT:.0f}s\n")
            returncode = 124
    text = log_path.read_text(encoding="utf-8", errors="replace")
    return _apply_verdicts(
        workflow, jobs, log_path, text, returncode, time.time() - started, runner
    )


def run_with_mcp(
    url: str,
    workspace: Path,
    jobs_by_workflow: dict[str, list[Job]],
    log_dir: Path,
    args,
) -> list[JobResult]:
    """Call the act-mcp MCP server once per workflow."""
    client = McpClient(url, timeout=min(DEFAULT_TIMEOUT, 1800))
    client.initialize()
    tools = client.list_tools()
    tool = pick_run_tool(tools, os.environ.get("ACT_MCP_TOOL", ""))
    tool_name = str(tool.get("name"))
    print(f"act-mcp: {client.server_info or url} via tool `{tool_name}`")
    results: list[JobResult] = []
    for workflow, jobs in jobs_by_workflow.items():
        tool_args = build_tool_args(
            tool, ROOT, workflow, [j.job_id for j in jobs if args.job], args.dryrun
        )
        log_path = log_dir / f"{Path(workflow).stem}.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        started = time.time()
        request_line = f"tools/call {tool_name} {json.dumps(tool_args)}\n\n"
        try:
            text, is_error = client.call_tool(tool_name, tool_args)
            returncode = 1 if is_error else 0
        except ConfigError as exc:
            text, returncode = f"{request_line}{exc}", 1
        log_path.write_text(request_line + text, encoding="utf-8")
        verdicts = parse_job_statuses(text, jobs)
        results += _apply_verdicts(
            workflow,
            jobs,
            log_path,
            text,
            returncode,
            time.time() - started,
            f"act-mcp tool {tool_name}",
        )
        if not verdicts and text.strip():
            for result in results[-len(jobs) :]:
                result.detail += f"; tail: {_tail(text, 3)}"
    return results


# ---------------------------------------------------------------------------------------
# the local fallback
# ---------------------------------------------------------------------------------------

#: `uses:` steps the local fallback can stand in for, and how.
LOCAL_USES = {
    "actions/checkout": "already checked out: this runs in the working tree",
    "actions/setup-python": "the interpreter is .venv/bin/python (scripts/ci/uv_env.sh)",
    "astral-sh/setup-uv": "uv is on PATH or uv_env.sh falls back to pip",
    "actions/upload-artifact": "copied to .ci/artifacts/",
    # A local run has no runner cache to restore, which is the same state as a runner's first ever
    # job: the step that needs the tree installs it. Nothing to stand in for.
    "actions/cache": "no runner cache here - the step that needs the tree installs it",
}


def _substitute(text: str, job: Job, extra: dict[str, str] | None = None) -> str:
    """Expand ``${{ ... }}`` in a ``run:`` body - the subset the local fallback can know."""
    context: dict[str, str] = {
        "github.sha": os.environ.get("GITHUB_SHA", "local"),
        "github.ref": os.environ.get("GITHUB_REF", "refs/heads/local"),
        "github.run_id": "local",
        "runner.os": "Linux",
    }
    for key, value in (extra or {}).items():
        context[key] = value
    for key, value in job.matrix.items():
        context[f"matrix.{key}"] = str(value)
    for key, value in job.env.items():
        context[f"env.{key}"] = str(value)

    def repl(match: re.Match[str]) -> str:
        key = match.group(1).strip()
        return str(context.get(key, match.group(0)))

    return re.sub(r"\$\{\{\s*([^}]+?)\s*\}\}", repl, text)


def _step_condition(expr: str, job: Job, root: Path) -> tuple[bool | None, str]:
    """``True`` run, ``False`` skip, ``None`` unknown (run it, and say so)."""
    if not expr:
        return True, ""
    body = expr.strip()
    if body.startswith("${{") and body.endswith("}}"):
        body = body[3:-2].strip()
    lowered = body.lower()
    if lowered in ("always()", "success()", "true"):
        return True, ""
    if lowered in ("failure()", "cancelled()", "false"):
        return False, f"`if: {expr}` is false outside a failing run"
    hash_files = re.fullmatch(r"hashFiles\((.*)\)", body, re.I)
    if hash_files:
        patterns = [p.strip().strip("'\"") for p in hash_files.group(1).split(",")]
        hit = any(glob.glob(str(root / p), recursive=True) for p in patterns)
        return hit, f"hashFiles({', '.join(patterns)}) -> {hit}"
    secret = re.fullmatch(r"secrets\.(\w+)\s*(!=|==)\s*''", body, re.I)
    if secret:
        have = bool(os.environ.get(secret.group(1)))
        wanted_true = secret.group(2) == "=="
        return (
            have == wanted_true
        ), f"secret {secret.group(1)} {'is' if have else 'is not'} set locally"
    compare = re.fullmatch(r"([\w.-]+)\s*(==|!=)\s*'?([^']*)'?", body)
    if compare:
        left, op, right = compare.group(1), compare.group(2), compare.group(3)
        value = _substitute("${{ " + left + " }}", job)
        if value != "${{ " + left + " }}":
            equal = value.strip("'\"") == right
            return (equal if op == "==" else not equal), f"{left}={value!r} {op} {right!r}"
    return None, f"`if: {expr}` not evaluated locally"


def _artifact_copy(step: dict[str, Any], root: Path, dest: Path) -> str:
    with_ = step.get("with") or {}
    raw = str(with_.get("path") or with_.get("name") or "")
    copied: list[str] = []
    for pattern in [p.strip() for p in raw.splitlines() if p.strip()]:
        for path in glob.glob(str(root / pattern), recursive=True):
            source = Path(path)
            if not source.is_file():
                continue
            dest.mkdir(parents=True, exist_ok=True)
            target = dest / source.name
            shutil.copyfile(source, target)
            copied.append(target.name)
    return f"copied {len(copied)} file(s) to {dest}" if copied else f"nothing matched {raw!r}"


def run_locally(
    jobs_by_workflow: dict[str, list[Job]], log_dir: Path, dryrun: bool
) -> list[JobResult]:
    """Run each job's ``run:`` steps on this host - no docker, no containers.

    Two things a real runner gives you are missing here, and both are reported rather than
    hidden: ``uses:`` steps this cannot emulate come out ``skipped`` with the reason, and a
    ``python-version`` matrix collapses onto the one interpreter this host has (act would
    start one container per row).
    """
    results: list[JobResult] = []
    python_minor = f"{sys.version_info.major}.{sys.version_info.minor}"
    for workflow, jobs in jobs_by_workflow.items():
        keep = python_matrix_keep(jobs, python_minor)
        for job in jobs:
            log_path = log_dir / f"{Path(workflow).stem}__{job.label_slug}.log"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            started = time.time()
            lines: list[str] = [f"job {job.label} on {', '.join(job.runs_on)}"]

            collapsed = keep.get((job.workflow, job.job_id))
            if collapsed is not None and collapsed is not job:
                lines.append(f"[skip] {reason_python(collapsed, python_minor)}")
                log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
                results.append(
                    JobResult(
                        workflow,
                        job.label,
                        SKIPPED,
                        reason_python(collapsed, python_minor),
                        time.time() - started,
                        _rel(log_path),
                    )
                )
                continue

            status, note = local_serve(job)
            if status != PASS:
                lines.append(f"[skip] {note}")
                log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
                results.append(
                    JobResult(
                        workflow, job.label, status, note, time.time() - started, _rel(log_path)
                    )
                )
                continue
            notes = [note] if note else []

            if dryrun:
                for step in job.steps:
                    if "run" in step:
                        lines.append(f"[dryrun] {_substitute(str(step['run']), job)}")
                log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
                results.append(
                    JobResult(
                        workflow,
                        job.label,
                        SKIPPED,
                        "; ".join(notes + ["planned by --dryrun, nothing executed"]),
                        time.time() - started,
                        _rel(log_path),
                    )
                )
                continue

            status, detail, step_lines = run_job_steps(job, log_path)
            lines += step_lines
            log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            results.append(
                JobResult(
                    workflow,
                    job.label,
                    status,
                    "; ".join(notes + [detail]),
                    time.time() - started,
                    _rel(log_path),
                )
            )
    return results


def python_matrix_keep(jobs: list[Job], python_minor: str) -> dict[tuple[str, str], Job | None]:
    """Which job of each ``python-version`` matrix the local fallback actually runs.

    Only a matrix whose single axis is ``python-version`` is collapsed: a job that also
    matrices on something meaningful (a backend, an OS) still runs every row.
    """
    keep: dict[tuple[str, str], Job | None] = {}
    for job in jobs:
        if set(job.matrix) != {"python-version"}:
            continue
        key = (job.workflow, job.job_id)
        current = keep.get(key)
        if current is None or str(job.matrix["python-version"]) == python_minor:
            keep[key] = job
    return keep


def reason_python(chosen: Job, python_minor: str) -> str:
    return (
        f"matrix row folded into {chosen.label}, which runs on the local {python_minor} "
        "interpreter (act starts one container per Python)"
    )


def run_job_steps(job: Job, log_path: Path) -> tuple[str, str, list[str]]:
    """Every step of one job, in order.  Returns (status, detail, log lines).

    The job's run summary starts empty (``summary_path``): under Actions every step *appends* to
    one document that exists only for this run, and the writers here obey that - ``compare.py``'s
    table and the benchmark trend block are meant to end up in the same page.  Truncating is what
    makes a rerun show this run, rather than this run after last week's.
    """
    lines: list[str] = []
    summary_path = Path(str(log_path) + ".summary")
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    summary_path.write_text("", encoding="utf-8")
    env = {
        **os.environ,
        **{k: _substitute(str(v), job) for k, v in job.env.items()},
        "CI": "true",
        "GITHUB_ACTIONS": "true",
        "GITHUB_OUTPUT": str(log_path) + ".output",
        "GITHUB_STEP_SUMMARY": str(summary_path),
        "GITHUB_SHA": os.environ.get("GITHUB_SHA", "local"),
        "GITHUB_REF": os.environ.get("GITHUB_REF", "refs/heads/local"),
    }
    venv_bin = ROOT / ".venv" / "bin"
    if venv_bin.is_dir():
        env["PATH"] = f"{venv_bin}{os.pathsep}{env.get('PATH', '')}"
    failed: str = ""
    for index, step in enumerate(job.steps, 1):
        name = str(step.get("name") or step.get("uses") or f"step {index}")
        if "uses" in step:
            action = str(step["uses"]).split("@")[0]
            reason = LOCAL_USES.get(action)
            if action == "actions/upload-artifact":
                reason = _artifact_copy(
                    step, ROOT, ROOT / ".ci" / "artifacts" / Path(job.workflow).stem
                )
            if reason is None:
                reason = f"`uses: {step['uses']}` needs a real runner"
            lines.append(f"[skip] {name}: {reason}")
            continue
        if "run" not in step:
            continue
        condition = str(step.get("if") or "")
        if failed and not runs_after_failure(condition):
            # Actions skips the rest of a failed job; the only steps that keep going are the ones
            # whose `if` says so (always(), failure()). This matters for the report steps
            # (mini-hv3.9): the block a reviewer reads is the one from the run that went red, and
            # a local `make ci` that stopped at the failure would not print it.
            lines.append(
                f"[skip] {name}: the job already failed at {failed}; `if: {condition or 'success()'}`"
            )
            continue
        decide, why = _step_condition(condition, job, ROOT)
        if decide is False:
            lines.append(f"[skip] {name}: {why}")
            continue
        body = _substitute(str(step["run"]), job)
        if decide is None and why:
            lines.append(f"[note] {name}: {why}")
        lines.append(f"[run ] {name}: {body}")
        step_log = subprocess.run(  # a workflow step is a shell command, so: a shell
            ["bash", "-eo", "pipefail", "-c", body],
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=DEFAULT_TIMEOUT,
            check=False,
        )
        if step_log.stdout:
            lines.append(step_log.stdout.rstrip())
        if step_log.stderr:
            lines.append(step_log.stderr.rstrip())
        if step_log.returncode != 0:
            lines.append(f"[fail] {name} exited {step_log.returncode}")
            if not failed:
                failed = f"{name} exited {step_log.returncode}"
            continue
        lines.append(f"[ ok ] {name}")
    if summary_path.is_file() and summary_path.stat().st_size:
        lines.append(f"[note] run summary ({summary_path.name}): {summary_path}")
    if failed:
        return FAIL, failed, lines
    return PASS, "all runnable steps passed", lines


def runs_after_failure(condition: str) -> bool:
    """Does this step's `if` survive a failed job?  `always()` and `failure()` do."""
    body = condition.strip()
    if body.startswith("${{") and body.endswith("}}"):
        body = body[3:-2].strip()
    lowered = body.lower()
    return "always()" in lowered or lowered.startswith("failure()") or "!cancelled()" in lowered


def local_serve(job: Job) -> tuple[str, str]:
    """Can the local fallback serve this job at all?  A hardware/self-hosted label says no.

    The second return is a note to carry into the summary - either why the job is not
    runnable here, or that its ``python-version`` row ran on this interpreter instead.
    """
    unsupported = [label for label in job.runs_on if label not in LOCAL_RUNS_ON]
    if unsupported:
        return (
            SKIPPED,
            f"runs-on {unsupported} needs a matching act label / --platform "
            "(a hardware or self-hosted job is not runnable on this host)",
        )
    wanted = str(job.matrix.get("python-version", ""))
    local = f"{sys.version_info.major}.{sys.version_info.minor}"
    if wanted and not local.startswith(wanted):
        return PASS, f"python-version {wanted} ran on the local {local}"
    return PASS, ""


# ---------------------------------------------------------------------------------------
# reporting
# ---------------------------------------------------------------------------------------

COLUMNS = ("WORKFLOW", "JOB", "STATUS", "SECONDS", "DETAIL", "LOG")


def _clip(text: str, cap: int) -> str:
    return text if len(text) <= cap else text[: max(0, cap - 3)] + "..."


def table(results: list[JobResult], clip: int = 68) -> str:
    """The per-job pass/fail table - what the hook prints and a machine can grep for."""
    if not results:
        return "no jobs ran"
    marks = {PASS: "PASS", FAIL: "FAIL", SKIPPED: "SKIP"}
    caps = (24, 46, 6, 7, clip, 44)
    rows = [
        tuple(_clip(str(cell), cap) for cell, cap in zip(row, caps, strict=True))
        for row in (
            (
                r.workflow,
                r.job,
                marks[r.status],
                f"{r.seconds:.1f}",
                r.detail,
                r.log,
            )
            for r in results
        )
    ]
    widths = [
        max(len(str(c)) for c in (COLUMNS[i], *(row[i] for row in rows)))
        for i in range(len(COLUMNS))
    ]

    def fmt(cells: tuple[str, ...]) -> str:
        return "  ".join(str(c).ljust(w) for c, w in zip(cells, widths, strict=True)).rstrip()

    out = [fmt(COLUMNS), "  ".join("-" * w for w in widths)]
    out += [fmt(row) for row in rows]
    return "\n".join(out)


def verdict(results: list[JobResult]) -> tuple[str, str]:
    """``("OK", "2 workflows, N jobs passed")`` or ``("FAILED", ...)``."""
    if not results:
        return "FAILED", "no jobs ran"
    failed = [r for r in results if r.status == FAIL]
    skipped = [r for r in results if r.status == SKIPPED]
    passed = [r for r in results if r.status == PASS]
    workflows = sorted({r.workflow for r in results})
    summary = (
        f"{len(workflows)} workflow(s), {len(passed)} pass, {len(failed)} fail, "
        f"{len(skipped)} skipped"
    )
    if failed:
        return "FAILED", summary + " - " + ", ".join(f"{r.workflow}/{r.job}" for r in failed)
    return "OK", summary


def write_outputs(results: list[JobResult], runner: Runner, ci_dir: Path) -> Path:
    state, summary = verdict(results)
    payload = {
        "runner": runner.kind,
        "runner_detail": runner.detail,
        "result": state,
        "summary": summary,
        "workflows": sorted({r.workflow for r in results}),
        "jobs": [r.as_dict() for r in results],
    }
    ci_dir.mkdir(parents=True, exist_ok=True)
    path = ci_dir / "summary.json"
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return path


# ---------------------------------------------------------------------------------------
# the heartbeat: ".ci/last-run.json" - "was *this commit* checked, and with what result?"
# ---------------------------------------------------------------------------------------

#: The heartbeat's file name inside ``--ci-dir``.  One file, always for the current HEAD:
#: `scripts/ci/hook_status.sh` reads it, so a hook that died or a clone that never installed
#: one leaves an answer behind instead of silence.
HEARTBEAT_NAME = "last-run.json"

#: Who recorded the run.  The hook sets this; anything else is somebody typing `make ci`.
RUN_BY_ENV = "MINIREW_RUN_BY"
#: Set to 0 to keep a run from recording itself (the record is a fact, not a requirement).
HEARTBEAT_ENV = "MINIREW_HEARTBEAT"


def iso(epoch: float) -> str:
    """UTC to the second, ``2026-12-31T05:17:04Z`` - sortable, and readable in a log."""
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def git_head(root: Path) -> tuple[str, str]:
    """``(commit, branch)`` for ``root``; empty strings when there is no commit yet.

    A post-commit hook always has a HEAD, but the runner is also ``make ci`` on a bare
    directory, and a heartbeat that could not name its commit says so by leaving the field
    empty rather than inventing a sha.
    """
    out: list[str] = []
    for args in (["HEAD"], ["--abbrev-ref", "HEAD"]):
        try:
            proc = subprocess.run(
                ["git", "-C", str(root), "rev-parse", *args],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return "", ""
        out.append(proc.stdout.strip() if proc.returncode == 0 else "")
    sha, branch = out[0], out[1]
    return sha, ("" if branch == "HEAD" else branch)


def heartbeat_payload(
    results: list[JobResult],
    runner: Runner,
    *,
    root: Path,
    started: float,
    finished: float,
    exit_code: int,
    requested: str = "",
    require_mcp: bool = False,
    dryrun: bool = False,
) -> dict[str, Any]:
    """The record itself: which commit, which runner, which jobs, how long it took.

    Everything in here is a fact about the run that just happened - including ``runner``,
    which is what makes "it fell back to local" answerable after the fact instead of
    something the operator has to remember.
    """
    state, summary = verdict(results)
    commit, branch = git_head(root)
    counts = {
        status: sum(1 for r in results if r.status == status) for status in (PASS, FAIL, SKIPPED)
    }
    return {
        "schema": 1,
        "commit": commit,
        "short_commit": commit[:12],
        "branch": branch,
        "recorded_by": os.environ.get(RUN_BY_ENV, "").strip() or "run_all",
        "runner": runner.kind,
        "runner_detail": runner.detail,
        "requested_runner": requested,
        "require_mcp": require_mcp,
        "dryrun": dryrun,
        "result": state,
        "summary": summary,
        "counts": {PASS: counts[PASS], FAIL: counts[FAIL], SKIPPED: counts[SKIPPED]},
        "workflows": sorted({r.workflow for r in results}),
        "jobs": [r.as_dict() for r in results],
        "started_at": iso(started),
        "finished_at": iso(finished),
        "duration_seconds": round(max(0.0, finished - started), 2),
        "exit_code": exit_code,
        "workspace": str(root),
        "hostname": socket.gethostname(),
    }


def write_heartbeat(ci_dir: Path, payload: dict[str, Any]) -> Path:
    """Write ``.ci/last-run.json`` - atomically, so a reader never sees half a record.

    The record is written with ``os.replace`` from a private temp file: a run that is killed
    mid-write leaves the previous record intact (stale is fine, half-written is not - a
    reader would call it "no record" and blame the hook).
    """
    ci_dir.mkdir(parents=True, exist_ok=True)
    path = ci_dir / HEARTBEAT_NAME
    tmp = path.with_name(f"{HEARTBEAT_NAME}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path


def record_run(ci_dir: Path, payload: dict[str, Any]) -> tuple[Path | None, str]:
    """Write the heartbeat and *never* raise: ""  or ``(path, "")``.

    The record describes a run that has already been printed. A filesystem that refuses it,
    or a payload that will not serialise, must not change that run's exit code or hide its
    output, so everything here is caught and reported as one line on stderr.
    """
    try:
        return write_heartbeat(ci_dir, payload), ""
    except Exception as exc:  # noqa: BLE001 - a broken heartbeat may never break a run
        print(
            f"note: could not write {HEARTBEAT_NAME}: {type(exc).__name__}: {exc}", file=sys.stderr
        )
        return None, f"{type(exc).__name__}: {exc}"


# ---------------------------------------------------------------------------------------
# entry point
# ---------------------------------------------------------------------------------------


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="scripts/ci/run_all.sh",
        description=__doc__.splitlines()[0],
        epilog="logs and .ci/summary.json go to $CI_DIR (default .ci), which is gitignored",
    )
    p.add_argument(
        "--workflow",
        action="append",
        default=[],
        metavar="NAME",
        help="only this workflow (repeatable): ci, ci.yml, benchmark",
    )
    p.add_argument(
        "--job",
        action="append",
        default=[],
        metavar="NAME",
        help="only jobs matching this job id or name (repeatable)",
    )
    p.add_argument(
        "--runner", default="", help="force act-mcp, act or local (default: first available)"
    )
    p.add_argument(
        "--require-mcp",
        action="store_true",
        help="fail if the act-mcp runner is not usable instead of falling back",
    )
    p.add_argument(
        "--dryrun",
        action="store_true",
        help="plan only: --dryrun for act/act-mcp, nothing executed locally",
    )
    p.add_argument(
        "--list",
        action="store_true",
        help="print the workflows, jobs and the chosen runner, then exit",
    )
    p.add_argument(
        "--ci-dir",
        default=os.environ.get("CI_DIR", ".ci"),
        help="where to put logs and summary.json (default .ci)",
    )
    p.add_argument(
        "--no-record",
        action="store_true",
        help=f"do not write the {HEARTBEAT_NAME} heartbeat for this run (${{{HEARTBEAT_ENV}}}=0 does the same)",
    )
    p.add_argument("--workspace", default=str(ROOT), help=argparse.SUPPRESS)
    return p


def main(argv: list[str] | None = None) -> int:
    started = time.time()
    args = parser().parse_args(argv)
    root = Path(args.workspace).resolve()
    global ROOT  # noqa: PLW0603 - the runners all resolve paths off it
    ROOT = root

    if not (root / ".github").is_dir():
        print(
            f"run_all: {root} has no `.github` directory, so there are no GitHub Actions workflows to run",
            file=sys.stderr,
        )
        print(f"  fix: {WORKSPACE_HINT}", file=sys.stderr)
        return 2

    try:
        paths = discover_workflows(root)
        runner = detect_runner(root, args.runner, args.require_mcp)
    except ConfigError as exc:
        code = 3 if args.require_mcp or args.runner == "act-mcp" else 2
        print(f"run_all: {exc}", file=sys.stderr)
        return code
    ci_dir = root / args.ci_dir
    log_dir = ci_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)

    jobs = select(load_jobs(paths), args.workflow, args.job)
    if not jobs:
        print("run_all: no workflow matched the --workflow/--job filters", file=sys.stderr)
        return 2

    if args.list:
        print(f"workspace {root}")
        print(f"runner    {runner.label()}")
        for note in runner.notes():
            print(f"note      {note}")
        for path in paths:
            print(f"workflow  {path.name}")
        for job in jobs:
            print(f"  job     {job.workflow}  {job.job_id:<12} {job.label}")
        return 0

    print(f"run_all: workspace {root}")
    print(f"run_all: runner {runner.label()}")
    for note in runner.notes():
        print(f"run_all: note {note}")
    print(
        f"run_all: {len(jobs)} job(s) from {len({j.workflow for j in jobs})} workflow(s); logs -> {log_dir}"
    )

    by_workflow: dict[str, list[Job]] = {}
    for job in jobs:
        by_workflow.setdefault(job.workflow, []).append(job)

    try:
        if runner.kind == "act-mcp" and runner.detail.startswith("mcp"):
            results = run_with_mcp(runner.argv[0], root, by_workflow, log_dir, args)
        elif runner.kind == "act-mcp":
            results = run_with_act(runner, "act-mcp", by_workflow, log_dir, args)
        elif runner.kind == "act":
            results = run_with_act(runner, "act", by_workflow, log_dir, args)
        else:
            results = run_locally(by_workflow, log_dir, args.dryrun)
    except ConfigError as exc:
        print(f"run_all: {exc}", file=sys.stderr)
        return 3

    print()
    print(table(results))
    path = write_outputs(results, runner, ci_dir)
    state, summary = verdict(results)
    code = 0 if state == "OK" else 1
    print()
    print(f"run_all: {state} - {summary}")
    print(f"run_all: details in {path}")

    # The heartbeat goes down last: everything the operator and the hook need to see has
    # already been printed, and a record that cannot be written is a note on stderr - never
    # a different exit code for a run that already reported its own verdict.
    if os.environ.get(HEARTBEAT_ENV, "1") != "0" and not args.no_record:
        payload = heartbeat_payload(
            results,
            runner,
            root=root,
            started=started,
            finished=time.time(),
            exit_code=code,
            requested=requested_runner(args.runner),
            require_mcp=args.require_mcp,
            dryrun=args.dryrun,
        )
        heartbeat, why = record_run(ci_dir, payload)
        if heartbeat is not None:
            print(f"run_all: heartbeat -> {heartbeat}")
        elif why:
            print(
                f"run_all: the run is still reported above; only {HEARTBEAT_NAME} failed",
                file=sys.stderr,
            )
    return code


if __name__ == "__main__":
    sys.exit(main())
