"""The CLI's client side of the control API (``mini-pep.6``, headless CLI parity).

``minirew serve`` (``mini-pep.1``) exposes the whole rig over HTTP; this module is how the
``minirew`` command line talks to it instead of growing a second implementation of
"start a measurement, fit a plan, hand me the preset".  Every ``--remote`` subcommand is a
thin client: it builds a request body, calls the same documented routes the web console
calls (:meth:`minirew.server.create_app`), prints what came back and chooses an exit code.

Why a stdlib client and not ``httpx``: ``httpx`` is a *dev* dependency (the tests use it),
while the console script has to run on a lab box with whatever the wheel installed.
``urllib.request`` is enough - the API is plain JSON over one origin with a bearer header.

The contract this module keeps:

* **one error path** - a non-2xx answer is raised as :class:`RemoteError`, a subclass of
  :class:`~minirew.errors.MinirewError`, carrying the server's own ``code``/``details``/
  ``request_id`` out of the error envelope, so ``minirew.cli.main`` prints one line on
  stderr and exits ``2`` exactly as it does for a local refusal;
* **no second vocabulary** - status spellings, measurement kinds and verdict words come
  from the server modules, never re-typed here;
* **no hardware, no framework** - importing this module pulls in neither ``sounddevice``
  nor ``fastapi``, so ``minirew --remote ...`` works on a laptop with nothing attached.

``RemoteClient`` is importable on its own (``from minirew.remote import RemoteClient``) for
scripts and for a future ``minirew python`` story; the command wiring lives in
:mod:`minirew.cli`.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .errors import MinirewError
from .util import atomic_write

#: Where a client looks for the server when ``--remote`` was not typed.
ENV_REMOTE = "MINIREW_REMOTE"
#: The bearer token, same variable the server reads (``MINIREW_API_TOKEN``); the console's
#: ``MINIREW_SERVER_TOKEN`` is accepted as an alias so one shell profile drives both.
ENV_TOKEN = "MINIREW_API_TOKEN"
ENV_TOKEN_ALT = "MINIREW_SERVER_TOKEN"
#: A measurement run can be minutes of sweeps; a request is not what takes that long, so
#: this is the per-request socket timeout, not a total budget.
DEFAULT_TIMEOUT_S = 120.0
#: Session statuses that mean "no more events will arrive".  Kept here rather than imported
#: from :mod:`minirew.server.runner` so a client works without the web framework on the
#: path; ``tests/test_cli_remote.py`` pins it against the server's own lists.
TERMINAL_SESSION_STATUSES = (
    "completed",
    "completed_with_errors",
    "failed",
    "cancelled",
    "interrupted",
)


class RemoteError(MinirewError):
    """A failed request: the server's error envelope, as an exception.

    ``code`` is the stable word from the envelope (``not_found``, ``device_busy``,
    ``unauthorized``, ...), which is what a script should switch on; ``message`` is the
    sentence beside it.  ``main`` turns this into ``minirew: RemoteError: ...`` on stderr
    with exit ``2``, so a refused call is never a traceback.
    """

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        code: str = "",
        details: Mapping[str, Any] | None = None,
        request_id: str | None = None,
        url: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = None if status is None else int(status)
        self.code = str(code)
        self.details: dict[str, Any] = dict(details or {})
        self.request_id = request_id
        self.url = url

    def to_json_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"error": self.code or "remote_error", "message": str(self)}
        if self.status is not None:
            payload["status"] = self.status
        if self.details:
            payload["details"] = self.details
        if self.request_id:
            payload["request_id"] = self.request_id
        return payload

    @classmethod
    def from_envelope(cls, status: int, payload: Any, *, url: str | None = None) -> RemoteError:
        """Build one from the documented envelope (``{"error": {...}}``), or about that body."""
        if isinstance(payload, Mapping) and isinstance(payload.get("error"), Mapping):
            block = payload["error"]
            message = str(block.get("message") or block.get("code") or f"HTTP {status}")
            return cls(
                f"{status} {block.get('code') or 'error'}: {message}",
                status=status,
                code=str(block.get("code") or ""),
                details=block.get("details") or {},
                request_id=None if block.get("request_id") is None else str(block["request_id"]),
                url=url,
            )
        text = "" if payload is None else str(payload)
        return cls(
            f"{status} from {url or '?'}: {text[:400] or 'no error message'}",
            status=status,
            code="invalid_error",
            url=url,
        )


@dataclass
class Response:
    """One HTTP answer: the status, the headers and the decoded body."""

    status: int
    url: str
    headers: Mapping[str, str] = field(default_factory=dict)
    body: bytes = b""

    @property
    def content_type(self) -> str:
        for key, value in self.headers.items():
            if str(key).lower() == "content-type":
                return str(value)
        return ""

    def json(self) -> Any:
        if not self.body.strip():
            return {}
        try:
            return json.loads(self.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RemoteError(
                f"{self.status} from {self.url} was not JSON: {exc}",
                status=self.status,
                code="invalid_json",
                url=self.url,
            ) from exc

    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")


class RemoteClient:
    """A bearer-token JSON client for one control API (see the module docstring)."""

    def __init__(
        self,
        url: str,
        *,
        token: str | None = None,
        timeout: float = DEFAULT_TIMEOUT_S,
        user_agent: str = "minirew-cli",
    ) -> None:
        self.base = normalize_url(url)
        self.token = token or None
        self.timeout = float(timeout)
        self.user_agent = user_agent

    def __repr__(self) -> str:  # pragma: no cover - the token is never part of it
        return f"RemoteClient({self.base!r}, auth={bool(self.token)})"

    # -- transport ----------------------------------------------------------

    def url_of(self, path: str, params: Mapping[str, Any] | None = None) -> str:
        """Absolute URL for an API path (``/api/plans`` or a full URL, both fine)."""
        target = path if path.startswith("http") else self.base + "/" + path.lstrip("/")
        query = _query(params)
        return f"{target}{('&' if '?' in target else '?')}{query}" if query else target

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        payload: Any = None,
        headers: Mapping[str, str] | None = None,
        body: bytes | None = None,
        expect: tuple[int, ...] | None = None,
    ) -> Response:
        """One request, decoded, with the error envelope raised as :class:`RemoteError`."""
        url = self.url_of(path, params)
        data = body
        send = dict(headers or {})
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            send.setdefault("Content-Type", "application/json")
        if self.token:
            send.setdefault("Authorization", f"Bearer {self.token}")
        send.setdefault("Accept", "application/json")
        send.setdefault("User-Agent", self.user_agent)
        request = urllib.request.Request(url, data=data, headers=send, method=str(method).upper())
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as handle:
                response = Response(int(handle.status), url, dict(handle.headers), handle.read())
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            decoded: Any
            try:
                decoded = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                decoded = raw.decode("utf-8", errors="replace")
            raise RemoteError.from_envelope(int(exc.code), decoded, url=url) from exc
        except urllib.error.URLError as exc:
            raise RemoteError(
                f"cannot reach {url}: {exc.reason}", code="unreachable", url=url
            ) from exc
        except OSError as exc:  # a socket timeout is an OSError, not a URLError
            raise RemoteError(f"cannot reach {url}: {exc}", code="unreachable", url=url) from exc
        if expect is not None and response.status not in expect:
            raise RemoteError.from_envelope(response.status, _safe_json(response), url=url)
        return response

    def get(self, path: str, **params: Any) -> Any:
        return self.request("GET", path, params=params).json()

    def post(self, path: str, payload: Any = None, **params: Any) -> Any:
        return self.request("POST", path, payload=payload, params=params).json()

    def put(self, path: str, payload: Any = None, **params: Any) -> Any:
        return self.request("PUT", path, payload=payload, params=params).json()

    def delete(self, path: str, **params: Any) -> Any:
        return self.request("DELETE", path, params=params).json()

    def download(
        self,
        path: str,
        dest: str | Path,
        *,
        params: Mapping[str, Any] | None = None,
        sha256: str | None = None,
    ) -> Path:
        """Save one artefact to ``dest`` and verify its digest when one was promised."""
        response = self.request("GET", path, params=params)
        data = response.body
        if sha256:
            got = hashlib.sha256(data).hexdigest()
            if got != str(sha256):
                raise RemoteError(
                    f"{path} did not match the digest it promised: {got[:12]} != {str(sha256)[:12]}",
                    code="digest_mismatch",
                )
        target = Path(dest)
        if target.is_dir() or str(target).endswith(os.sep):
            target = target / Path(urllib.parse.urlparse(path).path).name
        target.parent.mkdir(parents=True, exist_ok=True)
        return atomic_write(target, data)

    def stream_events(
        self, session_id: str, *, last_event_id: int | None = None
    ) -> Iterator[dict[str, Any]]:
        """The session's SSE progress stream, decoded into ``{"event", "data", "id"}`` frames.

        This is the same stream the console reads; a CLI client can carry the header
        ``EventSource`` cannot, so it never needs the ``?access_token=`` escape hatch.
        """
        headers = {"Accept": "text/event-stream", "Cache-Control": "no-cache"}
        if last_event_id:
            headers["Last-Event-ID"] = str(int(last_event_id))
        url = self.url_of(f"/api/sessions/{session_id}/events")
        send = dict(headers)
        if self.token:
            send["Authorization"] = f"Bearer {self.token}"
        request = urllib.request.Request(url, headers=send)
        try:
            handle = urllib.request.urlopen(request, timeout=self.timeout)
        except urllib.error.HTTPError as exc:
            raise RemoteError.from_envelope(int(exc.code), _safe_json(exc), url=url) from exc
        except urllib.error.URLError as exc:
            raise RemoteError(
                f"cannot reach {url}: {exc.reason}", code="unreachable", url=url
            ) from exc
        try:
            yield from _read_sse(handle)
        finally:
            handle.close()

    def wait_for_session(
        self,
        session_id: str,
        *,
        on_event: Any = None,
        follow: bool = True,
        poll_s: float = 0.5,
    ) -> dict[str, Any]:
        """Run a session to its terminal status and return ``GET /api/sessions/{id}``.

        With ``follow`` the progress stream is read (so a script prints live progress);
        a stream that dies mid-run is not allowed to lose the measurement, so the session
        resource is polled to a terminal status either way.
        """
        if follow:
            try:
                for frame in self.stream_events(session_id):
                    if on_event is not None:
                        on_event(frame)
                    if _is_terminal(frame):
                        break
            except RemoteError as exc:
                if exc.code not in {"not_found", "unreachable"}:
                    raise
        while True:
            record = self.session(session_id)
            if str(record.get("status")) in TERMINAL_SESSION_STATUSES:
                return record
            time.sleep(poll_s)

    # -- the documented surface, one method per route -----------------------

    def health(self) -> dict[str, Any]:
        """``GET /api/health`` - the one route that answers without a token."""
        return self.get("/api/health")

    def version(self) -> dict[str, Any]:
        return self.get("/api/version")

    def devices(self) -> dict[str, Any]:
        return self.get("/api/devices")

    def profiles(self) -> dict[str, Any]:
        return self.get("/api/profiles")

    def profile(self, name: str) -> dict[str, Any]:
        return self.get(f"/api/profiles/{urllib.parse.quote(name)}")

    def put_profile(self, document: Mapping[str, Any]) -> dict[str, Any]:
        return self.post("/api/profiles", dict(document))

    def delete_profile(self, name: str) -> dict[str, Any]:
        return self.delete(f"/api/profiles/{urllib.parse.quote(name)}")

    def start_session(self, body: Mapping[str, Any]) -> dict[str, Any]:
        return self.post("/api/sessions", dict(body))

    def sessions(self) -> dict[str, Any]:
        return self.get("/api/sessions")

    def session(self, session_id: str) -> dict[str, Any]:
        return self.get(f"/api/sessions/{session_id}")

    def cancel_session(self, session_id: str) -> dict[str, Any]:
        return self.post(f"/api/sessions/{session_id}/cancel")

    def session_artifacts(self, session_id: str, **params: Any) -> dict[str, Any]:
        return self.get(f"/api/sessions/{session_id}/artifacts", **params)

    def session_file(self, session_id: str, relative: str) -> Response:
        return self.request("GET", f"/api/sessions/{session_id}/artifacts/{relative}")

    def quality_checks(self, session_id: str) -> dict[str, Any]:
        return self.get("/api/quality-checks", session_id=session_id)

    def plots(self, session_id: str, job: str, **params: Any) -> dict[str, Any]:
        return self.get(f"/api/sessions/{session_id}/plots/{job}", **params)

    def optimize(self, body: Mapping[str, Any]) -> dict[str, Any]:
        return self.post("/api/optimize", dict(body))

    def plans(self) -> dict[str, Any]:
        return self.get("/api/plans")

    def plan(self, plan_id: str) -> dict[str, Any]:
        return self.get(f"/api/plans/{plan_id}")

    def plan_artifacts(self, plan_id: str) -> dict[str, Any]:
        return self.get(f"/api/plans/{plan_id}/artifacts")

    def plan_file(self, plan_id: str, relative: str, *, sha: str | None = None) -> Response:
        params = {} if sha is None else {"sha": sha}
        return self.request("GET", f"/api/plans/{plan_id}/files/{relative}", params=params)

    def verify(self, plan_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
        return self.post(f"/api/plans/{plan_id}/verify", dict(body))

    def verification(self, plan_id: str) -> dict[str, Any]:
        return self.get(f"/api/plans/{plan_id}/verification")


# ---------------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------------


def remote_url_of(args: Any) -> str:
    """The server to talk to, from ``--remote`` or ``$MINIREW_REMOTE`` (``""`` for local)."""
    value = getattr(args, "remote", None) or os.environ.get(ENV_REMOTE) or ""
    return str(value).strip()


def token_of(args: Any) -> str | None:
    """The bearer token: ``--token``, then ``$MINIREW_API_TOKEN``, then ``$MINIREW_SERVER_TOKEN``."""
    value = (
        getattr(args, "token", None)
        or os.environ.get(ENV_TOKEN)
        or os.environ.get(ENV_TOKEN_ALT)
        or ""
    )
    text = str(value).strip()
    return text or None


def timeout_of(args: Any) -> float:
    value = getattr(args, "timeout", None)
    if value is None or str(value) == "":
        return DEFAULT_TIMEOUT_S
    try:
        return max(0.1, float(str(value)))
    except ValueError as exc:
        raise MinirewError(f"--timeout wants seconds, got {value!r}") from exc


def normalize_url(url: str) -> str:
    """``localhost:8033`` and ``http://host:8033/`` both name the same server; keep one form."""
    text = str(url).strip().rstrip("/")
    if not text:
        raise MinirewError("--remote wants a URL, e.g. http://127.0.0.1:8080")
    if "://" not in text:
        text = f"http://{text}"
    parts = urllib.parse.urlsplit(text)
    if parts.scheme not in ("http", "https"):
        raise MinirewError(f"--remote must be http:// or https://, got {url!r}")
    if not parts.netloc:
        raise MinirewError(f"--remote has no host: {url!r}")
    return f"{parts.scheme}://{parts.netloc}{parts.path.rstrip('/')}"


def _is_terminal(frame: Mapping[str, Any]) -> bool:
    name = str(frame.get("event") or "")
    return name.startswith("session_") and name not in {"session_started"}


def _read_sse(handle: Any) -> Iterator[dict[str, Any]]:
    """Decode an ``text/event-stream`` byte stream into frames (``data`` is parsed JSON)."""
    event: dict[str, Any] = {}
    data: list[str] = []
    for raw in handle:
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        if line.startswith(":"):  # a keepalive comment
            continue
        if not line:
            if event or data:
                frame = dict(event)
                text = "\n".join(data)
                frame["data"] = _loads(text) if text else {}
                yield frame
            event, data = {}, []
            continue
        field, _, value = line.partition(":")
        value = value[1:] if value.startswith(" ") else value
        if field == "data":
            data.append(value)
        elif field in ("event", "id", "retry"):
            event[field] = value


def _loads(text: str) -> Any:
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def _safe_json(source: Any) -> Any:
    """Best-effort JSON out of an error body (``HTTPError`` or a ``Response``)."""
    raw = getattr(source, "body", None)
    if raw is None:
        try:
            raw = source.read()  # type: ignore[union-attr]
        except Exception:  # noqa: BLE001 - an unreadable body is not worth another error
            return None
    try:
        return json.loads(bytes(raw).decode("utf-8"))
    except Exception:  # noqa: BLE001
        return None


def _query(params: Mapping[str, Any] | None) -> str:
    if not params:
        return ""
    pairs = {
        key: (
            "" if value is None else str(value).lower() if isinstance(value, bool) else str(value)
        )
        for key, value in params.items()
        if value is not None
    }
    return urllib.parse.urlencode(pairs)


__all__ = [
    "DEFAULT_TIMEOUT_S",
    "ENV_REMOTE",
    "ENV_TOKEN",
    "ENV_TOKEN_ALT",
    "TERMINAL_SESSION_STATUSES",
    "RemoteClient",
    "RemoteError",
    "Response",
    "normalize_url",
    "remote_url_of",
    "timeout_of",
    "token_of",
]
