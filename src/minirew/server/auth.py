"""Bearer-token auth and the request-scoped accessors the routes depend on.

One token, compared in constant time, on every ``/api/*`` route except ``/api/health``:

::

    Authorization: Bearer <token>

``HTTPBearer(auto_error=False)`` is used only so OpenAPI advertises the scheme and the
``Authorize`` button on ``/docs`` works; the accept/refuse decision is
:func:`check_token` below, which answers ``401`` with the API's own envelope and a
``WWW-Authenticate`` header instead of FastAPI's default ``403``.

Two deliberate extras:

* ``?access_token=`` is accepted **on the SSE stream only** - ``EventSource`` cannot set
  request headers, and the alternatives (a cookie, a signed one-shot URL) are worse for a
  LAN tool.  Query strings land in access logs, which is why the token is not accepted in
  a query parameter anywhere else.
* no token configured means auth is off, and it is only allowed on a loopback bind
  (see :meth:`minirew.server.settings.ServerSettings.validate`).
"""

from __future__ import annotations

import hmac

from fastapi import Depends, Query, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from ..logging import get_logger, log_with_fields
from .errors import ApiError
from .settings import ServerSettings

#: Declared so ``/docs`` shows an Authorize box and the OpenAPI has a securityScheme.
bearer_scheme = HTTPBearer(auto_error=False, description="Bearer token from --token")

log = get_logger("server")


def settings_of(request: Request) -> ServerSettings:
    return request.app.state.settings


def get_hub(request: Request):
    """The :class:`~minirew.server.runner.SessionHub` this app was created with."""
    return request.app.state.hub


def get_profiles(request: Request):
    """The :class:`~minirew.server.store.ProfileStore` this app was created with."""
    return request.app.state.profiles


def get_plans(request: Request):
    """The :class:`~minirew.server.plans.PlanStore` this app was created with."""
    return request.app.state.plans


def check_token(settings: ServerSettings, presented: str | None, *, where: str = "header") -> None:
    """Refuse (401) unless ``presented`` matches the configured token.

    Auth off is a *configuration*, not a per-request question: with no token configured
    every request passes, and it is the server's start-up check that keeps that off the
    public network.
    """
    if not settings.auth_required:
        return
    if presented and hmac.compare_digest(str(presented), str(settings.token)):
        return
    log_with_fields(
        log,
        "warning",
        "rejected a request without a valid bearer token",
        token_from=where,
    )
    raise ApiError.unauthorized(
        "missing or invalid bearer token" if presented is None else "invalid bearer token",
        scheme="bearer",
    )


def request_client(request: Request) -> str:
    """Best-effort client identity for the log (``ip:port``, or ``unknown``)."""
    client = getattr(request, "client", None)
    if client is None:
        return "unknown"
    return f"{client.host}:{client.port}"


async def require_token(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> str | None:
    """Route dependency: the request carries the token (or auth is off)."""
    presented = None if credentials is None else str(credentials.credentials)
    if presented is None:
        header = request.headers.get("authorization")
        if header and header.lower().startswith("bearer "):
            presented = header.split(" ", 1)[1].strip()
    check_token(settings_of(request), presented)
    return presented


async def require_token_for_stream(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    access_token: str | None = Query(
        None, description="bearer token, for EventSource clients that cannot set headers"
    ),
) -> str | None:
    """As :func:`require_token`, but also accepting ``?access_token=`` (SSE only)."""
    presented = None if credentials is None else str(credentials.credentials)
    where = "header"
    if presented is None and access_token:
        presented = access_token
        where = "query"
    check_token(settings_of(request), presented, where=where)
    return presented


__all__ = [
    "bearer_scheme",
    "check_token",
    "get_hub",
    "get_plans",
    "get_profiles",
    "request_client",
    "require_token",
    "require_token_for_stream",
    "settings_of",
]
