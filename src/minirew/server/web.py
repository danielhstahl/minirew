"""Serving the web console: the single-page front end and its assets (``mini-pep.2``).

The UI is static files - one HTML document, four plain scripts, one stylesheet - shipped
inside the package and served from here.  There is deliberately no build step, no bundler
and no CDN: ``minirew serve`` is one process that must work on a laptop on a train with the
network down, and a front end that needs ``npm`` to change is a front end nobody in this
project will keep current.

Two things are policy:

* **the console itself is not secret, the API is.**  ``/ui`` and its assets answer without a
  token, exactly like ``/docs`` already does: the HTML says nothing worth stealing, and a
  token in a URL would leak it into logs and history for no benefit.  Every *call* the page
  makes still needs the bearer token, which the operator pastes in once and the browser
  remembers in ``localStorage`` (or hands over once through ``#token=`` - a fragment, which
  no access log ever sees).
* **asset paths are jailed**.  ``/ui/{path}`` goes through the same
  :func:`~minirew.server.store.resolve_inside` rule as a run artefact, so ``/ui/../../etc``
  is a 400 and the only files reachable are the ones shipped next to this module.

``minirew serve --no-ui`` (or ``[api] ui = false``) leaves the API and drops the console, for
a deployment that only wants the machine-readable half.
"""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse

from .errors import ApiError
from .store import resolve_inside

#: The shipped front end, next to this module (see ``pyproject``'s package data).
STATIC_DIR = Path(__file__).resolve().parent / "static"
#: Where the operator's browser lands.
UI_PATH = "/ui"
#: The document that starts the app (and the only asset that must never be cached hard).
UI_INDEX = "index.html"
#: What each extension is served as.  Anything not here is refused rather than guessed at,
#: so the console cannot be talked into serving a file with a misleading ``Content-Type``.
UI_MEDIA_TYPES: dict[str, str] = {
    ".css": "text/css",
    ".html": "text/html",
    ".js": "text/javascript",
    ".json": "application/json",
    ".map": "application/json",
    ".svg": "image/svg+xml",
    ".txt": "text/plain",
    ".webmanifest": "application/manifest+json",
}
#: Assets get a short cache: the files change when the package is upgraded, and a phone
#: holding a stale app.js is the worst kind of "it worked on the laptop".
ASSET_CACHE = "public, max-age=60"
INDEX_CACHE = "no-cache"

router = APIRouter(tags=["ui"])


def asset_names() -> list[str]:
    """Every shipped asset (used by the tests and by the CI render check)."""
    if not STATIC_DIR.is_dir():  # pragma: no cover - a package built without its data
        return []
    return sorted(path.name for path in STATIC_DIR.iterdir() if path.is_file())


def read_asset(name: str) -> Path:
    """One shipped asset's path, refused if it is not one (jailed, like every other path)."""
    path = resolve_inside(STATIC_DIR, name)
    if not path.is_file():
        raise ApiError.not_found(f"UI asset {name!r}", asset=name)
    if path.suffix.lower() not in UI_MEDIA_TYPES:
        raise ApiError.bad_request(
            f"UI asset {name!r} has no known media type", asset=name, known=sorted(UI_MEDIA_TYPES)
        )
    return path


def prefers_html(request: Request) -> bool:
    """Whether a client asked for HTML (a browser at ``/``) rather than JSON (a script).

    ``curl`` and ``httpx`` send ``Accept: */*``, which is not a preference for HTML; a
    browser sends ``text/html`` first.  So the API keeps its JSON root for clients that did
    not say, and a person typing the address gets the console.
    """
    accept = str(request.headers.get("accept") or "")
    if not accept:
        return False
    html, json_ = accept.find("text/html"), accept.find("application/json")
    if html < 0:
        return False
    if json_ < 0:
        return True
    return html < json_


@router.get(UI_PATH, summary="the web console (one page, no build step)")
@router.get(UI_PATH + "/", include_in_schema=False)
def ui_index() -> HTMLResponse:
    """The single-page console: rig editor, one-click measurement, live progress, plots."""
    index = read_asset(UI_INDEX)
    return HTMLResponse(index.read_text(encoding="utf-8"), headers={"Cache-Control": INDEX_CACHE})


@router.get(UI_PATH + "/{asset:path}", summary="a console asset (script, stylesheet, icon)")
def ui_asset(asset: str) -> FileResponse:
    """One shipped asset, jailed to the package's ``static`` directory."""
    path = read_asset(asset)
    return FileResponse(
        path,
        media_type=UI_MEDIA_TYPES[path.suffix.lower()],
        headers={"Cache-Control": ASSET_CACHE},
    )


def ui_url_for(request: Request) -> str:
    """Where the console is on *this* server (used by the JSON index at ``/``)."""
    return f"{UI_PATH}"


def redirect_to_ui() -> RedirectResponse:
    """What a browser gets at ``/``."""
    return RedirectResponse(UI_PATH, status_code=307)


__all__ = [
    "ASSET_CACHE",
    "INDEX_CACHE",
    "STATIC_DIR",
    "UI_INDEX",
    "UI_MEDIA_TYPES",
    "UI_PATH",
    "asset_names",
    "prefers_html",
    "read_asset",
    "redirect_to_ui",
    "router",
    "ui_url_for",
]
