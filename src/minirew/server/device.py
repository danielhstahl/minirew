"""``/api/device`` - the on-device controls the console (and a phone) needs (`mini-pep.7`).

This is the remote half of "use the box from the sofa": what is attached and what it is doing,
which preset slot is live and what the operator calls it, master gain and mute, the input source,
the eight output gains the preset holds, and the sixteen channel names the desktop app shows.

Four rules, all of them deliberate and all of them visible in a response:

* **the bearer token guards every route here, reads included.** ``/api/device`` is not on the
  unauthenticated list; a mutating call is the same token as everything else (there is no second,
  "stronger" admin token - one secret, one server, and the server is the thing that decides).
* **a write goes through the ADR 0004 gate.** ``WRITES_ENABLED`` is ``False`` in
  :mod:`minirew.device` until the hardware checklist has been run, so a ``PATCH`` here answers
  ``403 device_write_gated`` *with the body it would have sent and the upstream command that says
  the same thing*. Refusing and being specific beats refusing and being vague.
* **what the box cannot say is answered as unreported.** ``GET /api/device`` returns master state
  plus the preset-of-record's per-output table, labelled as the file's numbers - the daemon's
  status endpoint has no per-output state (ADR 0004's no-readback rule), and an absent value is
  shown as ``null`` with a reason instead of a zero.
* **one session at a time, and a device write counts.** A measurement session owns the outputs it
  is sweeping; changing the active preset or the source mid-sweep would corrupt the run *and* the
  room, so a ``PATCH`` while a session is live is ``409 device_busy``, the same code the audio lock
  already uses.

The labels are the one part that needs no box and no gate: they are the preset file's sixteen
``<label>`` elements, and renaming one is a new version in the store
(:meth:`~minirew.history.PresetStore.set_labels`) - which is also why the route works against a
server with no daemon at all.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from ..device import WRITES_ENABLED, DaemonClient, resolve_daemon_url
from ..device_control import (
    DeviceBook,
    build_master_change,
    build_preset_select,
    build_source_select,
    preset_view,
    read_status,
)
from ..errors import DeviceTransportError, DeviceWriteGated, MinirewError
from ..history import HistoryError
from .auth import get_hub, require_token
from .errors import ApiError
from .history import get_history
from .runner import SessionHub

router = APIRouter(prefix="/api/device", tags=["device"], dependencies=[Depends(require_token)])

#: Refusals worth advertising on every route here, next to the standard 400/401/404/409.
DEVICE_ERRORS: dict[int | str, dict[str, Any]] = {
    403: {
        "description": (
            "the ADR 0004 write gate is shut, or this control does not apply to this box; the"
            " body carries the payload that would have been sent"
        )
    },
    503: {"description": "the minidsp-rs daemon could not be reached (or has no such device)"},
}


# ---------------------------------------------------------------------------------
# bodies
# ---------------------------------------------------------------------------------


class MasterBody(BaseModel):
    """``PATCH /api/device/master`` - master gain and/or master mute."""

    model_config = ConfigDict(extra="forbid")

    #: Master gain in dB, in the daemon's own range (-127 .. 0).
    gain_db: float | None = Field(default=None, ge=-127.0, le=0.0)
    mute: bool | None = None

    def changed(self) -> dict[str, Any]:
        fields = self.model_fields_set
        out: dict[str, Any] = {}
        if "gain_db" in fields and self.gain_db is not None:
            out["gain_db"] = float(self.gain_db)
        if "mute" in fields and self.mute is not None:
            out["mute"] = bool(self.mute)
        return out


class PresetBody(BaseModel):
    """``PATCH /api/device/presets`` - recall a slot, and/or name them.

    ``active`` is the half that touches the box (gated); ``names`` is the half that writes
    minirew's own book of names.  Sending both either works completely or not at all: a refusal
    leaves the book untouched, because a half-applied device change is the thing to avoid.
    """

    model_config = ConfigDict(extra="forbid")

    #: The preset number the box reports (0-based, as upstream reports it - minirew does not
    #: renumber it).
    active: int | None = Field(default=None, ge=0, le=255)
    #: ``{"1": "Movie", "3": "Night"}`` - minirew's names for the slots, never the box's.
    names: dict[str, str] | None = None


class SourceBody(BaseModel):
    """``PATCH /api/device/sources`` - the active input, by name."""

    model_config = ConfigDict(extra="forbid")

    source: str = Field(min_length=1, max_length=32)


class LabelBody(BaseModel):
    """``PATCH /api/device/labels`` - rename inputs/outputs in the preset of record.

    Keys are 1-based port numbers as strings (``"3": "LFE"``).  The edit lands as a new version of
    the stored preset with a note saying what was renamed; nothing is sent to the box, because the
    daemon's config body has no label field (labels are read by the desktop app when it imports
    the file).
    """

    model_config = ConfigDict(extra="forbid")

    input: dict[str, str] | None = None
    output: dict[str, str] | None = None
    #: Which stored preset to rename in (default: the book's preset of record).
    preset: str | None = None
    #: Which version of it (default: the newest).
    version: int | None = Field(default=None, ge=1)
    #: A note for the new version; a sentence is composed from the renames if this is empty.
    note: str | None = None


class BookBody(BaseModel):
    """``PUT /api/device/preset-of-record`` - which stored preset stands for the box."""

    model_config = ConfigDict(extra="forbid")

    preset: str | None = None


# ---------------------------------------------------------------------------------
# accessors
# ---------------------------------------------------------------------------------


def get_client(request: Request) -> DaemonClient:
    """A daemon client for this request (built by the app's factory; nothing is kept open)."""
    factory: Callable[..., DaemonClient] = request.app.state.device_client_factory
    return factory()


def get_book(request: Request) -> DeviceBook:
    book: DeviceBook = request.app.state.device_book
    return book


def client_for(request: Request, url: str | None) -> DaemonClient:
    """A client pointed at a particular daemon URL (``?url=`` for a second box)."""
    factory: Callable[..., DaemonClient] = request.app.state.device_client_factory
    return factory(url) if url else factory()


def daemon_error(exc: DeviceTransportError) -> ApiError:
    """The transport's one-line refusal, as the API's 503."""
    return ApiError(503, "device_unreachable", str(exc))


def refuse(exc: DeviceWriteGated, plan: Any) -> ApiError:
    """A gated write, as a 403 that still shows the payload and the command."""
    details: dict[str, Any] = {"writes_enabled": WRITES_ENABLED}
    if plan is not None:
        details["would_post"] = plan.body
        details["endpoint"] = plan.endpoint
        if plan.cli_commands:
            details["cli_commands"] = list(plan.cli_commands)
    return ApiError(403, "device_write_gated", str(exc), details=details)


def guard_busy(request: Request) -> None:
    """Refuse a device write while a measurement session owns the outputs."""
    hub: SessionHub = get_hub(request)
    active = hub.active_session
    if active:
        raise ApiError(
            409,
            "device_busy",
            "a measurement session is running; changing the box's preset, source or master"
            " mid-sweep would corrupt both the run and the room",
            details={
                "active_session": active,
                "cancel_url": f"/api/sessions/{active}/cancel",
            },
        )


def _port_map(body: dict[str, str] | None, *, kind: str) -> dict[int, str]:
    """``{"3": "LFE"}`` to ``{3: "LFE"}``, with the API's own 400s."""
    if not body:
        return {}
    out: dict[int, str] = {}
    for key, text in body.items():
        try:
            number = int(str(key))
        except ValueError as exc:
            raise ApiError.bad_request(
                f"{kind} label keys are 1-based port numbers", key=key, kind=kind
            ) from exc
        if not 1 <= number <= 8:
            raise ApiError.bad_request(f"a Flex HT has {kind}s 1..8", key=number, kind=kind)
        out[number] = str(text)
    return out


# ---------------------------------------------------------------------------------
# the surface, measured
# ---------------------------------------------------------------------------------


def route_inventory() -> tuple[int, int]:
    """``(calls, paths)`` this router answers - counted, never remembered.

    ``docs/api.md`` and ``docs/remote-control.md`` both quote the size of the device surface
    ("nine calls over six paths"), and a prose count is the exact thing this repo treats as a
    rot hazard (``tests/test_settings_budget.py``,
    ``tests/test_minidsp_transport_evidence.py``).  So the number is measured here off the
    router's own declarations, and the tests compare the documents against it: adding a
    fourth write, or moving one onto an existing path, fails until the prose catches up.
    ``HEAD`` is not counted: it is ``GET`` with no body, not a call a client makes.
    """
    calls = 0
    paths: set[str] = set()
    for route in router.routes:
        methods = {str(m).upper() for m in (getattr(route, "methods", None) or set())}
        methods.discard("HEAD")
        calls += len(methods)
        paths.add(str(getattr(route, "path", "")))
    return calls, len(paths)


# ---------------------------------------------------------------------------------
# the box, as one screenful
# ---------------------------------------------------------------------------------


@router.get("", summary="what is attached, and what it says about itself")
def device_status(
    request: Request,
    device_index: int = Query(0, ge=0, le=31, description="which device on the daemon"),
    url: str | None = Query(None, description="a daemon URL (default: $MINIREW_MINIDSP_URL)"),
    preset: str | None = Query(None, description="preset of record to read outputs from"),
) -> dict[str, Any]:
    """The panel's one call: identity, verdict, master state, meters, and the preset's outputs.

    Everything unreadable is ``null`` with a reason in ``notes`` - in particular per-output
    gain/mute/delay, which this transport cannot read from the box at all (ADR 0004), so they are
    served from the preset file and labelled as such.
    """
    client = client_for(request, url)
    report = read_status(client, device_index)
    book = get_book(request)
    payload = report.to_mapping()
    payload["device_index"] = device_index
    payload["book"] = book.describe()
    payload["active_session"] = get_hub(request).active_session
    view, note = _preset_of_record(request, preset or book.preset_name)
    payload["preset"] = view
    if note:
        payload["notes"] = [*report.notes, note]
    return payload


def _preset_of_record(
    request: Request, name: str | None, version: int | None = None
) -> tuple[dict[str, Any] | None, str | None]:
    """The stored preset the panel shows outputs and labels from, or a note saying there is none."""
    store = get_history(request)
    if not name:
        names = store.presets.names()
        if len(names) == 1:
            name = names[0]
        else:
            return None, (
                "no preset of record: the box cannot report its own outputs, so name one of the"
                f" {len(names)} stored presets (`PATCH /api/device/preset-of-record`, or"
                " `minirew device preset --preset-of-record NAME`)"
                if names
                else "no preset of record and no stored presets: upload one (`POST"
                " /api/history/presets`) to see per-output gains, delays and labels"
            )
    try:
        text = store.presets.path_for(name, version).read_text(encoding="utf-8")
    except HistoryError as exc:
        raise ApiError.not_found(f"preset {name!r}", preset=name, note=str(exc)) from exc
    try:
        view = preset_view(text, name=name, version=version)
    except MinirewError as exc:
        raise ApiError(422, "invalid_settings_xml", str(exc), details={"preset": name}) from exc
    view["version"] = version or store.presets.read_meta(name).get("latest")
    return view, None


# ---------------------------------------------------------------------------------
# master gain / mute
# ---------------------------------------------------------------------------------


@router.patch(
    "/master",
    summary="master gain and/or mute",
    responses={403: DEVICE_ERRORS[403], 503: DEVICE_ERRORS[503]},
)
def patch_master(body: MasterBody, request: Request) -> dict[str, Any]:
    """One ``master_status`` body: gain, mute, or both at once.

    Refused with ``403 device_write_gated`` while the ADR 0004 gate is shut - and the refusal
    carries ``would_post``, so the console can show exactly what the box would have been told.
    """
    changed = body.changed()
    if not changed:
        raise ApiError.bad_request(
            "nothing to change: send gain_db and/or mute", got=sorted(body.model_fields_set)
        )
    guard_busy(request)
    plan = build_master_change(daemon_url=get_client(request).url, **changed)
    try:
        _apply(request, plan)
    except DeviceWriteGated as exc:
        raise refuse(exc, plan) from exc
    return {"applied": changed, "plan": plan.as_mapping()}


# ---------------------------------------------------------------------------------
# presets
# ---------------------------------------------------------------------------------


@router.get(
    "/presets",
    summary="the box's preset slots, their names, and the store",
    responses={503: DEVICE_ERRORS[503]},
)
def list_presets(
    request: Request,
    device_index: int = Query(0, ge=0, le=31),
    url: str | None = Query(None),
) -> dict[str, Any]:
    """What the phone needs to offer: which slot is live, what each is called, what is on disk.

    The box reports the active slot number and nothing else - it has no names and does not say how
    many slots it has - so the list is "the slots you named, plus the active one", and the numbers
    are the daemon's own (0-based, unrenumbered).
    """
    client = client_for(request, url)
    report = read_status(client, device_index)
    book = get_book(request)
    names = book.slot_names()
    active = None if report.master is None else report.master.preset
    slots = set(names)
    if active is not None:
        slots.add(int(active))
    store = get_history(request)
    return {
        "daemon_url": report.daemon_url,
        "reachable": report.error is None,
        "error": report.error,
        "active": active,
        "slots": [
            {
                "slot": slot,
                "name": names.get(slot),
                "active": slot == active,
                "named": slot in names,
            }
            for slot in sorted(slots)
        ],
        "writes_enabled": WRITES_ENABLED,
        "store": [store.presets.detail(name) for name in store.presets.names()],
        "book": book.describe(),
        "note": ("names are minirew's, not the box's: a Flex HT knows its presets by number only"),
    }


@router.patch(
    "/presets",
    summary="recall a preset slot, and/or name them",
    responses={403: DEVICE_ERRORS[403], 503: DEVICE_ERRORS[503]},
)
def patch_presets(body: PresetBody, request: Request) -> dict[str, Any]:
    """``{"active": 2}`` recalls a slot (device write, gated); ``{"names": {...}}`` renames.

    Names are stored locally and are never gated - they are a label on a number, not a signal
    path.  A call that asks for both applies nothing if the device half is refused.
    """
    book = get_book(request)
    if body.active is None and not body.names:
        raise ApiError.bad_request(
            "nothing to do: send active (recall) and/or names (rename)",
            got=sorted(body.model_fields_set),
        )
    plan = None
    if body.active is not None:
        guard_busy(request)
        plan = build_preset_select(int(body.active), daemon_url=get_client(request).url)
        try:
            _apply(request, plan)
        except DeviceWriteGated as exc:
            raise refuse(exc, plan) from exc
    renamed = []
    for key, name in (body.names or {}).items():
        try:
            slot = int(str(key))
        except ValueError as exc:
            raise ApiError.bad_request(
                "preset slot keys are the numbers the box reports", key=key
            ) from exc
        renamed.append(book.name_slot(slot, name))
    return {
        "recalled": None if body.active is None else int(body.active),
        "renamed": renamed,
        "plan": None if plan is None else plan.as_mapping(),
        "book": book.describe(),
    }


class PresetOfRecordBody(BookBody):
    """``PUT /api/device/preset-of-record`` (see :class:`BookBody`)."""


@router.put(
    "/preset-of-record",
    summary="say which stored preset stands for the box",
)
def put_preset_of_record(body: PresetOfRecordBody, request: Request) -> dict[str, Any]:
    """The pointer the labels and the output table are read from."""
    store = get_history(request)
    if body.preset is not None and not store.presets.has(body.preset):
        raise ApiError.not_found(
            f"preset {body.preset!r}", preset=body.preset, known=store.presets.names()
        )
    get_book(request).set_preset(body.preset)
    return {"preset": body.preset, "book": get_book(request).describe()}


# ---------------------------------------------------------------------------------
# input source
# ---------------------------------------------------------------------------------


@router.get(
    "/sources",
    summary="the active input, and whether this box can be switched",
    responses={503: DEVICE_ERRORS[503]},
)
def list_sources(
    request: Request,
    device_index: int = Query(0, ge=0, le=31),
    url: str | None = Query(None),
) -> dict[str, Any]:
    """The source list is the *box's*, read from upstream's own table, never invented here.

    A **Flex HT** (``hw_id`` 31) has no row in upstream's ``Source::mapping``, so it offers nothing
    and the reason says so: switching one would write ``0`` - which on that box means
    ``NotInstalled`` - and report success.  The Flex **HTx** this repo's rig reports (``hw_id`` 32)
    does have a row, so the console gets a real dropdown there instead of a locked control.
    """
    report = read_status(client_for(request, url), device_index)
    if report.error is not None:
        raise daemon_error(DeviceTransportError(report.error))
    master = report.master
    return {
        "daemon_url": report.daemon_url,
        "active": None if master is None else master.source,
        "writable": WRITES_ENABLED,
        **(report.sources or {}),
    }


@router.patch(
    "/sources",
    summary="select the active input source",
    responses={403: DEVICE_ERRORS[403], 503: DEVICE_ERRORS[503]},
)
def patch_source(body: SourceBody, request: Request) -> dict[str, Any]:
    """Switch the input - if the box has a source table to switch within (see ``GET /sources``)."""
    guard_busy(request)
    client = get_client(request)
    report = read_status(client)
    identity = None if report.device is None else report.device.identity
    plan = build_source_select(body.source, identity, daemon_url=client.url)
    try:
        _apply(request, plan, device=report.device)
    except DeviceWriteGated as exc:
        raise refuse(exc, plan) from exc
    return {"applied": {"source": body.source}, "plan": plan.as_mapping()}


# ---------------------------------------------------------------------------------
# labels (the preset file, not the box)
# ---------------------------------------------------------------------------------


@router.get("/labels", summary="the preset of record's input/output names")
def get_labels(
    request: Request,
    preset: str | None = Query(None),
    version: int | None = Query(None, ge=1),
) -> dict[str, Any]:
    """The sixteen ``<label>`` texts, plus where they came from."""
    view, note = _preset_of_record(request, preset, version)
    payload: dict[str, Any] = {
        "preset": None if view is None else view["name"],
        "version": None if view is None else view["version"],
        "input": {str(n): text for n, text in enumerate((view or {}).get("input_labels") or [], 1)},
        "output": {
            str(n): text for n, text in enumerate((view or {}).get("output_labels") or [], 1)
        },
    }
    if note:
        payload["note"] = note
    return payload


@router.patch("/labels", summary="rename inputs/outputs in the preset of record")
def patch_labels(body: LabelBody, request: Request) -> dict[str, Any]:
    """A new **version** of the stored preset, with the labels renamed.

    No device write and no gate: the daemon's config body has no label field, so a name gets to the
    box when the file is loaded - which is exactly how the desktop app does it, and why renaming a
    label cannot make the room louder.
    """
    if not body.input and not body.output:
        raise ApiError.bad_request(
            'nothing to rename: send input and/or output as {"3": "LFE"}',
            got=sorted(body.model_fields_set),
        )
    store = get_history(request)
    book = get_book(request)
    name = body.preset or book.preset_name or None
    if not name:
        names = store.presets.names()
        if len(names) != 1:
            raise ApiError.bad_request(
                "which preset? name one with `preset`, or set the preset of record",
                known=names,
            )
        name = names[0]
    try:
        result = store.presets.set_labels(
            name,
            inputs=_port_map(body.input, kind="input"),
            outputs=_port_map(body.output, kind="output"),
            version=body.version,
            notes=body.note,
        )
    except HistoryError as exc:
        raise ApiError.not_found(f"preset {name!r}", preset=name, note=str(exc)) from exc
    except MinirewError as exc:
        raise ApiError(422, "invalid_settings_xml", str(exc), details={"preset": name}) from exc
    book.set_preset(name)
    return result


# ---------------------------------------------------------------------------------
# plumbing
# ---------------------------------------------------------------------------------


def _apply(request: Request, plan: Any, device: Any = None) -> None:
    """Send one control body through the gate (`apply_control` owns the refusals)."""
    from ..device_control import apply_control

    apply_control(get_client(request), plan, device=device)


def install_device_state(
    app: Any,
    *,
    settings: Any,
    client_factory: Callable[..., DaemonClient] | None = None,
    book: DeviceBook | None = None,
) -> None:
    """Put the two device collaborators on ``app.state`` (called by ``create_app``).

    The factory exists so CI runs every route against a **fake daemon** on a loopback port, and so
    a deployment can point the API at a daemon that is not on the default socket.  A client keeps no
    connection open, so a daemon restart is not an event the server has to notice.
    """
    factory = client_factory or (
        lambda url=None: DaemonClient.connect(resolve_daemon_url(url), timeout_s=_timeout(settings))
    )
    app.state.device_client_factory = factory
    app.state.device_book = book or DeviceBook(settings.data_dir)


def _timeout(settings: Any) -> float:
    from ..device import DEFAULT_TIMEOUT_S

    return float(getattr(settings, "device_timeout_s", DEFAULT_TIMEOUT_S))


__all__ = [
    "DEVICE_ERRORS",
    "BookBody",
    "DeviceBook",
    "LabelBody",
    "MasterBody",
    "PresetBody",
    "PresetOfRecordBody",
    "SourceBody",
    "client_for",
    "daemon_error",
    "get_book",
    "get_client",
    "guard_busy",
    "install_device_state",
    "refuse",
    "router",
]
