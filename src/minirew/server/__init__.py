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
:mod:`~minirew.server.quality`
    the QC verdict rules - one function, shared by the SSE event, the run journal, the
    plot endpoint, ``GET /api/quality-checks`` and ``minirew quality-checks``.
:mod:`~minirew.server.auth`
    bearer-token auth, including the one exception the SSE stream needs.

Nothing in here imports ``sounddevice`` or opens a stream: the audio-touching parts are
injected through ``backend_factory``, which is how the CI suite runs the entire API -
including a full 7-channel measurement - against
:class:`~minirew.audio_io.FakeBackend`.

**Why every name below is resolved lazily.** ``minirew.quality`` rules, the profile format
in :mod:`~minirew.server.store` and the kind vocabulary in :mod:`~minirew.server.runner`
are shared with the command line (``mini-pep.6``): ``minirew quality-checks``, ``minirew
profiles`` and ``minirew measure spl`` all read one of them, and none of those commands may
drag in ``fastapi`` - a machine that only measures does not install a web framework, and
the CLI's import cost is a second of startup on every shell call.  So the package imports
nothing at module scope and :func:`__getattr__` resolves a public name from the module that
owns it the first time it is touched (PEP 562).
"""

from __future__ import annotations

from typing import Any

#: ``{public name: module that owns it}`` - resolved by :func:`__getattr__` on first use.
_EXPORTS: dict[str, str] = {
    "API_SCHEMA": "app",
    "create_app": "app",
    "create_default_app": "app",
    "serve": "app",
    "ApiError": "errors",
    "error_payload": "errors",
    "EVENT_TYPES": "progress",
    "TERMINAL_EVENT_TYPES": "progress",
    "ProgressEvent": "progress",
    "ProgressLog": "progress",
    "DEFAULT_KINDS": "runner",
    "MEASUREMENT_KINDS": "runner",
    "SESSION_STATUSES": "runner",
    "RunContext": "runner",
    "SessionHub": "runner",
    "SessionRecord": "runner",
    "resolve_kinds": "runner",
    "ServerSettings": "settings",
    "ProfileStore": "store",
    "QcThresholds": "quality",
    "qc_from_journal": "quality",
    "qc_row": "quality",
}

__all__ = sorted(_EXPORTS)


def __getattr__(name: str) -> Any:
    """Resolve one public name from its owning module (see the module docstring)."""
    module_name = _EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module

    value = getattr(import_module(f"{__name__}.{module_name}"), name)
    globals()[name] = value  # one lookup per name, like a normal module attribute
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_EXPORTS))
