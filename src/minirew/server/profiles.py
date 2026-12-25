"""``/api/profiles`` - the rig definitions a measurement can be started from.

A profile is a :class:`~minirew.rig.Rig` stored by name (see
:class:`~minirew.server.store.ProfileStore`), and these four routes are the whole of the
UI's rig-setup surface for now: list, read one, create/replace one, delete one.  Validation
is the rig model's own, so the error text a profile POST produces is the same sentence
``minirew measure --rig`` would have printed.

``POST`` deliberately accepts two bodies - ``{"name": ..., "rig": {...}}`` and a bare rig
document - because the UI already holds a rig document and should not have to learn a
wrapper to save it.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict

from ..rig import Rig
from .auth import get_profiles, require_token
from .errors import ApiError
from .store import BUILTIN_PROFILE, ProfileStore

router = APIRouter(prefix="/api/profiles", tags=["profiles"], dependencies=[Depends(require_token)])


class ProfileRequest(BaseModel):
    """``POST /api/profiles``: ``{"name": ..., "rig": {...}}`` or a bare rig document."""

    model_config = ConfigDict(extra="allow")

    name: str | None = None
    rig: dict[str, Any] | None = None
    #: ``False`` makes an existing profile a conflict instead of an overwrite.
    replace: bool = True

    def resolved(self, default: Rig | None = None) -> tuple[str | None, dict[str, Any], bool]:
        """``(name, rig mapping, replace)`` with the two accepted bodies normalised.

        A body that names no channels or positions gets the built-in reference rig's, so the
        UI's "new profile from the reference rig" is a name and nothing else; the alternative
        is making every client copy out seven channel names before it can start.
        """
        document = dict(self.rig) if self.rig is not None else dict(self.model_extra or {})
        document.setdefault("name", None)
        if self.name:
            document["name"] = self.name
        if not document.get("name"):
            raise ApiError.bad_request(
                "the body needs a 'name', or a name inside 'rig'",
                got=sorted(self.model_fields_set) or ["(empty body)"],
            )
        document = _expanded(document, default) if default is not None else document
        if not document.get("channels"):
            raise ApiError.bad_request(
                "the profile has no channels to measure", profile=document.get("name")
            )
        return self.name, document, self.replace


@router.get("", summary="list rig profiles")
def list_profiles(request: Request) -> dict[str, Any]:
    store: ProfileStore = get_profiles(request)
    rows = store.all()
    return {
        "count": len(rows),
        "default": BUILTIN_PROFILE,
        "profiles": rows,
        "directory": str(store.directory),
    }


def _expanded(document: dict[str, Any], default: Rig) -> dict[str, Any]:
    """Resolve a profile body against ``default`` so it is a whole rig document.

    Two shorthands are accepted, because that is what a UI sends: a key that is missing
    entirely takes the reference rig's definition, and a list of bare names takes those
    channels/positions *as the reference rig defines them* (role, output, coordinates and
    all) rather than as half-specified stubs. Unknown names are refused with the list of
    what is known, which is the answer the sender actually needs.
    """
    reference = default.to_json_dict()
    for key in ("channels", "positions"):
        wanted = document.get(key)
        if wanted is None:
            document[key] = reference[key]
            continue
        if not isinstance(wanted, list) or not wanted:
            raise ApiError.bad_request(
                f"'{key}' must be a non-empty list", got=type(wanted).__name__
            )
        by_name = {str(row["name"]): row for row in reference[key]}
        expanded = []
        for entry in wanted:
            if isinstance(entry, dict):
                expanded.append(entry)
                continue
            if str(entry) in by_name:
                expanded.append(by_name[str(entry)])
                continue
            raise ApiError.bad_request(
                f"unknown {key[:-2]} name {entry!r}",
                known=sorted(by_name),
                note=f"a bare {key[:-2]} name is taken from the reference rig",
            )
        document[key] = expanded
    return document


@router.post("", status_code=201, summary="create or replace a rig profile")
def create_profile(body: ProfileRequest, request: Request) -> dict[str, Any]:
    store: ProfileStore = get_profiles(request)
    name, document, replace = body.resolved(store.default_rig)
    created = name is not None and not store.has(name)
    rig = store.put(name, document, replace=replace)
    profile = rig.name if name is None else name
    return {
        "name": profile,
        "created": created,
        "replaced": not created,
        "profile": store.summary(profile),
        "rig": rig.to_json_dict(),
    }


@router.get("/{name}", summary="read one profile (the validated rig)")
def get_profile(name: str, request: Request) -> dict[str, Any]:
    store: ProfileStore = get_profiles(request)
    rig = store.get(name)
    return {"summary": store.summary(name), "rig": rig.to_json_dict()}


@router.delete("/{name}", summary="delete a stored profile")
def delete_profile(name: str, request: Request) -> dict[str, Any]:
    store: ProfileStore = get_profiles(request)
    store.delete(name)
    return {"deleted": name}


__all__ = ["ProfileRequest", "router"]
