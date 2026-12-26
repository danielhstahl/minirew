"""``create_app`` - the FastAPI application, and ``serve`` - the uvicorn entry point.

The app is a factory, not a module-level singleton, because everything that touches
hardware is injected:

.. code-block:: python

    app = create_app(ServerSettings(root="srv"), backend_factory=my_backend_for)

``backend_factory`` is how CI runs the *whole* API against
:class:`~minirew.audio_io.FakeBackend` (a test double can gate, clip or go dead on
command), and it is the seam a real deployment will use when the Flex HT gains a
configuration path.  Nothing else in the request path reaches for a sound card: the session
hub calls the factory, the plans and profiles never touch audio at all.

Two defaults are worth stating because they are policy:

* ``/docs`` and ``/openapi.json`` are on by default - the ticket asked for them, and a
  bearer token does not make documentation secret but it does make it unindexed;
* only ``/api/health`` answers without a token, so a systemd or Docker healthcheck can
  work without a secret.  Everything else under ``/api`` requires the bearer token, and
  ``minirew serve`` refuses to bind a routable address without one.
"""

from __future__ import annotations

import contextlib
import sys
import time
import uuid
from typing import Any

from fastapi import Depends, FastAPI, Query, Request

from .. import __version__
from ..calibration import WEIGHTINGS
from ..compare import DIFF_VERDICTS
from ..errors import MinirewError
from ..history import HistoryStore
from ..logging import get_logger, log_with_fields
from ..rig import CHANNEL_KINDS
from ..transfer import SMOOTHING_FRACTIONS
from ..util import Duration
from .auth import get_hub, require_token
from .device import DeviceBook, install_device_state
from .device import router as device_router
from .errors import DOCUMENTED_ERRORS, install_error_handlers
from .history import router as history_router
from .plans import PLAN_ARTIFACTS, VERIFY_VERDICTS, PlanStore
from .plans import router as plans_router
from .plots import router as plots_router
from .profiles import router as profiles_router
from .progress import EVENT_TYPES
from .quality import QC_VERDICTS, qc_summary
from .runner import MEASUREMENT_KINDS, SESSION_STATUSES, SessionHub
from .sessions import router as sessions_router
from .settings import ServerSettings
from .store import ProfileStore
from .web import UI_PATH, redirect_to_ui
from .web import prefers_html as _prefers_html
from .web import router as web_router

#: Advertised in ``/openapi.json`` and ``GET /api/version`` so a client can check what it
#: is talking to before it relies on the shapes.
API_SCHEMA = "minirew-api/1"
#: The one tag order that reads sensibly in ``/docs``.
TAGS_METADATA: list[dict[str, str]] = [
    {"name": "sessions", "description": "measurement sessions: start, watch, cancel, download"},
    {"name": "optimizer", "description": "POST /api/optimize and the plans it writes"},
    {"name": "profiles", "description": "rig profiles a session can be started from"},
    {
        "name": "device",
        "description": "the Flex HT itself through the minidsp-rs daemon: status, presets, input"
        " source, master gain/mute, channel labels (writes are gated, see ADR 0004)",
    },
    {
        "name": "history",
        "description": "the store: list, get, annotate, diff and prune every artefact, plus "
        "stored calibrations, target curves and preset versions",
    },
    {"name": "system", "description": "health, version, devices"},
    {
        "name": "ui",
        "description": "the single-page console and its assets (served without a token)",
    },
]


def create_app(
    settings: ServerSettings | None = None,
    *,
    config: Any = None,
    backend_factory: Any = None,
    profiles: ProfileStore | None = None,
    hub: SessionHub | None = None,
    plans: PlanStore | None = None,
    history: HistoryStore | None = None,
    device_client_factory: Any = None,
    device_book: DeviceBook | None = None,
) -> FastAPI:
    """Build the API app.  Every hardware-facing collaborator is injectable."""
    resolved = settings or ServerSettings.resolve()
    if config is not None:
        resolved = resolved.with_(config=config)
    resolved = resolved.ensure_dirs()
    app = FastAPI(
        title="minirew control API",
        version=__version__,
        summary="Remote control for a UMIK-2 + miniDSP Flex HT measurement rig.",
        description=(
            "One measurement at a time, bearer-token authenticated, with an SSE progress "
            "stream per session.  A session id is a run id: the same directory "
            "`minirew summary --run-id` reads.  See `docs/api.md` for the contract, "
            "including the error envelope and the event types."
        ),
        openapi_url="/openapi.json",
        docs_url="/docs",
        redoc_url="/redoc",
        openapi_tags=TAGS_METADATA,
        servers=[{"url": resolved.url, "description": "this server"}],
    )
    app.state.settings = resolved
    app.state.profiles = profiles or ProfileStore(
        resolved.profiles_dir, default_rig=_default_rig(resolved.config)
    )
    app.state.hub = hub or SessionHub(
        runs_dir=resolved.runs_dir,
        profiles=app.state.profiles,
        backend_factory=backend_factory,
        max_events=resolved.max_events,
        backend=resolved.backend,
    )
    app.state.plans = plans or PlanStore(
        resolved.plans_dir,
        runs_dir=resolved.runs_dir,
        config=resolved.config or _default_config(),
    )
    # One index over all of it (mini-pep.4): sessions, plans, profiles, presets, calibrations
    # and target curves, each with an id, a timestamp, an inputs hash and a note.  Injectable
    # for the same reason the hub is: a test (or a second deployment) may keep its history
    # somewhere else than where its runs live.
    app.state.history = history or HistoryStore(resolved.store_roots)
    # The live box (`mini-pep.7`): a daemon-client factory and the book of names the operator
    # gives the preset slots.  Both injectable, because CI has no daemon on the default socket -
    # the tests run every /api/device route against a fake one, and a deployment that keeps the
    # daemon somewhere unusual points the factory there instead of at $MINIREW_MINIDSP_URL.
    install_device_state(
        app,
        settings=resolved,
        client_factory=device_client_factory,
        book=device_book,
    )
    app.state.started_at = time.time()

    install_error_handlers(app)
    install_request_log(app, resolved)
    install_system_routes(app)
    # Every guarded route documents the envelope it refuses with (see DOCUMENTED_ERRORS):
    # a client switches on error.code, so the codes belong in the OpenAPI document.
    for router in (
        profiles_router,
        sessions_router,
        plots_router,
        plans_router,
        history_router,
        device_router,
    ):
        app.include_router(router, responses=DOCUMENTED_ERRORS)
    if resolved.ui:
        # The console is public like /docs (its API calls still carry the token), and
        # `--no-ui` leaves it off for a deployment that only wants the machine-readable half.
        app.include_router(web_router)
    return app


# ---------------------------------------------------------------------------------
# middleware
# ---------------------------------------------------------------------------------


def install_request_log(app: FastAPI, settings: ServerSettings) -> None:
    """One structured line per request, plus a response ``X-Request-Id`` to quote.

    The fields land in :func:`minirew.logging.log_with_fields`, which means they are free
    text in the ``text`` log format and real JSON keys in the ``json`` one - the same
    ``--log-format json`` switch the rest of the package uses, no second logging stack.
    """
    log = get_logger("server")

    @app.middleware("http")
    async def _log_request(request: Request, call_next: Any) -> Any:
        request_id = uuid.uuid4().hex[:8]
        request.state.request_id = request_id
        timer = Duration.start()
        status = 500
        try:
            response = await call_next(request)
            status = int(response.status_code)
        finally:
            if settings.log_requests and request.url.path.startswith("/api"):
                level = "warning" if status >= 500 else "info"
                log_with_fields(
                    log,
                    level,
                    f"{request.method} {request.url.path} -> {status}",
                    request_id=request_id,
                    method=request.method,
                    path=request.url.path,
                    status=status,
                    duration_ms=round(timer.seconds * 1000.0, 1),
                    client=request_client_of(request),
                )
        response.headers["X-Request-Id"] = request_id
        return response


def request_client_of(request: Request) -> str:
    client = getattr(request, "client", None)
    return "unknown" if client is None else f"{client.host}:{client.port}"


# ---------------------------------------------------------------------------------
# system routes
# ---------------------------------------------------------------------------------


def install_system_routes(app: FastAPI) -> None:
    """``/``, ``/api/health``, ``/api/version``, ``GET /api/devices``, ``GET /api/quality-checks``."""

    @app.get("/", tags=["system"], summary="what this is (a browser is sent to the console)")
    def index(request: Request) -> Any:
        if getattr(request.app.state.settings, "ui", False) and _prefers_html(request):
            return redirect_to_ui()
        return {
            "name": "minirew control API",
            "version": __version__,
            "api": API_SCHEMA,
            "docs": "/docs",
            "openapi": "/openapi.json",
            "health": "/api/health",
            "ui": UI_PATH if getattr(request.app.state.settings, "ui", False) else None,
        }

    @app.get("/api/health", tags=["system"], summary="liveness (no token required)")
    def health(request: Request) -> dict[str, Any]:
        """Unauthenticated on purpose: a healthcheck should not need the secret."""
        hub = get_hub(request)
        settings: ServerSettings = request.app.state.settings
        return {
            "status": "ok",
            "version": __version__,
            "api": API_SCHEMA,
            "auth": settings.auth_required,
            "backend": settings.backend,
            "active_session": hub.active_session,
            "uptime_s": round(
                time.time() - float(getattr(app.state, "started_at", time.time())), 3
            ),
        }

    @app.get(
        "/api/version",
        tags=["system"],
        summary="version and the API's vocabulary",
        dependencies=[Depends(require_token)],
        responses={401: DOCUMENTED_ERRORS[401]},
    )
    def version() -> dict[str, Any]:
        """The enums a client switches on, so nothing has to guess at spellings.

        The extra blocks are the console's dropdowns: a front end that hard-codes
        ``satellite``/``sub``/``full`` drifts the day a kind is added, and this costs one
        request per page load.
        """
        return {
            "version": __version__,
            "api": API_SCHEMA,
            "measurement_kinds": list(MEASUREMENT_KINDS),
            "session_statuses": list(SESSION_STATUSES),
            "event_types": list(EVENT_TYPES),
            "plan_artefact_kinds": sorted(PLAN_ARTIFACTS),
            "verification_verdicts": list(VERIFY_VERDICTS),
            "channel_kinds": list(CHANNEL_KINDS),
            "spl_weightings": list(WEIGHTINGS),
            "spl_time_weights": ["fast", "slow"],
            "mic_capsules": ["left", "right", "first", "mean"],
            "smoothing_options": [f"1/{n}" for n in SMOOTHING_FRACTIONS],
            "qc_verdicts": list(QC_VERDICTS),
            "diff_verdicts": list(DIFF_VERDICTS),
            "history": app.state.history.version() if hasattr(app.state, "history") else None,
            "ui": UI_PATH if getattr(app.state.settings, "ui", False) else None,
        }

    @app.get(
        "/api/quality-checks",
        tags=["system"],
        summary="the QC verdicts of a session that is on disk",
        dependencies=[Depends(require_token)],
        responses={
            401: DOCUMENTED_ERRORS[401],
            404: DOCUMENTED_ERRORS[404],
        },
    )
    def quality_checks(
        request: Request,
        session_id: str = Query(..., description="session id (the run id it was stored under)"),
    ) -> dict[str, Any]:
        """The same verdicts as the session resource's ``qc``, for a run nobody is watching.

        Exists so a script can gate on QC without keeping a session in memory - it is the
        route behind ``minirew quality-checks --remote`` (``mini-pep.6``), and it answers
        with :func:`~minirew.server.quality.qc_summary`'s ``ok`` so the CLI's exit code and
        the API's verdict are the same decision.
        """
        hub: SessionHub = get_hub(request)
        hub.get(session_id)  # a session nobody knows about is a 404, not an empty table
        rows = hub.qc(session_id)
        return {
            "session_id": session_id,
            "count": len(rows),
            "checks": rows,
            **qc_summary(rows),
        }

    @app.get(
        "/api/devices",
        tags=["system"],
        summary="audio devices the backend sees",
        dependencies=[Depends(require_token)],
        responses={401: DOCUMENTED_ERRORS[401], 503: {"description": "the backend could not open"}},
    )
    def devices(request: Request) -> dict[str, Any]:
        """``minirew devices`` over HTTP (opens the backend, lists, closes it)."""
        hub = get_hub(request)
        settings: ServerSettings = request.app.state.settings
        rows = hub.probe_devices()
        return {"backend": settings.backend, "count": len(rows), "devices": rows}


# ---------------------------------------------------------------------------------
# the CLI entry point
# ---------------------------------------------------------------------------------


def uvicorn_kwargs(settings: ServerSettings, *, dev: bool = False) -> dict[str, Any]:
    """The ``uvicorn.run`` keyword arguments for these settings (kept apart so it is testable).

    ``log_config=None`` is not decoration: without it uvicorn installs its own logging
    configuration and ``minirew --log-format json`` stops meaning anything.
    """
    kwargs: dict[str, Any] = {
        "host": settings.bind,
        "port": int(settings.port),
        "log_config": None,
    }
    if dev:
        # Reload needs an import string, hence minirew.server.asgi and the factory flag.
        kwargs.update({"factory": True, "reload": True, "reload_dirs": ["src"]})
    return kwargs


def serve(
    settings: ServerSettings,
    *,
    app: FastAPI | None = None,
    dev: bool = False,
    banner: bool = True,
) -> int:
    """Run the API until interrupted (this is what ``minirew serve`` calls)."""
    settings.validate()
    settings.ensure_dirs()
    if banner:
        banner_text(settings, stream=sys.stderr)
    import uvicorn

    kwargs = uvicorn_kwargs(settings, dev=dev)
    target: Any = "minirew.server.asgi:app" if dev else (app or create_app(settings))
    uvicorn.run(target, **kwargs)
    return 0


def banner_text(settings: ServerSettings, *, stream: Any = None) -> None:
    """Where the server is listening and how it is guarded, on stderr before the bind."""
    auth = "bearer token required" if settings.auth_required else "DISABLED (no token given)"
    front = f"console at {UI_PATH}, docs at /docs" if settings.ui else "API only, docs at /docs"
    lines = [
        f"minirew {__version__} control API on {settings.url} ({front})",
        f"  auth: {auth}",
        f"  run store: {settings.runs_dir}  backend: {settings.backend}",
        f"  history: {settings.data_dir}",
    ]
    print("\n".join(lines), file=stream if stream is not None else sys.stderr)


def _default_rig(config: Any) -> Any:
    """The rig the operator's config describes, or ``None`` for the library reference rig.

    A config file with a half-filled ``[layout]`` must not stop the server from starting,
    and the built-in 5.2 rig is a fine thing to serve when the file cannot be bridged.
    """
    if config is None:
        return None
    with contextlib.suppress(MinirewError):
        return config.to_rig()
    return None


def _default_config() -> Any:
    """The built-in operator config, for a server created without one."""
    from ..config import AppConfig

    return AppConfig()


def create_default_app() -> FastAPI:
    """``ServerSettings.from_env`` + :func:`create_app` (the ``--dev``/uvicorn entry point)."""
    return create_app(ServerSettings.resolve())


# Keep the request-scoped accessor importable from here (the routes use it, and the docs
# point at this module as the place the wiring is visible).
__all__ = [
    "API_SCHEMA",
    "TAGS_METADATA",
    "banner_text",
    "create_app",
    "create_default_app",
    "install_error_handlers",
    "install_request_log",
    "install_system_routes",
    "request_client_of",
    "serve",
    "uvicorn_kwargs",
]
