"""The control API: FastAPI over the measurement session, on one audio device at a time.

``minirew serve`` hosts this; ``uvicorn minirew.server.asgi:app`` can too.  The package is
laid out by who owns what, because the interesting decisions are all ownership decisions:

:mod:`~minirew.server.settings`
    bind address, port, token, store root - and the policy that a routable bind needs a
    token.
:mod:`~minirew.server.app`
    :func:`~minirew.server.app.create_app`, the request log, the system routes, and
    :func:`~minirew.server.app.serve` (uvicorn).
:mod:`~minirew.server.sessions`
    ``/api/sessions`` - start, status, cancel, SSE events, artefacts.
:mod:`~minirew.server.runner`
    the session hub: the single-session device lock, the worker threads, cooperative
    cancel, and ``api.json``/``levels.csv`` in the run directory.
:mod:`~minirew.server.progress`
    the per-session event ring behind the SSE stream.
:mod:`~minirew.server.profiles` / :mod:`~minirew.server.store`
    ``/api/profiles`` and the rig-profile store (validated by :class:`~minirew.rig.Rig`),
    plus the path rules that jail a client inside one run directory.
:mod:`~minirew.server.plans`
    ``POST /api/optimize`` and ``/api/plans``: the optimiser's artefacts, addressable by
    meaning (``report``, ``xml``, ``rew:L``) instead of by path.
:mod:`~minirew.server.errors`
    the one error envelope, and the map from :class:`~minirew.errors.MinirewError` to a
    status and a stable ``code``.
:mod:`~minirew.server.auth`
    bearer-token auth, including the one exception the SSE stream needs.

Nothing in here imports ``sounddevice`` or opens a stream: the audio-touching parts are
injected through ``backend_factory``, which is how the CI suite runs the entire API -
including a full 7-channel measurement - against
:class:`~minirew.audio_io.FakeBackend`.
"""

from __future__ import annotations

from .app import API_SCHEMA, create_app, create_default_app, serve
from .errors import ApiError, error_payload
from .progress import EVENT_TYPES, TERMINAL_EVENT_TYPES, ProgressEvent, ProgressLog
from .runner import (
    DEFAULT_KINDS,
    MEASUREMENT_KINDS,
    SESSION_STATUSES,
    RunContext,
    SessionHub,
    SessionRecord,
    resolve_kinds,
)
from .settings import ServerSettings
from .store import ProfileStore

__all__ = [
    "API_SCHEMA",
    "DEFAULT_KINDS",
    "EVENT_TYPES",
    "MEASUREMENT_KINDS",
    "SESSION_STATUSES",
    "TERMINAL_EVENT_TYPES",
    "ApiError",
    "ProfileStore",
    "ProgressEvent",
    "ProgressLog",
    "RunContext",
    "ServerSettings",
    "SessionHub",
    "SessionRecord",
    "create_app",
    "create_default_app",
    "error_payload",
    "resolve_kinds",
    "serve",
]
