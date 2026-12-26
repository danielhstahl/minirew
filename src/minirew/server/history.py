"""``/api/history`` - the store's list/get/delete/diff/prune surface, plus the asset uploads.

One router over six kinds of artefact (``profile``, ``calibration``, ``target``, ``preset``,
``session``, ``plan``) rather than six routers, because the four operations that matter -
list, get, delete, annotate - are the same four for all of them, and the console wants one
table to filter rather than six endpoints to paginate.  What genuinely differs per kind hangs
off the entry as ``detail``.

The acceptance shape of ``mini-pep.4`` is here: **two sessions and their plans can be listed,
diffed and deleted through the API.**

``GET    /api/history?kind=session&since=2026-11-01&q=sub``
    everything the index knows, newest first, with the note and the inputs hash on each row.
``GET    /api/history/{kind}/{id}``
    one entry, plus what that kind can say about itself (a session's journal and QC table, a
    plan's meta and verifications, a preset's whole version list).
``DELETE /api/history/{kind}/{id}``
    the artefact *and* its row go; a session a stored plan cites is refused without ``force``,
    because deleting the measurements under a preset deletes the evidence it was fitted to.
``PUT    /api/history/{kind}/{id}/notes``
    the operator's sentence about it ("moved the sub 10 cm forward"), which is what makes last
    month's row readable next to today's.
``GET    /api/history/diff?kind=session&left=A&right=B``
    the comparison: per job the level / arrival / response deltas and a verdict, from
    :mod:`minirew.compare`.
``POST   /api/history/prune``
    the retention policy, dry-run by default - the same code ``minirew history prune`` runs.

Uploading is only for the three kinds that arrive from outside (a calibration file, a target
curve, a preset export); a profile is a rig and has ``POST /api/profiles``, a session is
something you *measure* and a plan something you *optimise*, and pretending otherwise would
give the API two doors with different locks.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from ..compare import compare_plans, compare_sessions, plan_diff_table, session_diff_table
from ..history import (
    ASSET_KINDS,
    ENTRY_KINDS,
    Entry,
    HistoryError,
    HistoryStore,
    RetentionPolicy,
    derived_id,
)
from ..logging import get_logger, log_with_fields
from .auth import get_hub, require_token
from .errors import ApiError
from .store import check_digest, download_headers

router = APIRouter(prefix="/api/history", tags=["history"], dependencies=[Depends(require_token)])

#: Kinds an upload creates (the rest are made by measuring, planning or posting a rig).
UPLOAD_KINDS = ASSET_KINDS
#: The free-text search a listing may apply, in words a client can copy.
SEARCH_HELP = "substring of id, title, note or inputs hash"

log = get_logger("server")


class NoteRequest(BaseModel):
    """``PUT /api/history/{kind}/{id}/notes``."""

    model_config = ConfigDict(extra="forbid")

    #: The operator's sentence about this artefact; an empty string clears it.
    note: str = ""


class AssetRequest(BaseModel):
    """``POST /api/history/{kind}`` - store an uploaded calibration, target curve or preset."""

    model_config = ConfigDict(extra="forbid")

    #: The id to store it under (defaults to a slug of ``name``; a re-store replaces it).
    id: str | None = None
    #: A friendlier title (``"UMIK-2 lab mic"``); the id is still the filename-safe half.
    name: str | None = None
    #: File content for a calibration or a target curve.
    text: str | None = None
    #: File content for a preset (Flex HT settings XML).
    xml: str | None = None
    #: Take a preset version from a plan the server already has (its own template source).
    from_plan: str | None = None
    #: Which plan/session this came from, recorded as provenance (free-form).
    source: dict[str, Any] | None = None
    #: Why it was saved (a note on the artefact itself).
    notes: str | None = None


class PruneRequest(BaseModel):
    """``POST /api/history/prune`` - the retention policy (see :class:`~minirew.history.RetentionPolicy`)."""

    model_config = ConfigDict(extra="forbid")

    #: Always keep this many of each kind, however old.
    keep_last: int = Field(default=10, ge=0, le=100_000)
    #: Drop anything older than this many days (beyond ``keep_last``); ``None`` means no age limit.
    keep_days: int | None = Field(default=None, ge=1, le=36_500)
    #: Restrict the prune to these kinds (default: everything).
    kinds: list[str] | None = None
    #: Never delete something with a note on it.
    protect_noted: bool = True
    #: Never delete a session a stored plan was fitted to.
    protect_referenced: bool = True
    #: Never delete a run whose journal says it is not finished.
    protect_unfinished: bool = True
    #: Report what would go without deleting it (the default, on purpose).
    dry_run: bool = True
    #: Delete sessions/plans the protections would otherwise protect.
    force: bool = False

    def policy(self) -> RetentionPolicy:
        return RetentionPolicy(
            keep_last=int(self.keep_last),
            keep_days=None if self.keep_days in (None, 0) else int(self.keep_days),
            kinds=tuple(self.kinds) if self.kinds else ENTRY_KINDS,
            protect_noted=bool(self.protect_noted),
            protect_referenced=bool(self.protect_referenced),
            protect_unfinished=bool(self.protect_unfinished),
        )


def get_history(request: Request) -> HistoryStore:
    """The :class:`~minirew.history.HistoryStore` this app was created with."""
    store: HistoryStore = request.app.state.history
    return store


def _entry(store: HistoryStore, kind: str, entry_id: str) -> Entry:
    """One entry or the API's 404 (the store's own error is a library sentence, not an HTTP one)."""
    try:
        return store.entry(kind, entry_id)
    except HistoryError as exc:
        raise ApiError.not_found(
            f"{kind} {entry_id!r}", kind=kind, id=entry_id, note=str(exc)
        ) from exc


def _kind(kind: str) -> str:
    text = str(kind).strip().lower()
    if text not in ENTRY_KINDS:
        raise ApiError.bad_request(f"unknown history kind {kind!r}", kinds=list(ENTRY_KINDS))
    return text


def _detail(request: Request, store: HistoryStore, entry: Entry) -> dict[str, Any]:
    """Per-kind extras: what the store knows, plus what the live stores can add."""
    detail = store.detail(entry)
    if entry.kind == "session":
        hub = get_hub(request)
        try:
            record = hub.get(entry.id)
            detail["session"] = record.to_json_dict()
            detail["jobs"] = hub.jobs(entry.id)
            detail["qc"] = hub.qc(entry.id)
        except ApiError:  # pragma: no cover - the row exists, so the hub should see it too
            detail.setdefault("note", "the run directory is there but the session hub refused it")
    elif entry.kind == "plan":
        meta = detail.get("meta") or {}
        detail["url"] = f"/api/plans/{entry.id}"
        detail["artefact_urls"] = {
            "plan": f"/api/plans/{entry.id}/artifacts/plan",
            "report": f"/api/plans/{entry.id}/artifacts/report",
            "xml": f"/api/plans/{entry.id}/artifacts/xml",
        }
        detail.setdefault("session_url", f"/api/sessions/{meta.get('session_id')}")
    return detail


# ---------------------------------------------------------------------------------
# listing, stats
# ---------------------------------------------------------------------------------


@router.get("", summary="list everything the store holds")
def list_history(
    request: Request,
    kind: str | None = Query(None, description=f"one of {list(ENTRY_KINDS)}, or comma-separated"),
    since: str | None = Query(None, description="ISO date/time or a date (inclusive)"),
    until: str | None = Query(None, description="ISO date/time or a date (inclusive)"),
    search: str | None = Query(None, description=SEARCH_HELP),
    limit: int | None = Query(None, ge=1, le=10_000, description="newest N"),
    sync: bool = Query(True, description="reconcile with the filesystem first"),
) -> dict[str, Any]:
    """Every artefact, newest first, with what a history table needs on each row."""
    store = get_history(request)
    kinds = _kinds_or_400(kind)
    if sync:
        # The listing is the moment a run finished by the CLI becomes visible, so it reconciles
        # by default; the walk is a directory listing plus a hash of what changed (see sync()).
        store.sync()
    entries = store.rows(kinds, since=since, until=until, search=search, limit=limit, resync=False)
    return {
        "count": len(entries),
        "kinds": list(ENTRY_KINDS),
        "data_dir": str(store.roots.data.root),
        "roots": store.roots.as_dict(),
        "schema_version": int(store.index.schema_version),
        "entries": [entry.to_json_dict() for entry in entries],
    }


@router.get("/stats", summary="counts, sizes and the store's own layout")
def history_stats(request: Request) -> dict[str, Any]:
    """What ``minirew history stats`` prints (the same dict, so the two never disagree)."""
    store = get_history(request)
    store.sync_once()
    return store.stats()


# ---------------------------------------------------------------------------------
# diff
# ---------------------------------------------------------------------------------


@router.get("/diff", summary="compare two stored sessions or two stored plans")
def history_diff(
    request: Request,
    left: str = Query(..., description="the older entry id"),
    right: str = Query(..., description="the newer entry id"),
    kind: str = Query("session", description="session or plan"),
    band: str | None = Query(None, description="smoothing band to compare at (default 1/6)"),
    fmin_hz: float | None = Query(None, gt=0.0, description="lowest frequency to compare"),
    fmax_hz: float | None = Query(None, gt=0.0, description="highest frequency to compare"),
    level_tolerance_db: float | None = Query(None, gt=0.0, description="drift threshold on level"),
    delay_tolerance_ms: float | None = Query(
        None, gt=0.0, description="drift threshold on arrival"
    ),
    spectral_tolerance_db: float | None = Query(
        None, gt=0.0, description="drift threshold on response"
    ),
    table: bool = Query(False, description="also include the text table (for --json | tee)"),
) -> dict[str, Any]:
    """What changed between two measurements (or two plans), per job/channel.

    A session diff is level, arrival time and spectral deviation per channel-seat pair - the
    three ways a rig goes wrong in ways a person can act on.  A plan diff is which filters
    moved, appeared or vanished, and how the totals moved.
    """
    store = get_history(request)
    kind = _kind(kind)
    if kind not in ("session", "plan"):
        raise ApiError.bad_request(
            f"kind {kind!r} cannot be diffed (a note or a date is not a measurement)",
            diffable=["session", "plan"],
        )
    before = _entry(store, kind, left)
    after = _entry(store, kind, right)
    tolerances = {
        "level_tolerance_db": level_tolerance_db,
        "delay_tolerance_ms": delay_tolerance_ms,
        "spectral_tolerance_db": spectral_tolerance_db,
    }
    if kind == "session":
        diff = compare_sessions(
            before.path,
            after.path,
            band=band or "1/6",
            fmin_hz=fmin_hz,
            fmax_hz=fmax_hz,
            **{key: value for key, value in tolerances.items() if value is not None},
        )
        diff["left"], diff["right"] = before.id, after.id
        diff["left_created_at"], diff["right_created_at"] = (
            before.created_at,
            after.created_at,
        )
        diff["left_inputs_hash"], diff["right_inputs_hash"] = (
            before.inputs_hash,
            after.inputs_hash,
        )
        diff["inputs_same"] = bool(before.inputs_hash == after.inputs_hash)
        if table:
            diff["table"] = session_diff_table(diff)
    else:
        diff = compare_plans(Path(before.path), Path(after.path))
        diff["left"], diff["right"] = before.id, after.id
        diff["left_created_at"], diff["right_created_at"] = before.created_at, after.created_at
        diff["left_inputs_hash"], diff["right_inputs_hash"] = (
            before.inputs_hash,
            after.inputs_hash,
        )
        if table:
            diff["table"] = plan_diff_table(diff)
    log_with_fields(
        log,
        "info",
        "history diff",
        kind=kind,
        left=before.id,
        right=after.id,
        verdict=diff["summary"]["verdict"],
    )
    return diff


# ---------------------------------------------------------------------------------
# retention
# ---------------------------------------------------------------------------------


@router.post("/prune", summary="apply a retention policy (dry run by default)")
def history_prune(body: PruneRequest, request: Request) -> dict[str, Any]:
    """Delete what the policy says is stale - after telling you what that is.

    ``dry_run`` defaults to ``true`` and nothing in this route changes that: the console's
    prune button runs it once to show the list, then again with ``dry_run=false`` once the
    operator has read it.
    """
    store = get_history(request)
    hub = get_hub(request)
    plan = store.prune(body.policy(), dry_run=True)
    active = hub.active_session
    if active is not None:
        # The one thing a dry run cannot know from disk is which session has the device *now*.
        plan.doomed = [entry for entry in plan.doomed if entry.id != active]
        plan.kept.append({"kind": "session", "id": active, "reason": "the device is measuring it"})
    if body.dry_run:
        return plan.as_dict()
    result = store.prune(body.policy(), dry_run=False, force=body.force)
    if active is not None:
        result.kept.append(
            {"kind": "session", "id": active, "reason": "the device is measuring it"}
        )
    log_with_fields(
        log,
        "info",
        "history pruned",
        deleted=len(result.deleted),
        bytes_freed=sum(int(row.get("size_bytes") or 0) for row in result.deleted),
    )
    return result.as_dict()


# ---------------------------------------------------------------------------------
# one kind at a time
# ---------------------------------------------------------------------------------


@router.get("/{kind}", summary="list one kind")
def list_kind(request: Request, kind: str) -> dict[str, Any]:
    store = get_history(request)
    resolved = _kind(kind)
    entries = store.rows(resolved)
    return {"kind": resolved, "count": len(entries), "entries": [e.to_json_dict() for e in entries]}


@router.post("/{kind}", status_code=201, summary="store an uploaded calibration, target or preset")
def create_asset(kind: str, body: AssetRequest, request: Request) -> dict[str, Any]:
    """Validate an upload and give it an id, a timestamp, an inputs hash and a note."""
    store = get_history(request)
    resolved = _kind(kind)
    if resolved not in UPLOAD_KINDS:
        raise ApiError.bad_request(
            f"{resolved} is not uploaded here: profiles are POSTed to /api/profiles, sessions"
            " are measured with POST /api/sessions and plans are fitted with POST /api/optimize",
            uploadable=list(UPLOAD_KINDS),
        )
    text, source = _upload_text(resolved, body, request)
    # ``id`` is the filename-safe half, ``name`` the human one: a client that only has the
    # human one ("UMIK #2 (lab)") gets a usable id derived from it rather than a refusal.
    identifier = body.id or derived_id(str(body.name or body.id or resolved))
    try:
        if resolved == "preset":
            record = store.presets.put(identifier, text, notes=body.notes, source=source or {})
            found = store.entry("preset", str(record["name"]))
            return {**found.to_json_dict(), "version": record}
        stored = store.put_asset(resolved, identifier, text, notes=body.notes)
    except HistoryError as exc:
        raise ApiError.bad_request(str(exc), kind=resolved) from exc
    return stored.to_json_dict()


# ---------------------------------------------------------------------------------
# one entry
# ---------------------------------------------------------------------------------


@router.get("/{kind}/{entry_id}", summary="one entry, with everything its kind can say")
def get_entry(
    request: Request,
    kind: str,
    entry_id: str,
    detail: bool = Query(True, description="include the per-kind detail block"),
) -> dict[str, Any]:
    store = get_history(request)
    entry = _entry(store, _kind(kind), entry_id)
    payload = entry.to_json_dict()
    if detail:
        payload["detail"] = _detail(request, store, entry)
    return payload


@router.put("/{kind}/{entry_id}/notes", summary="annotate an entry (empty note clears it)")
def set_notes(kind: str, entry_id: str, body: NoteRequest, request: Request) -> dict[str, Any]:
    store = get_history(request)
    entry = _entry(store, _kind(kind), entry_id)
    try:
        updated = store.note(entry.kind, entry.id, body.note)
    except HistoryError as exc:
        raise ApiError.bad_request(str(exc), kind=entry.kind, id=entry.id) from exc
    return updated.to_json_dict()


@router.delete("/{kind}/{entry_id}", summary="delete an artefact and its index row")
def delete_entry(
    request: Request,
    kind: str,
    entry_id: str,
    force: bool = Query(False, description="delete it even though a plan or a note protects it"),
) -> dict[str, Any]:
    """Remove the artefact from disk *and* the index (a deleted run that still lists is a lie)."""
    store = get_history(request)
    entry = _entry(store, _kind(kind), entry_id)
    hub = get_hub(request)
    if entry.kind == "session" and hub.active_session == entry.id:
        raise ApiError(
            409,
            "session_running",
            f"session {entry.id} holds the audio device; cancel it before deleting it",
            details={"session_id": entry.id, "cancel_url": f"/api/sessions/{entry.id}/cancel"},
        )
    try:
        gone = store.delete(entry.kind, entry.id, force=force)
    except HistoryError as exc:
        raise ApiError.conflict(str(exc), kind=entry.kind, id=entry.id) from exc
    if entry.kind == "session":
        hub.forget(entry.id)
    log_with_fields(
        log, "info", "history entry deleted", kind=entry.kind, id=entry.id, bytes=gone["size_bytes"]
    )
    return gone


@router.get("/{kind}/{entry_id}/file", summary="download the stored file (content-addressed name)")
def get_entry_file(
    request: Request,
    kind: str,
    entry_id: str,
    version: int | None = Query(None, description="preset version (default: the newest)"),
    sha: str | None = Query(None, description="expected SHA-256; a mismatch is a 409"),
) -> FileResponse:
    """One stored calibration, target curve or preset version."""
    store = get_history(request)
    resolved = _kind(kind)
    _entry(store, resolved, entry_id)
    try:
        path = store.file_path(resolved, entry_id, None if version is None else str(version))
    except (HistoryError, ValueError) as exc:
        raise ApiError.not_found(f"{resolved} {entry_id!r} file", detail=str(exc)) from exc
    digest = check_digest(path, sha)
    return FileResponse(
        path,
        media_type=_media_type(path),
        headers=download_headers(path, digest=digest),
    )


@router.delete("/{kind}/{entry_id}/versions/{version}", summary="drop one preset version")
def delete_preset_version(
    kind: str, entry_id: str, version: int, request: Request
) -> dict[str, Any]:
    store = get_history(request)
    if _kind(kind) != "preset":
        raise ApiError.bad_request(f"{kind} has no versions (only presets keep a version history)")
    _entry(store, "preset", entry_id)
    try:
        return store.presets.delete_version(entry_id, int(version))
    except HistoryError as exc:
        raise ApiError.conflict(str(exc), kind="preset", id=entry_id, version=version) from exc


# ---------------------------------------------------------------------------------
# internals
# ---------------------------------------------------------------------------------


def _kinds_or_400(kind: str | None) -> str | list[str] | None:
    if kind is None:
        return None
    if kind in ("all", "*"):
        return list(ENTRY_KINDS)
    wanted = [item.strip() for item in str(kind).split(",") if item.strip()]
    for item in wanted:
        _kind(item)
    return wanted


def _upload_text(kind: str, body: AssetRequest, request: Request) -> tuple[str, dict[str, Any]]:
    """The content an upload is asking to store, and its provenance."""
    source = dict(body.source or {})
    if kind == "preset":
        if body.xml:
            return body.xml, source
        if body.from_plan:
            from .plans import PlanStore

            plans: PlanStore = request.app.state.plans
            # A plan that was fitted *onto* a preset keeps that preset beside it as
            # ``template-source.xml``; a plan written from a bare template has its own output
            # preset. Either is worth storing as "what the box should be holding".
            for candidate in ("template-source.xml", "preset"):
                try:
                    path = (
                        plans.file_path(body.from_plan, candidate)
                        if candidate.endswith(".xml")
                        else plans.artifact_path(body.from_plan, candidate)
                    )
                except ApiError:
                    continue
                source.setdefault("from_plan", body.from_plan)
                source.setdefault("plan_id", body.from_plan)
                source.setdefault("file", candidate)
                return path.read_text(encoding="utf-8"), source
            raise ApiError.bad_request(
                f"plan {body.from_plan} holds no preset to store: it was fitted without a "
                "template (POST /api/optimize with template_xml or template_preset writes one)"
            )
        raise ApiError.bad_request(
            "a preset upload needs xml (the Flex HT export) or from_plan (a plan to take it from)"
        )
    if body.text:
        return body.text, source
    raise ApiError.bad_request(f"a {kind} upload needs text")


def _media_type(path: Path) -> str:
    from .store import media_type

    return media_type(path)


__all__ = [
    "ASSET_KINDS",
    "AssetRequest",
    "ENTRY_KINDS",
    "NoteRequest",
    "PruneRequest",
    "UPLOAD_KINDS",
    "get_history",
    "router",
]
