"""``POST /api/optimize`` and ``/api/plans`` - the optimiser's output over HTTP.

Nothing here re-derives a filter: :func:`minirew.report.plan_from_session` and
:func:`minirew.report.write_artifacts` already produce ``plan.json``, the markdown/HTML
report, the REW PEQ text and - given a template preset - the Flex HT settings XML,
headless.  This module adds the three things an HTTP front end needs and nothing else:

* **naming and a home for each run of it**: ``<root>/plans/<plan-id>/``, the same directory
  layout ``minirew optimize --out`` writes, so a plan fetched over the API is a directory
  you can also hand to ``minirew report --check``;
* **``plan.json`` plus a ``meta.json``** that records which session it came from and which
  request asked for it (the plan document itself is deliberately machine-reproducible and
  does not carry the request);
* **artefact download by meaning** (``.../artifacts/plan``, ``/report``, ``/html``,
  ``/xml``, ``/rew:<channel>``, ``/plot:<channel>``) instead of by path, which is what the
  UI's download buttons want (``mini-pep.3``).

The Flex HT template is supplied two ways and neither needs a new store: ``template_xml``
carries the operator's current preset export inline, and ``template`` names a file the
server can already see.  A preset *store* with history is ``mini-pep.4``'s job, not this
one's.
"""

from __future__ import annotations

import json
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from ..config import AppConfig
from ..logging import get_logger, log_with_fields
from ..report import plan_from_session, write_artifacts
from ..util import iso_now
from .auth import get_hub, get_plans, require_token
from .errors import ApiError
from .store import describe_file, media_type, resolve_inside, safe_name

router = APIRouter(tags=["optimizer"], dependencies=[Depends(require_token)])

#: Artefact kinds that are one fixed file inside a plan directory.
PLAN_ARTIFACTS: dict[str, str] = {
    "plan": "plan.json",
    "report": "report.md",
    "markdown": "report.md",
    "md": "report.md",
    "html": "report.html",
    "xml": "flex-ht-settings.xml",
    "preset": "flex-ht-settings.xml",
}
#: Artefact kinds that need a channel: ``rew:L``, ``plot:SubFront``.
CHANNEL_ARTIFACTS = {"rew": ("peq", "{channel}.rew.txt"), "plot": ("plots", "{channel}.svg")}
#: The API's own provenance file inside a plan directory.
PLAN_META = "meta.json"

log = get_logger("server")


class OptimizeRequest(BaseModel):
    """``POST /api/optimize``: which session to plan, and the overrides to plan it with."""

    model_config = ConfigDict(extra="forbid")

    #: The session to plan from (a session id / run id).  ``run_id`` is accepted as an alias.
    session_id: str | None = None
    run_id: str | None = None
    #: Smoothing band to fit on; must be one the session measured (default: 1/6).
    smoothing: str | None = None
    #: Listening position to time-align against (default: the best covered one).
    position: str | None = None
    #: Narrow the plan to these channels (default: everything measured).
    channels: list[str] | None = None
    #: Target override: a built-in preset (``flat``, ``harman``) or a curve file the server reads.
    target: str | None = None
    #: Override ``optimizer.max_filters_per_output``.
    max_filters: int | None = Field(default=None, ge=1, le=64)
    #: Consolidate a sub pair into one PEQ (the default, and the reference workflow).
    with_multisub: bool = True
    #: Render the per-channel SVGs (needs matplotlib; the reports drop the figures instead).
    plots: bool = True
    #: Current Flex HT preset export, inline: the half the plan does not name is preserved.
    template_xml: str | None = None
    #: ...or a path to such a file, readable by the server process.
    template: str | None = None
    #: Ask for a specific plan id (must not exist yet).
    plan_id: str | None = None

    @property
    def session(self) -> str:
        """The session id, from either field."""
        session_id = self.session_id or self.run_id
        if not session_id:
            raise ApiError.bad_request("session_id (or run_id) is required")
        return session_id


class PlanStore:
    """``<root>/plans``: each optimiser run in its own directory, addressable by id."""

    def __init__(
        self, plans_dir: str | Path, *, runs_dir: str | Path, config: AppConfig | None = None
    ):
        self.plans_dir = Path(plans_dir)
        self.plans_dir.mkdir(parents=True, exist_ok=True)
        self.runs_dir = Path(runs_dir)
        self.config = config or AppConfig()
        self._lock = threading.Lock()

    # -- run ----------------------------------------------------------------

    def optimize(self, body: OptimizeRequest, runs_dir: Path | None = None) -> dict[str, Any]:
        """Plan a session and write its artefacts; returns the plan's own summary."""
        session_id = body.session
        runs_dir = Path(runs_dir) if runs_dir is not None else self.runs_dir
        session_dir = resolve_inside(runs_dir, safe_name(session_id, what="session id"))
        if not (session_dir / "manifest.json").is_file():
            raise ApiError.not_found(f"session {session_id!r} to plan from", session_id=session_id)
        plan_id = self._new_plan_id(body.plan_id)
        out = self.plans_dir / plan_id
        out.mkdir(parents=True, exist_ok=True)
        config = self._config(body)
        template = self._template(body, out)
        plan = plan_from_session(
            session_dir,
            config=config,
            smoothing=body.smoothing,
            position=body.position,
            channels=body.channels,
            with_multisub=body.with_multisub,
        )
        artifacts = write_artifacts(plan, out, template=template, plots=body.plots, config=config)
        document = plan.to_json_dict()
        payload = {
            "plan_id": plan_id,
            "created_at": iso_now(),
            "session_id": session_id,
            "schema": plan.schema,
            "generated_at": plan.generated_at,
            "smoothing": plan.target.get("smoothing"),
            "channels": list(plan.channel_names),
            "totals": plan.compute_totals(),
            "warnings": list(plan.warnings),
            "notes": list(artifacts.notes),
            "xml_warnings": list(artifacts.xml_warnings),
            "request": body.model_dump(exclude_none=True),
        }
        (out / PLAN_META).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        log_with_fields(
            log,
            "info",
            "plan written",
            plan_id=plan_id,
            session_id=session_id,
            channels=len(plan.channel_names),
            filters=plan.n_filters,
        )
        return {
            **payload,
            "artifacts": self.artifacts(plan_id),
            "plan": document,
            "url": f"/api/plans/{plan_id}",
        }

    # -- read ---------------------------------------------------------------

    def rows(self) -> list[dict[str, Any]]:
        """One row per plan, oldest first (a corrupt ``meta.json`` is reported, not fatal)."""
        rows: list[dict[str, Any]] = []
        for directory in sorted(path for path in self.plans_dir.iterdir() if path.is_dir()):
            meta = self._meta(directory)
            rows.append(
                {
                    "plan_id": directory.name,
                    "created_at": meta.get("created_at") or _mtime(directory),
                    "session_id": meta.get("session_id"),
                    "channels": meta.get("channels") or [],
                    "totals": meta.get("totals") or {},
                    "warning_count": len(meta.get("warnings") or []),
                    "url": f"/api/plans/{directory.name}",
                }
            )
        return rows

    def get(self, plan_id: str) -> dict[str, Any]:
        """The plan document plus its metadata and artefact list."""
        directory = self.path_for(plan_id)
        document = _read_json(directory / "plan.json", what=f"plan {plan_id}")
        meta = self._meta(directory)
        return {
            "plan_id": directory.name,
            "meta": meta,
            "artifacts": self.artifacts(plan_id),
            "plan": document,
            "totals": document.get("totals") or {},
            "channels": [entry.get("channel") for entry in document.get("channels") or []],
        }

    def path_for(self, plan_id: str) -> Path:
        directory = self.plans_dir / safe_name(plan_id, what="plan id")
        if not (directory / "plan.json").is_file():
            raise ApiError.not_found(f"plan {plan_id!r}", plan_id=plan_id)
        return directory

    def artifacts(self, plan_id: str) -> list[dict[str, Any]]:
        """Every file in a plan directory, with its ``kind`` where one applies."""
        directory = self.path_for(plan_id)
        kinds = dict(_kind_by_file())
        rows: list[dict[str, Any]] = []
        for path in sorted(p for p in directory.rglob("*") if p.is_file()):
            relative = path.relative_to(directory).as_posix()
            row = describe_file(directory, path)
            row["url"] = f"/api/plans/{plan_id}/files/{relative}"
            row["kind"] = kinds.get(relative)
            row["plan_id"] = plan_id
            if row["kind"] is None:
                for prefix, kind in (("peq/", "rew:"), ("plots/", "plot:")):
                    if relative.startswith(prefix):
                        row["kind"] = f"{kind}{path.stem.replace('.rew', '')}"
            rows.append(row)
        return rows

    def artifact_path(self, plan_id: str, kind: str) -> Path:
        """Resolve an artefact *kind* (``report``, ``rew:SubFront``, ...) to a file."""
        directory = self.path_for(plan_id)
        key, _, extra = str(kind).partition(":")
        key = key.strip().lower()
        if key in PLAN_ARTIFACTS:
            path = directory / PLAN_ARTIFACTS[key]
        elif key in CHANNEL_ARTIFACTS:
            folder, pattern = CHANNEL_ARTIFACTS[key]
            channel = extra.strip() or self._only_channel(directory, key)
            path = directory / folder / pattern.format(channel=channel)
        else:
            raise ApiError.bad_request(
                f"unknown artefact kind {kind!r}",
                valid_kinds=sorted(PLAN_ARTIFACTS) + sorted(CHANNEL_ARTIFACTS) + ["plot:<channel>"],
            )
        if not path.is_file():
            raise ApiError.not_found(f"artefact {kind!r} in plan {plan_id}", kind=kind)
        return path

    def file_path(self, plan_id: str, relative: str) -> Path:
        directory = self.path_for(plan_id)
        path = resolve_inside(directory, relative)
        if not path.is_file():
            raise ApiError.not_found(f"file {relative!r} in plan {plan_id}")
        return path

    # -- internals ----------------------------------------------------------

    def _meta(self, directory: Path) -> dict[str, Any]:
        path = directory / PLAN_META
        if not path.is_file():
            return {}
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {}

    def _new_plan_id(self, requested: str | None) -> str:
        if requested:
            name = safe_name(requested, what="plan id")
            if (self.plans_dir / name).exists():
                raise ApiError.conflict(f"plan {name!r} already exists", plan_id=name)
            return name
        stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
        candidate = f"plan-{stamp}-{uuid.uuid4().hex[:3]}"
        while (self.plans_dir / candidate).exists():
            candidate = f"plan-{stamp}-{uuid.uuid4().hex[:3]}"
        return candidate

    def _only_channel(self, directory: Path, kind: str) -> str:
        """``.../artifacts/rew`` with no channel: fine for a one-channel plan, else ask."""
        folder = CHANNEL_ARTIFACTS[kind][0]
        files = sorted((directory / folder).glob("*")) if (directory / folder).is_dir() else []
        if len(files) == 1:
            return files[0].stem.replace(".rew", "")
        raise ApiError.bad_request(
            f"kind {kind!r} needs a channel: append ':<channel>', e.g. {kind}:L",
            channels=[path.stem.replace(".rew", "") for path in files],
        )

    def _config(self, body: OptimizeRequest) -> AppConfig:
        """The operator config with this request's ``target``/``max_filters`` overrides."""
        config = self.config
        if body.target:
            path = Path(body.target)
            update = (
                {"kind": "file", "path": str(path)} if path.is_file() else {"kind": body.target}
            )
            config = config.model_copy(update={"target": config.target.model_copy(update=update)})
        if body.max_filters:
            config = config.model_copy(
                update={
                    "optimizer": config.optimizer.model_copy(
                        update={"max_filters_per_output": int(body.max_filters)}
                    )
                }
            )
        return config

    def _template(self, body: OptimizeRequest, out: Path) -> Path | None:
        """Where the Flex HT template comes from: inline text (stored next to the plan) or a path."""
        if body.template_xml:
            path = out / "template-source.xml"
            path.write_text(body.template_xml, encoding="utf-8")
            return path
        if body.template:
            path = Path(body.template)
            if not path.is_file():
                raise ApiError.not_found(
                    f"template preset {body.template!r}", template=body.template
                )
            return path
        return None


def _kind_by_file() -> dict[str, str]:
    """``{filename: kind}`` for the fixed-name artefacts (``plan.json`` -> ``plan``)."""
    out: dict[str, str] = {}
    for kind, name in PLAN_ARTIFACTS.items():
        out.setdefault(name, kind)
    out[PLAN_META] = "meta"
    return out


def _read_json(path: Path, *, what: str) -> dict[str, Any]:
    if not path.is_file():
        raise ApiError.not_found(what)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ApiError(500, "invalid_json", f"{what} is not valid JSON: {exc}") from exc


def _mtime(directory: Path) -> str:
    return datetime.fromtimestamp(directory.stat().st_mtime, tz=UTC).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------------
# routes
# ---------------------------------------------------------------------------------


@router.post("/api/optimize", status_code=201, summary="plan a measured session")
def optimize(body: OptimizeRequest, request: Request) -> dict[str, Any]:
    """Fit PEQs, delays, trims and crossovers for one session and write its artefacts.

    Runs in a worker thread (FastAPI dispatches ``def`` endpoints there), so a fit that
    takes seconds does not block the event loop, and a refusal - an unknown channel, a
    plan whose preset would clip - comes back as the error envelope.
    """
    hub = get_hub(request)
    store: PlanStore = get_plans(request)
    return store.optimize(body, runs_dir=hub.runs_dir)


@router.get("/api/plans", summary="list plans")
def list_plans(request: Request) -> dict[str, Any]:
    store: PlanStore = get_plans(request)
    rows = store.rows()
    return {"count": len(rows), "plans": rows}


@router.get("/api/plans/{plan_id}", summary="one plan (the plan.json document)")
def get_plan(plan_id: str, request: Request) -> dict[str, Any]:
    store: PlanStore = get_plans(request)
    return store.get(plan_id)


@router.get("/api/plans/{plan_id}/artifacts", summary="list a plan's artefacts")
def plan_artifacts(plan_id: str, request: Request) -> dict[str, Any]:
    store: PlanStore = get_plans(request)
    rows = store.artifacts(plan_id)
    return {
        "plan_id": plan_id,
        "count": len(rows),
        "artifacts": rows,
        "kinds": sorted(PLAN_ARTIFACTS) + sorted(CHANNEL_ARTIFACTS),
    }


@router.get("/api/plans/{plan_id}/artifacts/{kind}", summary="download an artefact by kind")
def plan_artifact(plan_id: str, kind: str, request: Request) -> FileResponse:
    store: PlanStore = get_plans(request)
    path = store.artifact_path(plan_id, kind)
    return FileResponse(path, media_type=media_type(path))


@router.get("/api/plans/{plan_id}/files/{path:path}", summary="download an artefact by path")
def plan_file(plan_id: str, path: str, request: Request) -> FileResponse:
    store: PlanStore = get_plans(request)
    resolved = store.file_path(plan_id, path)
    return FileResponse(resolved, media_type=media_type(resolved))


__all__ = [
    "CHANNEL_ARTIFACTS",
    "PLAN_ARTIFACTS",
    "PLAN_META",
    "OptimizeRequest",
    "PlanStore",
    "router",
]
