"""The one error envelope every failure is reported in, and the handlers that build it.

A web UI cannot recover from a failure it has to parse prose for, so nothing on
``/api/*`` answers with a bare string or an HTML traceback.  Every non-2xx response is:

.. code-block:: json

    {
      "error": {
        "code": "device_busy",
        "message": "the audio device is in use by session s-...",
        "status": 409,
        "request_id": "9f2c1a7e",
        "details": {"active_session": "s-..."}
      }
    }

``code`` is the stable, machine-checked half (``device_busy``, ``unauthorized``,
``not_found``, ``invalid_request``, ...); ``message`` is the human half and is allowed to
change wording between releases.  ``details`` carries whatever the client needs to act on
- the busy session's id, the pydantic validation errors, the ``problems`` list a
:class:`~minirew.errors.SettingsPlanError` already computed.

``minirew`` raises :class:`~minirew.errors.MinirewError` subclasses everywhere; the
:class:`~fastapi.FastAPI` instance installed here maps each one onto a status and a code,
so the routes raise library errors and this module decides what the wire says.  That is
also what keeps :mod:`minirew.session` free of HTTP vocabulary.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

from ..errors import (
    BackendError,
    BassManagementError,
    CalibrationError,
    CaptureError,
    ConfigError,
    DelayExtractionError,
    DeviceNotFoundError,
    DeviceTransportError,
    DeviceWriteGated,
    HeadroomExceededError,
    MeasurementFailed,
    MinirewError,
    PeqFitError,
    PlanningError,
    SessionCancelled,
    SettingsPlanError,
    SettingsXmlError,
    TargetCurveError,
)
from ..history import HistoryError, SchemaVersionError
from ..logging import get_logger, log_with_fields

#: Reason phrases for the plain HTTP exceptions FastAPI raises itself (unknown route,
#: wrong verb).  Everything else on the API surface goes through :class:`ApiError`.
HTTP_STATUS_CODES: dict[int, str] = {
    400: "bad_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    408: "timeout",
    409: "conflict",
    413: "too_large",
    422: "invalid_request",
    429: "rate_limited",
    500: "internal_error",
    503: "unavailable",
}

#: ``(exception class, status, code)`` in most-derived-first order; see :func:`classify`.
ERROR_MAP: tuple[tuple[type[BaseException], int, str], ...] = (
    (HeadroomExceededError, 422, "headroom_exceeded"),
    (SettingsPlanError, 422, "invalid_write_plan"),
    (SettingsXmlError, 422, "invalid_settings_xml"),
    (BassManagementError, 422, "invalid_bass_management"),
    (PeqFitError, 422, "peq_fit_failed"),
    (TargetCurveError, 400, "invalid_target_curve"),
    (CalibrationError, 400, "invalid_calibration"),
    (ConfigError, 400, "invalid_config"),
    # The minidsp-rs transport (`mini-yyl.6`, `mini-pep.7`): "the daemon is not there" is a
    # service being down, and "this build will not write" is a policy refusal - a client has to
    # be able to tell those apart from a bug, and the second one comes with a checklist.
    (DeviceTransportError, 503, "device_unreachable"),
    (DeviceWriteGated, 403, "device_write_gated"),
    (SchemaVersionError, 503, "store_unavailable"),
    (HistoryError, 400, "invalid_history"),
    (PlanningError, 400, "invalid_plan"),
    (DeviceNotFoundError, 503, "device_not_found"),
    (BackendError, 503, "backend_unavailable"),
    (SessionCancelled, 409, "session_cancelled"),
    (DelayExtractionError, 500, "measurement_failed"),
    (CaptureError, 500, "measurement_failed"),
    (MeasurementFailed, 500, "measurement_failed"),
    (MinirewError, 500, "internal_error"),
)


@dataclass
class ApiError(Exception):
    """A deliberate refusal from a route: status, stable code, message and details."""

    status_code: int
    code: str
    message: str
    details: dict[str, Any] = field(default_factory=dict)
    headers: dict[str, str] = field(default_factory=dict)

    def __str__(self) -> str:  # pragma: no cover - the envelope is what matters
        return f"{self.status_code} {self.code}: {self.message}"

    @classmethod
    def not_found(cls, what: str, **details: Any) -> ApiError:
        return cls(404, "not_found", f"no {what}", details=details)

    @classmethod
    def conflict(cls, message: str, **details: Any) -> ApiError:
        return cls(409, "conflict", message, details=details)

    @classmethod
    def bad_request(cls, message: str, **details: Any) -> ApiError:
        return cls(400, "invalid_request", message, details=details)

    @classmethod
    def unauthorized(cls, message: str, **details: Any) -> ApiError:
        return cls(
            401,
            "unauthorized",
            message,
            details=details,
            headers={"WWW-Authenticate": 'Bearer realm="minirew", error="invalid_token"'},
        )


def classify(exc: BaseException) -> tuple[int, str]:
    """``(status, code)`` for a library exception (first match in :data:`ERROR_MAP`)."""
    for kind, status, code in ERROR_MAP:
        if isinstance(exc, kind):
            return status, code
    return 500, "internal_error"


def error_payload(
    code: str,
    message: str,
    *,
    status: int = 500,
    details: dict[str, Any] | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """The envelope body (the ``error`` object, wrapped once)."""
    error: dict[str, Any] = {"code": code, "message": str(message), "status": int(status)}
    if details:
        error["details"] = details
    if request_id:
        error["request_id"] = request_id
    return {"error": error}


def validation_details(exc: RequestValidationError) -> list[dict[str, str]]:
    """Pydantic's error list, flattened to ``{field, message, type}`` per problem.

    ``loc`` arrives as a path tuple (``('body', 'positions', 0)``); the request half is
    dropped and the rest is dotted, because a UI wants to light up one input.
    """
    problems = []
    for item in exc.errors():
        parts = [str(part) for part in item.get("loc", ())]
        problems.append(
            {
                "field": ".".join(parts[1:]) or "<body>",
                "message": str(item.get("msg", "")),
                "type": str(item.get("type", "")),
            }
        )
    return problems


def _details_for(exc: BaseException) -> dict[str, Any]:
    """Extras a library error carries: ``problems`` (plan refusals) and its class name."""
    details: dict[str, Any] = {"exception": type(exc).__name__}
    problems = getattr(exc, "problems", None)
    if problems:
        details["problems"] = [str(problem) for problem in problems]
    return details


class ErrorBody(BaseModel):
    """The inside of the envelope: a stable code, a sentence, and what to do about it."""

    code: str
    message: str
    status: int
    details: dict[str, Any] = Field(default_factory=dict)
    request_id: str | None = None


class ErrorModel(BaseModel):
    """The body of every non-2xx response (see :func:`error_payload`)."""

    error: ErrorBody


#: Refusal responses worth documenting on every route, with a real example each.  A front
#: end switches on ``error.code``, not on the HTTP status alone, so the codes belong in the
#: OpenAPI document rather than only in a prose README.
DOCUMENTED_ERRORS: dict[int | str, dict[str, Any]] = {
    400: {
        "description": "the body or query was rejected; ``details`` says which field and why",
        "model": ErrorModel,
        "content": {
            "application/json": {
                "example": {
                    "error": {
                        "code": "invalid_request",
                        "message": "unknown measurement kind 'echo'",
                        "status": 400,
                        "details": {"unknown": ["echo"], "kinds": ["sweep", "ir", "level"]},
                    }
                }
            }
        },
    },
    401: {
        "description": "missing or incorrect bearer token",
        "model": ErrorModel,
        "content": {
            "application/json": {
                "example": {
                    "error": {
                        "code": "unauthorized",
                        "message": "missing bearer token",
                        "status": 401,
                    }
                }
            }
        },
    },
    404: {
        "description": "no such session, profile, plan, artefact or job",
        "model": ErrorModel,
        "content": {
            "application/json": {
                "example": {
                    "error": {
                        "code": "not_found",
                        "message": "no session 'run-20260101-000000-aaaa'",
                        "status": 404,
                    }
                }
            }
        },
    },
    409: {
        "description": "the device is busy, or that run id already exists",
        "model": ErrorModel,
        "content": {
            "application/json": {
                "example": {
                    "error": {
                        "code": "device_busy",
                        "message": "the audio device is in use by session run-1 (running);"
                        " one measurement runs at a time",
                        "status": 409,
                        "details": {"active_session": "run-1", "cancel_url": ".../cancel"},
                    }
                }
            }
        },
    },
}


def install_error_handlers(app: FastAPI) -> None:
    """Teach ``app`` to answer every failure with the envelope (never with HTML)."""
    log = get_logger("server")

    def request_id_of(request: Request) -> str | None:
        return getattr(request.state, "request_id", None)

    @app.exception_handler(ApiError)
    async def _api_error(request: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content=error_payload(
                exc.code,
                exc.message,
                status=exc.status_code,
                details=exc.details or None,
                request_id=request_id_of(request),
            ),
            headers=exc.headers or None,
        )

    @app.exception_handler(MinirewError)
    async def _minirew_error(request: Request, exc: MinirewError) -> JSONResponse:
        status, code = classify(exc)
        if status >= 500:
            log.error("minirew error on %s: %s", request.url.path, exc, exc_info=True)
        return JSONResponse(
            status_code=status,
            content=error_payload(
                code,
                str(exc),
                status=status,
                details=_details_for(exc),
                request_id=request_id_of(request),
            ),
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content=error_payload(
                "invalid_request",
                "the request did not validate",
                status=422,
                details={"errors": validation_details(exc)},
                request_id=request_id_of(request),
            ),
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = HTTP_STATUS_CODES.get(int(exc.status_code), "error")
        return JSONResponse(
            status_code=int(exc.status_code),
            content=error_payload(
                code,
                str(exc.detail or code),
                status=int(exc.status_code),
                request_id=request_id_of(request),
            ),
            headers=getattr(exc, "headers", None),
        )

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
        request_id = request_id_of(request)
        log_with_fields(
            log,
            "error",
            f"unhandled error on {request.method} {request.url.path}",
            request_id=request_id,
            error_type=type(exc).__name__,
            error=str(exc),
        )
        log.debug("unhandled error", exc_info=True)
        return JSONResponse(
            status_code=500,
            content=error_payload(
                "internal_error",
                f"{type(exc).__name__}: {exc}",
                status=500,
                request_id=request_id,
            ),
        )


__all__ = [
    "DOCUMENTED_ERRORS",
    "ERROR_MAP",
    "HTTP_STATUS_CODES",
    "ApiError",
    "ErrorBody",
    "ErrorModel",
    "classify",
    "error_payload",
    "install_error_handlers",
    "validation_details",
]
