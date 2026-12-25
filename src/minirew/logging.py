"""Process-wide logging: one entry point, machine-readable when you want it.

A measurement run is long, mostly silent, and usually watched over SSH, so the rule
here is "say something when the level asks for it, and never mix formats".
:func:`setup_logging` installs a single handler on the ``minirew`` logger and returns
it; calling it twice reconfigures instead of stacking handlers, which is what makes it
safe to call from both the CLI and the tests.

Two formats are supported:

``text``
    ``16:02:11.204 INFO minirew.session: job L@mlp done spl 75.1 dB``
``json``
    one object per line - ``{"ts": ..., "level": ..., "logger": ..., "msg": ...}`` -
    for the HTTP front end and for anything piped into a log collector.

The level and format come from :class:`~minirew.config.LoggingConfig` when a config
file is loaded, from ``--log-level``/``--log-format`` on the command line, or from
``$MINIREW_LOG_LEVEL`` / ``$PIPELINE_LOG_LEVEL`` when neither is given (CI sets the
last one to keep the test log short).
"""

from __future__ import annotations

import json
import logging
import os
import sys
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO

__all__ = [
    "DEFAULT_LEVEL",
    "ENV_LOG_FORMAT",
    "ENV_LOG_LEVEL",
    "ENV_LOG_LEVEL_ALT",
    "LOGGER_NAME",
    "LEVELS",
    "JsonFormatter",
    "TextFormatter",
    "configure",
    "get_logger",
    "level_from_name",
    "log_with_fields",
    "quiet_stderr",
    "setup_logging",
]

#: Logger everything in the package logs to (``logging.getLogger("minirew.measure")``
#: is a child of it, so one handler covers the whole package).
LOGGER_NAME = "minirew"
#: Environment fallbacks for the level and the format.
ENV_LOG_LEVEL = "MINIREW_LOG_LEVEL"
#: ``PIPELINE_LOG_LEVEL`` is the name CI has been using for years; keep it working.
ENV_LOG_LEVEL_ALT = "PIPELINE_LOG_LEVEL"
ENV_LOG_FORMAT = "MINIREW_LOG_FORMAT"
#: Levels the CLI accepts, quietest to loudest.
LEVELS = ("CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG")
#: Level used when nothing says: warnings and up, so a quiet run means a clean run.
DEFAULT_LEVEL = "WARNING"
#: How verbose flags (``-v``, ``-vv``) map onto levels.
VERBOSITY_LEVELS = {0: "WARNING", 1: "INFO", 2: "DEBUG"}


def level_from_name(name: str | int | None, *, default: str = DEFAULT_LEVEL) -> int:
    """Turn ``"debug"``/``10``/``None`` into a numeric level (``None`` -> ``default``)."""
    if name is None:
        return logging.getLevelName(default.upper())  # type: ignore[arg-type,return-value]
    if isinstance(name, int):
        return int(name)
    text = str(name).strip().upper()
    if text.isdigit():
        return int(text)
    level = logging.getLevelName(text)
    if isinstance(level, int):
        return int(level)
    raise ValueError(
        f"unknown log level {name!r} (expected one of {', '.join(LEVELS)} or a number)"
    )


def get_logger(name: str | None = None) -> logging.Logger:
    """The package logger, or a child of it (``get_logger("session")``)."""
    if not name or name == LOGGER_NAME:
        return logging.getLogger(LOGGER_NAME)
    if name.startswith(LOGGER_NAME + "."):
        return logging.getLogger(name)
    return logging.getLogger(f"{LOGGER_NAME}.{name}")


class JsonFormatter(logging.Formatter):
    """One JSON object per line, with the extra fields structured logging wants."""

    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        created = datetime.fromtimestamp(record.created, tz=UTC)
        return created.isoformat(timespec="milliseconds")

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": self.formatTime(record),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        if record.stack_info:
            payload["stack"] = self.formatStack(record.stack_info)
        for key, value in getattr(record, "extra_fields", {}).items():
            payload.setdefault(key, value)
        return json.dumps(payload, default=str)


def _clock_text(usec: float, mtime: float) -> str:
    """UTC ``HH:MM:SS.mmm`` - sortable inside a run, short enough to read."""
    stamp = datetime.fromtimestamp(mtime, tz=UTC).strftime("%H:%M:%S.")
    return f"{stamp}{int(usec // 1000):03d}"


class TextFormatter(logging.Formatter):
    """Short, sortable, no filename noise: the run is the interesting part."""

    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        return _clock_text(record.msecs, record.created)

    def format(self, record: logging.LogRecord) -> str:
        head = f"{self.formatTime(record)} {record.levelname:<7}"
        message = record.getMessage()
        if record.exc_info:
            message = f"{message}\n{self.formatException(record.exc_info)}"
        return f"{head}{record.name}: {message}"


def _make_formatter(fmt: str) -> logging.Formatter:
    fmt = str(fmt).lower()
    if fmt == "json":
        return JsonFormatter()
    if fmt in ("text", "plain", ""):
        return TextFormatter()
    raise ValueError(f"unknown log format {fmt!r} (expected 'text' or 'json')")


def setup_logging(
    level: str | int | None = None,
    *,
    fmt: str | None = None,
    filename: str | Path | None = None,
    stream: TextIO | None = None,
    module_levels: Mapping[str, str] | None = None,
    verbosity: int | None = None,
    force: bool = True,
) -> logging.Logger:
    """Configure minirew's logging and return the package logger.

    ``level`` wins over ``verbosity`` (``-v``/``-vv``) which wins over the environment
    which wins over :data:`DEFAULT_LEVEL`.  With ``force`` (the default) an existing
    handler is replaced instead of added, so repeated calls - and pytest running the
    CLI a hundred times - do not multiply output.
    """
    if level is None:
        if verbosity is not None:
            level = VERBOSITY_LEVELS.get(int(verbosity), "DEBUG")
        else:
            level = (
                os.environ.get(ENV_LOG_LEVEL) or os.environ.get(ENV_LOG_LEVEL_ALT) or DEFAULT_LEVEL
            )
    if fmt is None:
        fmt = os.environ.get(ENV_LOG_FORMAT, "text")

    logger = get_logger()
    logger.setLevel(level_from_name(level))
    logger.propagate = False

    handler: logging.Handler
    if filename:
        path = Path(filename)
        if path.parent != Path(""):
            path.parent.mkdir(parents=True, exist_ok=True)
        handler = logging.FileHandler(path, encoding="utf-8")
    else:
        handler = logging.StreamHandler(stream if stream is not None else sys.stderr)
    handler.setLevel(logging.NOTSET)
    handler.setFormatter(_make_formatter(fmt))

    if force:
        for old in list(logger.handlers):
            if old is handler:
                continue
            logger.removeHandler(old)
            old.close()
    elif not logger.handlers:
        logger.addHandler(handler)
        return _apply_module_levels(logger, module_levels)
    logger.addHandler(handler)
    return _apply_module_levels(logger, module_levels)


#: ``configure`` reads better at a call site that only wants the side effect.
configure = setup_logging


def _apply_module_levels(
    logger: logging.Logger, module_levels: Mapping[str, str] | None
) -> logging.Logger:
    for name, level in (module_levels or {}).items():
        child = logging.getLogger(name if name.startswith(LOGGER_NAME) else f"{LOGGER_NAME}.{name}")
        child.setLevel(level_from_name(level))
    return logger


# ---------------------------------------------------------------------------------
# Small helpers the modules use
# ---------------------------------------------------------------------------------

#: Attribute names that are not log-record fields, filtered out of the JSON output.
_RESERVED = frozenset(
    {
        "args",
        "asctime",
        "created",
        "exc_info",
        "exc_text",
        "filename",
        "funcName",
        "levelname",
        "levelno",
        "lineno",
        "module",
        "msecs",
        "message",
        "msg",
        "name",
        "pathname",
        "process",
        "processName",
        "relativeCreated",
        "stack_info",
        "thread",
        "threadName",
    }
)


def log_with_fields(
    logger: logging.Logger,
    level: str,
    message: str,
    **fields: Any,
) -> None:
    """Log ``message`` with structured ``fields`` (``job="L@mlp"``, ``spl=75.1``).

    In the text format only the message shows; the fields ride along in the JSON
    format, which is what the HTTP front end forwards.
    """
    logger.log(
        level_from_name(level),
        message,
        extra={"extra_fields": {k: v for k, v in fields.items() if k not in _RESERVED}},
    )


def quiet_stderr(logger: logging.Logger | None = None) -> None:
    """Silence minirew logging entirely (used by ``--quiet`` and by library users)."""
    logger = logger or get_logger()
    logger.setLevel(logging.CRITICAL + 1)
