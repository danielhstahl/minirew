"""What :func:`minirew.server.create_app` binds to, and which directories it owns.

Three sources of truth feed one frozen object, most-specific first:

1. explicit keyword arguments (what ``minirew serve --bind --port --token`` passes),
2. the environment (``MINIREW_API_TOKEN``, ``MINIREW_API_BIND``, ``MINIREW_API_PORT``,
   ``MINIREW_API_ROOT``) - the token belongs in an environment file or a systemd
   ``DropIn``, never in a committed config file,
3. the operator config file's ``[api]`` section (:class:`~minirew.config.ApiConfig`).

The settings own the three directories the API writes into.  The run store *is* the
``--root`` the CLI already uses, so a session started over HTTP is the same directory
``minirew summary --run-id`` reads, and the two directories the API adds live beside the
runs (neither holds a ``manifest.json``, so nothing mistakes them for a session):

::

    <root>/<run-id>/               the measurement sessions (minirew.session.MeasurementStore)
    <root>/profiles/<name>.json     the rig profiles POSTed by the UI
    <root>/plans/<plan-id>/         the optimiser plans and their artefacts

and one more directory that is *not* under ``--root``, because it belongs to the installation
rather than to one rig's measurements (``mini-pep.4``): ``<data>``, default
``~/.local/share/minirew``, holding the SQLite history index and the shared assets - mic
calibrations, target curves and preset versions - that a plan or a session refers to by name.
Point ``--data-dir`` at a directory and say nothing about ``--root`` and the runs move under it
too, which is what a single-directory deployment wants.

and it carries one policy worth stating out loud: a server that listens on a routable
address without a bearer token is refused by :meth:`ServerSettings.validate` unless the
operator says ``--allow-unauthenticated``.  The API can drive power into loudspeakers;
"it did not occur to me that this port is on the office VLAN" is the accident to prevent.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from ..config import AppConfig, load_config
from ..errors import ConfigError
from ..history import DataDir, StoreRoots, default_data_dir
from .web import UI_PATH

#: Environment overrides, applied between the config file and the command line.
ENV_API_TOKEN = "MINIREW_API_TOKEN"
ENV_API_BIND = "MINIREW_API_BIND"
ENV_API_PORT = "MINIREW_API_PORT"
ENV_API_ROOT = "MINIREW_API_ROOT"
#: Where the history index and the shared assets live (see :mod:`minirew.history`).
ENV_DATA_DIR = "MINIREW_DATA_DIR"
#: What counts as "this machine only" for the token policy.
LOOPBACK_BINDS = ("127.0.0.1", "127.0.0.53", "localhost", "::1")
#: The run root used when neither the config file nor ``--root`` says.
DEFAULT_RUNS_ROOT = "runs"


@dataclass(frozen=True)
class ServerSettings:
    """Resolved server configuration (see the module docstring for the precedence)."""

    #: Store root: ``--root``/``[api] root``, holding the run directories plus
    #: ``profiles/`` and ``plans/`` beside them.
    root: Path = Path(DEFAULT_RUNS_ROOT)
    #: The data dir: history index, mic calibrations, target curves, preset versions.
    data_dir: Path = field(default_factory=default_data_dir)
    bind: str = "127.0.0.1"
    port: int = 8080
    #: Bearer token every request must carry (``None`` turns auth off).
    token: str | None = None
    #: Progress events kept per session for the SSE stream and late subscribers.
    max_events: int = 512
    #: One structured log line per request.
    log_requests: bool = True
    #: Serve the web console at ``/ui`` (off with ``--no-ui`` / ``[api] ui = false``).
    ui: bool = True
    #: Audio backend name handed to :func:`minirew.audio_io.get_backend`.
    backend: str = "fake"
    #: The config file the ``[api]``/``[optimizer]`` sections came from, if any.
    config_path: str | None = None
    #: Deliberate opt-out of the token requirement on a routable bind.
    allow_unauthenticated: bool = False
    #: Config object the optimiser reads its limits from (kept, not flattened: the plan
    #: code wants the whole ``[optimizer]``/``[target]`` sections).
    config: AppConfig | None = None

    # -- factories ----------------------------------------------------------

    @classmethod
    def resolve(
        cls,
        *,
        config: AppConfig | None = None,
        config_path: str | Path | None = None,
        bind: str | None = None,
        port: int | str | None = None,
        token: str | None = None,
        root: str | Path | None = None,
        backend: str | None = None,
        data_dir: str | Path | None = None,
        max_events: int | str | None = None,
        log_requests: bool | None = None,
        allow_unauthenticated: bool | None = None,
        ui: bool | None = None,
    ) -> ServerSettings:
        """Merge config file, environment and explicit arguments into one object."""
        if config is None:
            config = load_config(config_path) if config_path else AppConfig()
        api = config.api
        data = Path(
            _pick(data_dir, os.environ.get(ENV_DATA_DIR))
            or getattr(api, "data_dir", None)
            or default_data_dir()
        )
        # ``--root`` (or [api] root / $MINIREW_API_ROOT) always wins.  With none of them and an
        # explicit data dir, the run store moves under the data dir: "one directory per
        # installation" is the deployment the ticket describes, and it should take one flag.
        root_value = _pick(root, os.environ.get(ENV_API_ROOT)) or _configured_runs_root(config)
        if root_value is None and (data_dir or os.environ.get(ENV_DATA_DIR)):
            root_value = data / "runs"
        return cls(
            root=Path(root_value or DEFAULT_RUNS_ROOT),
            data_dir=data,
            bind=str(_pick(bind, os.environ.get(ENV_API_BIND)) or api.bind),
            port=_port(_pick(port, os.environ.get(ENV_API_PORT)), api.port),
            token=_pick(token, os.environ.get(ENV_API_TOKEN)) or api.token or None,
            max_events=_count(
                _pick(max_events, os.environ.get("MINIREW_API_MAX_EVENTS")), api.max_events
            ),
            log_requests=api.log_requests if log_requests is None else bool(log_requests),
            ui=api.ui if ui is None else bool(ui),
            backend=str(backend or config.audio.backend),
            config_path=None if config_path is None else str(config_path),
            allow_unauthenticated=bool(allow_unauthenticated),
            config=config,
        )

    # -- directories --------------------------------------------------------

    @property
    def runs_dir(self) -> Path:
        """Where measurement sessions live - the same ``--root`` the CLI uses."""
        return self.root

    @property
    def profiles_dir(self) -> Path:
        return self.root / "profiles"

    @property
    def plans_dir(self) -> Path:
        return self.root / "plans"

    @property
    def store_roots(self) -> StoreRoots:
        """The same directories, in the vocabulary :mod:`minirew.history` speaks."""
        return StoreRoots(
            data=DataDir(self.data_dir),
            runs_dir=self.root,
            profiles_dir=self.profiles_dir,
            plans_dir=self.plans_dir,
        )

    def ensure_dirs(self) -> ServerSettings:
        """Create the directories the API writes into, and say where they really are.

        The data dir can fall back (see :func:`~minirew.history.ensure_roots`), so the
        settings that come back are the ones to *use* - the banner and ``--print-config``
        should report the directory the index is actually being written to, not the one the
        operator hoped for.
        """
        roots = self.store_roots.ensure()
        return self.with_(root=roots.runs_dir, data_dir=roots.data.root)

    # -- policy -------------------------------------------------------------

    @property
    def auth_required(self) -> bool:
        return bool(self.token)

    @property
    def is_loopback(self) -> bool:
        return str(self.bind) in LOOPBACK_BINDS or str(self.bind).startswith("127.")

    @property
    def url(self) -> str:
        bind = self.bind
        host = "127.0.0.1" if bind in ("0.0.0.0", "::") else bind
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        return f"http://{host}:{self.port}"

    def with_(self, **updates: Any) -> ServerSettings:
        """A copy with fields replaced (``settings.with_(root=Path('/srv/minirew'))``)."""
        return replace(self, **updates)

    def validate(self) -> ServerSettings:
        """Refuse a configuration that would expose the rig to the network unprotected.

        Called by ``minirew serve`` before binding, so the failure is a message on stderr
        and exit 2 rather than a live open port.
        """
        if not self.auth_required and not self.is_loopback and not self.allow_unauthenticated:
            raise ConfigError(
                f"refusing to serve on {self.bind}:{self.port} without a bearer token: "
                f"pass --token (or set ${ENV_API_TOKEN} / [api] token), or "
                "--allow-unauthenticated if this really is a trusted network"
            )
        if int(self.port) <= 0 or int(self.port) > 65535:
            raise ConfigError(f"port must be 1-65535, got {self.port}")
        if not str(self.bind).strip():
            raise ConfigError("bind address must not be empty")
        return self

    def public_dict(self) -> dict[str, Any]:
        """The settings as served to clients - the token is never one of the fields."""
        return {
            "bind": self.bind,
            "port": int(self.port),
            "url": self.url,
            "root": str(self.root),
            "data_dir": str(self.data_dir),
            "backend": self.backend,
            "auth": self.auth_required,
            "max_events": int(self.max_events),
            "log_requests": bool(self.log_requests),
            "ui": bool(self.ui),
            "ui_url": UI_PATH if self.ui else None,
        }


def _pick(*values: Any) -> Any:
    """First value that is neither ``None`` nor the empty string."""
    for value in values:
        if value is not None and str(value) != "":
            return value
    return None


def _configured_runs_root(config: AppConfig) -> str | None:
    """``[api] root``/``runs_root`` when the operator actually wrote one.

    ``AppConfig.runs_root`` defaults to ``"runs"``, which is indistinguishable from "the file
    said nothing" - and the difference decides whether an explicit ``--data-dir`` gets to move
    the run store under it.
    """
    value = str(getattr(config, "runs_root", "") or "")
    return value if value and value != DEFAULT_RUNS_ROOT else None


def _port(value: Any, default: int) -> int:
    if value is None:
        return int(default)
    try:
        return int(str(value))
    except ValueError as exc:
        raise ConfigError(f"port must be a number, got {value!r}") from exc


def _count(value: Any, default: int) -> int:
    if value is None:
        return int(default)
    try:
        return max(16, int(str(value)))
    except ValueError as exc:
        raise ConfigError(f"max_events must be a number, got {value!r}") from exc


__all__ = [
    "DEFAULT_RUNS_ROOT",
    "ENV_API_BIND",
    "ENV_API_PORT",
    "ENV_API_ROOT",
    "ENV_API_TOKEN",
    "ENV_DATA_DIR",
    "LOOPBACK_BINDS",
    "ServerSettings",
]
