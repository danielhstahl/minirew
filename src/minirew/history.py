"""The store behind the history: one data dir, one SQLite index, the artefacts it points at.

Before this module, everything minirew writes was findable only by *walking a directory tree*:
``runs/<run-id>/manifest.json``, ``profiles/*.json``, ``plans/<id>/meta.json``.  That is a fine
format for a tool that reads it back with the same code that wrote it, and a poor one for the
question the web console has to answer: "show me last month's measurement of the left
satellite so I can compare it with today's" - which is a *query* (by kind, by date, by note),
not a directory listing.  So this module adds an index over the artefacts, not a second copy
of them: the run directories, the plan directories and the profile files stay exactly where
they are, and SQLite records one row per artefact with the four things every stored thing
owes a historian - an id, a timestamp, an inputs hash and a note.

Layout (``--data-dir``, default ``$XDG_DATA_HOME/minirew`` else ``~/.local/share/minirew``,
else ``/var/lib/minirew`` for a system service)::

    <data>/manifest.json          schema version + what made it (the migration anchor)
    <data>/index.sqlite3          one row per artefact (the queryable half)
    <data>/calibrations/<id>.txt  mic calibration files (UMIK-2 / REW .cal)
    <data>/targets/<id>.txt       target-curve files a plan may be fitted against
    <data>/presets/<name>/        Flex HT presets: meta.json + one file per version

    <runs>/                       sessions: the run directories the CLI already reads
    <runs>/profiles/<name>.json   rig profiles
    <runs>/plans/<plan-id>/       optimiser plans

The run root stays a separate knob because the CLI's ``--root`` is older than this module and
a session must remain a directory ``minirew summary --run-id`` reads.  Point the data dir at a
directory and *nothing else is configured* and everything lands under it (``<data>/runs``
included), which is what a single-directory deployment wants.

Three decisions worth having written down:

**The index is an index, not a cache of truth.**  :meth:`HistoryIndex.sync` walks the roots and
reconciles - a file on disk with no row gets one, a row whose file is gone loses it.  That is
what lets ``minirew measure`` (which knows nothing about SQLite) feed the same history the API
serves, and what makes ``DELETE`` honest: removing the artefact removes the row.

**Notes live only in the index.**  A note is the operator's annotation of an artefact ("moved
the sub, re-measured"), not an input to anything.  Keeping it in the row rather than in a file
next to the artefact means one place to write and no risk of a re-plan clobbering it - at the
cost that copying a run directory to another machine does not carry the note with it.

**The inputs hash is cheap on purpose.**  A session's ``ir.npz`` files are megabytes, so
hashing every byte of every session on every list would make the history slower than the
measurement.  :func:`session_inputs_hash` hashes the *description* of the run (manifest,
journal metadata, per-job ``meta.json``) and skips the bulk audio, which is what answers the
question actually asked: "is this the same rig, positions and settings as last time?".
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import sqlite3
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .errors import MinirewError
from .util import is_safe_name, iso_now, slug

#: What the index knows how to store.  Order is the order a UI lists them in.
ENTRY_KINDS = ("profile", "calibration", "target", "preset", "session", "plan")
#: The kinds whose files live *in* the data dir (the rest live in the run root).
ASSET_KINDS = ("calibration", "target", "preset")
#: ``$MINIREW_DATA_DIR`` wins over everything but an explicit ``--data-dir``.
ENV_DATA_DIR = "MINIREW_DATA_DIR"
#: The freedesktop variable, honoured so a desktop login puts minirew where the rest is.
ENV_XDG_DATA_HOME = "XDG_DATA_HOME"
#: Where a system service with no ``$HOME`` stores its history.
SYSTEM_DATA_DIR = Path("/var/lib/minirew")
#: The run-root directory name used when the data dir owns everything.
DEFAULT_RUNS_DIRNAME = "runs"
#: The run root used when nothing says otherwise (the CLI's own default).
LEGACY_RUNS_DIRNAME = "runs"
#: Where the store goes when the data dir is not writable (see :func:`ensure_roots`).
STORE_DIRNAME = ".history"

#: Bump with ``MIGRATIONS`` when the index's columns change; see :func:`migrate`.
SCHEMA_VERSION = 1
#: ``{version: sql}`` - applied in order, each once, on an open that needs it.
MIGRATIONS: dict[int, str] = {
    1: """
        CREATE TABLE IF NOT EXISTS entries (
            kind TEXT NOT NULL,
            id TEXT NOT NULL,
            title TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL DEFAULT '',
            created_epoch REAL NOT NULL DEFAULT 0,
            inputs_hash TEXT NOT NULL DEFAULT '',
            notes TEXT NOT NULL DEFAULT '',
            path TEXT NOT NULL DEFAULT '',
            size_bytes INTEGER,
            mtime REAL NOT NULL DEFAULT 0,
            meta TEXT NOT NULL DEFAULT '{}',
            PRIMARY KEY (kind, id)
        )
        """,
}
#: The index file's name inside the data dir.
INDEX_FILE = "index.sqlite3"
#: The data dir's own manifest (the schema version a migration starts from).
MANIFEST_FILE = "manifest.json"
#: Files a session's inputs hash ignores: bulk audio, the volatile journal, the API's memory.
SESSION_INPUT_SKIP = ("state.json", "api.json", "qc.json")
#: Extensions treated as bulk audio for the purposes of hashing a run's inputs.
BULK_SUFFIXES = (".npz", ".wav", ".flac")
#: Anything bigger than this is bulk: hashing it is the measurement's cost, not the index's.
BULK_BYTES = 1 << 20


class HistoryError(MinirewError):
    """The store is unusable: a bad id, a newer schema, an unwritable data dir."""


class SchemaVersionError(HistoryError):
    """The store was written by a newer minirew than this one."""


# ---------------------------------------------------------------------------------
# ids, hashes and stamps
# ---------------------------------------------------------------------------------


def entry_id(name: str, *, what: str = "id") -> str:
    """``name`` as a store id, or :class:`HistoryError` (the same alphabet as the API)."""
    text = str(name).strip()
    if not text:
        raise HistoryError(f"{what} must not be empty")
    if not is_safe_name(text):
        raise HistoryError(
            f"{what} {text!r} must use letters, digits, dot, dash or underscore "
            "(and must not start with a dot)"
        )
    return text


def derived_id(text: str) -> str:
    """A store-safe id from a human string (``"UMIK #2 (lab)"`` -> ````umik-2-lab````)."""
    return slug(str(text)) or "entry"


def canonical_json(obj: Any) -> str:
    """JSON with sorted keys and no incidental whitespace - the thing hashes are taken of."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)


def hash_document(obj: Any) -> str:
    """SHA-256 of :func:`canonical_json` of ``obj`` (an inputs hash for a document)."""
    return hashlib.sha256(canonical_json(obj).encode("utf-8")).hexdigest()


def hash_file(path: str | Path) -> str:
    """SHA-256 of one file, streamed."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def hash_tree(root: str | Path, *, skip: Sequence[str] = (), bulk: bool = False) -> str:
    """SHA-256 over the small files under ``root`` (a directory's inputs hash).

    ``skip`` names file *names* (any depth) to ignore, and bulk audio is skipped unless
    ``bulk=True`` - see the module docstring for why hashing a run means hashing its metadata.
    """
    root = Path(root)
    skipset = {str(name) for name in skip}
    digest = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        name = path.name
        if name in skipset or path.suffix.lower() in BULK_SUFFIXES and not bulk:
            continue
        if not bulk and path.stat().st_size > BULK_BYTES:
            continue
        digest.update(f"{path.relative_to(root).as_posix()}=".encode())
        digest.update(hash_file(path).encode())
    return digest.hexdigest()


def session_inputs_hash(run_dir: str | Path) -> str:
    """The inputs hash of a measurement session (its description, not its audio)."""
    return hash_tree(Path(run_dir), skip=SESSION_INPUT_SKIP)


def plan_inputs_hash(document: Mapping[str, Any], meta: Mapping[str, Any] | None = None) -> str:
    """The inputs hash of a plan: the session it was fitted to, or the request that made it.

    ``plan.json`` already carries ``session.inputs_sha256`` (the plan's own digest of the
    measurements it read), so a plan's row and the plan itself can be checked against each
    other; the request is the fallback for a plan written by an older build.
    """
    session = document.get("session") or {}
    digest = str(session.get("inputs_sha256") or "")
    if digest:
        return digest
    meta = meta or {}
    return hash_document(
        {"request": meta.get("request") or {}, "constraints": meta.get("constraints") or {}}
    )


def stamp_epoch(text: str) -> float:
    """Seconds since the epoch for an ISO-8601 stamp (``0`` when unparseable)."""
    if not text:
        return 0.0
    try:
        moment = datetime.fromisoformat(str(text))
    except ValueError:
        return 0.0
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.timestamp()


def parse_moment(text: Any) -> float:
    """An ISO-8601 *or* ``N days`` filter value as seconds since the epoch.

    Retention and date filters are written by a human at a prompt ("--since 2026-11-01",
    "--keep-days 30"), and both spellings mean the same thing to the planner.
    """
    if text is None or text == "":
        return 0.0
    if isinstance(text, int | float):
        return float(text)
    value = str(text).strip()
    epoch = stamp_epoch(value)
    if epoch:
        return epoch
    try:
        return float(value)
    except ValueError as exc:
        raise HistoryError(f"not a date or a number of seconds: {text!r}") from exc


# ---------------------------------------------------------------------------------
# entries
# ---------------------------------------------------------------------------------


@dataclass
class Entry:
    """One row of the index: what an artefact is, when it happened, and what was said about it."""

    kind: str
    id: str
    title: str = ""
    created_at: str = ""
    updated_at: str = ""
    inputs_hash: str = ""
    notes: str = ""
    path: str = ""
    size_bytes: int | None = None
    mtime: float = 0.0
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def exists(self) -> bool:
        """Whether the artefact is still on disk (a row can outlive its file)."""
        return bool(self.path) and Path(self.path).exists()

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.id}"

    @property
    def created_epoch(self) -> float:
        return stamp_epoch(self.created_at)

    def url(self, prefix: str = "/api/history") -> str:
        return f"{prefix}/{self.kind}/{self.id}"

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "id": self.id,
            "key": self.key,
            "title": self.title,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "inputs_hash": self.inputs_hash,
            "notes": self.notes,
            "path": self.path or None,
            "size_bytes": self.size_bytes,
            "meta": dict(self.meta),
            "exists": self.exists,
            "url": self.url(),
        }

    def with_(self, **updates: Any) -> Entry:
        """A copy with fields replaced (used to hang ``detail`` off a row in the API)."""
        meta = dict(self.meta)
        meta.update(dict(updates.pop("meta", None) or {}))
        return replace(self, meta=meta, **updates)


# ---------------------------------------------------------------------------------
# the data dir and the roots the index covers
# ---------------------------------------------------------------------------------


def default_data_dir() -> Path:
    """``$MINIREW_DATA_DIR``, else ``$XDG_DATA_HOME/minirew``, else ``~/.local/share/minirew``.

    ``/var/lib/minirew`` is the answer for a service account with no ``$HOME`` (the
    systemd unit in ``mini-pep.5`` runs as one), and is what the ticket names as the
    alternative default.
    """
    override = os.environ.get(ENV_DATA_DIR)
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get(ENV_XDG_DATA_HOME)
    if xdg:
        return Path(xdg).expanduser() / "minirew"
    home = os.environ.get("HOME")
    if home:
        return Path(home) / ".local" / "share" / "minirew"
    return SYSTEM_DATA_DIR


@dataclass(frozen=True)
class DataDir:
    """``<data>``: the index, the manifest and the shared asset directories."""

    root: Path

    @classmethod
    def resolve(cls, value: str | Path | None = None) -> DataDir:
        explicit = os.environ.get(ENV_DATA_DIR)
        root = value or explicit or default_data_dir()
        return cls(Path(root).expanduser())

    @property
    def manifest_path(self) -> Path:
        return self.root / MANIFEST_FILE

    @property
    def index_path(self) -> Path:
        return self.root / INDEX_FILE

    def asset_dir(self, kind: str) -> Path:
        """``<data>/calibrations`` and friends (the kinds the data dir owns)."""
        if kind not in ASSET_KINDS:  # pragma: no cover - a programming error, not user input
            raise HistoryError(f"{kind!r} does not live in the data dir")
        return self.root / f"{kind}s"

    def ensure(self) -> DataDir:
        """Create the directories (idempotent)."""
        self.root.mkdir(parents=True, exist_ok=True)
        for kind in ASSET_KINDS:
            self.asset_dir(kind).mkdir(parents=True, exist_ok=True)
        return self

    def manifest(self) -> dict[str, Any]:
        """The data dir's manifest, or ``{}`` before the first write."""
        path = self.manifest_path
        if not path.is_file():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def write_manifest(
        self, *, schema_version: int, roots: StoreRoots | None = None
    ) -> dict[str, Any]:
        """Record the schema version this build wrote (the anchor the next open migrates from)."""
        from . import __version__

        previous = self.manifest()
        payload = {
            "schema_version": int(schema_version),
            "minirew": str(__version__),
            "created_at": previous.get("created_at") or iso_now(),
            "updated_at": iso_now(),
            "index": INDEX_FILE,
            "kinds": list(ENTRY_KINDS),
            "layout": {} if roots is None else roots.as_dict(),
        }
        self.root.mkdir(parents=True, exist_ok=True)
        self.manifest_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        return payload

    def manifest_url(self) -> str:
        return str(self.manifest_path)


@dataclass(frozen=True)
class StoreRoots:
    """Where each kind of artefact lives (one data dir, one run root)."""

    data: DataDir
    runs_dir: Path
    profiles_dir: Path
    plans_dir: Path

    @classmethod
    def resolve(
        cls,
        *,
        root: str | Path | None = None,
        data_dir: str | Path | None = None,
        runs_root: str | Path | None = None,
    ) -> StoreRoots:
        """Merge explicit arguments, ``--root`` and the data-dir default.

        The rule that keeps both defaults honest: an explicit data dir *with no explicit run
        root* means "keep this deployment in one directory", so the runs go to
        ``<data>/runs``.  With neither, the run store stays where the CLI has always put it.
        """
        data = DataDir.resolve(data_dir)
        runs = root or runs_root
        if runs is None:
            owns = bool(data_dir or os.environ.get(ENV_DATA_DIR))
            runs = data.root / DEFAULT_RUNS_DIRNAME if owns else Path(LEGACY_RUNS_DIRNAME)
        runs_dir = Path(runs).expanduser()
        return cls(
            data=data,
            runs_dir=runs_dir,
            profiles_dir=runs_dir / "profiles",
            plans_dir=runs_dir / "plans",
        )

    def ensure(self) -> StoreRoots:
        """Create every directory (see :func:`ensure_roots`)."""
        return ensure_roots(self)

    def dir_for(self, kind: str) -> Path:
        """The directory one kind is stored in (what a scan walks and a delete removes from)."""
        if kind == "profile":
            return self.profiles_dir
        if kind == "session":
            return self.runs_dir
        if kind == "plan":
            return self.plans_dir
        return self.data.asset_dir(kind)

    def as_dict(self) -> dict[str, str]:
        return {
            "data": str(self.data.root),
            "runs": str(self.runs_dir),
            "profiles": str(self.profiles_dir),
            "plans": str(self.plans_dir),
        }


def ensure_roots(roots: StoreRoots) -> StoreRoots:
    """Create the directories a store needs, and say where they really ended up.

    The data dir defaults to ``$XDG_DATA_HOME`` / ``~/.local/share``, which is where a desktop
    user expects it and where a service account may have no write permission (an unwritable
    ``$HOME`` is normal in a container).  Refusing to start over that would be a bad trade for
    a tool whose whole job is to keep measuring, so an unwritable data dir falls back to
    ``<runs>/history`` beside the runs - which is still a real, findable place, and is logged
    once at startup rather than discovered when the first calibration is saved.
    """
    data = roots.data
    try:
        _mkdir_all(data)
    except OSError as exc:
        from .logging import get_logger, log_with_fields

        # A dot-directory, because it sits where run directories are looked for and must never
        # answer to a run id (a dot is already illegal in one - see `is_safe_name`).
        fallback = DataDir(roots.runs_dir / STORE_DIRNAME)
        log_with_fields(
            get_logger("history"),
            "warning",
            "the data dir is not writable, falling back beside the run store",
            data_dir=str(data.root),
            fallback=str(fallback.root),
            error=str(exc),
        )
        _mkdir_all(fallback)
        roots = replace(roots, data=fallback)
    for path in (roots.runs_dir, roots.profiles_dir, roots.plans_dir):
        path.mkdir(parents=True, exist_ok=True)
    return roots


def _mkdir_all(data: DataDir) -> None:
    data.root.mkdir(parents=True, exist_ok=True)
    for kind in ASSET_KINDS:
        data.asset_dir(kind).mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------------------------
# scanning: turning what is on disk into entries
# ---------------------------------------------------------------------------------


def _stat(path: Path) -> tuple[int | None, float]:
    try:
        info = path.stat()
    except OSError:  # pragma: no cover - a file vanishing mid-scan
        return None, 0.0
    return int(info.st_size), float(info.st_mtime)


def _directory_size(path: Path) -> int:
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())


def _read_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def scan_profiles(directory: Path) -> Iterator[Entry]:
    """``<runs>/profiles/*.json`` - a profile's inputs hash is its rig document."""
    for path in sorted(directory.glob("*.json")) if directory.is_dir() else []:
        size, mtime = _stat(path)
        document = _read_json(path)
        yield Entry(
            kind="profile",
            id=path.stem,
            title=str(document.get("name") or path.stem),
            created_at=str(document.get("_saved_at") or "") or iso_now_from(mtime),
            updated_at=iso_now_from(mtime),
            inputs_hash=hash_document(document),
            path=str(path),
            size_bytes=size,
            mtime=mtime,
            meta={
                "channels": len(document.get("channels") or []),
                "positions": len(document.get("positions") or []),
                "samplerate": document.get("samplerate"),
            },
        )


def run_status(run_dir: Path) -> str:
    """What a run directory on disk says it is (a session the API no longer holds)."""
    state = _read_json(run_dir / "state.json")
    jobs = state.get("jobs") or {}
    if not jobs:
        return "unknown"
    counts: dict[str, int] = {}
    for job in jobs.values():
        status = str(job.get("status") or "pending")
        counts[status] = counts.get(status, 0) + 1
    if counts.get("running"):
        return "running"
    if counts.get("pending"):
        return "incomplete"
    if counts.get("failed"):
        return "completed_with_errors"
    return "completed"


#: Directory names that are never a run, whatever they contain.  ``profiles``/``plans`` hold
#: other kinds; ``.history``/``presets``/``calibrations``/``targets`` appear there when the data
#: dir falls back beside the runs (see :func:`ensure_roots`), and a run whose manifest is the
#: store's own would be a nonsense history row.  The dot-directory is also skipped on its own
#: account (see :func:`scan_sessions`), because a run id may not start with one.
RESERVED_RUN_NAMES = frozenset(
    {STORE_DIRNAME, "history", "profiles", "plans", "presets", "calibrations", "targets"}
)


def scan_sessions(directory: Path) -> Iterator[Entry]:
    """``<runs>/<run-id>/`` - a session is a run directory with a manifest."""
    if not directory.is_dir():
        return
    for path in sorted(p for p in directory.iterdir() if p.is_dir()):
        if path.name.startswith(".") or path.name in RESERVED_RUN_NAMES:
            continue
        if not (path / "manifest.json").is_file():
            continue
        manifest = _read_json(path / "manifest.json")
        api = _read_json(path / "api.json")
        _, mtime = _stat(path / "manifest.json")
        total = _directory_size(path)
        yield Entry(
            kind="session",
            id=path.name,
            title=str(
                manifest.get("rig_name") or (api.get("request") or {}).get("profile") or path.name
            ),
            # A run directory always stamps itself, but one copied in from a laptop or written
            # by an older build may not: the file's own time is then the timestamp, because a
            # row with no date cannot answer "since last month?" and would silently never match.
            created_at=str(manifest.get("created_at") or "") or iso_now_from(mtime),
            updated_at=iso_now_from(mtime),
            inputs_hash=session_inputs_hash(path),
            path=str(path),
            size_bytes=int(total),
            mtime=mtime,
            meta={
                "status": run_status(path),
                "rig_name": manifest.get("rig_name"),
                "backend": manifest.get("backend"),
                "profile": api.get("profile"),
                "kinds": api.get("kinds") or [],
                "channels": api.get("channels") or [],
                "positions": api.get("positions") or [],
                "jobs": len(_read_json(path / "state.json").get("jobs") or {}),
            },
        )


def scan_plans(directory: Path) -> Iterator[Entry]:
    """``<runs>/plans/<plan-id>/`` - a plan's inputs hash is its session's digest."""
    if not directory.is_dir():
        return
    for path in sorted(p for p in directory.iterdir() if p.is_dir()):
        if not (path / "plan.json").is_file():
            continue
        meta = _read_json(path / "meta.json")
        document = _read_json(path / "plan.json")
        size, mtime = _stat(path / "plan.json")
        verifications = path / "verification.json"
        rounds = (
            (_read_json(verifications).get("verifications") or [])
            if verifications.is_file()
            else []
        )
        yield Entry(
            kind="plan",
            id=path.name,
            title=str(meta.get("session_id") or path.name),
            created_at=str(meta.get("created_at") or "") or iso_now_from(mtime),
            updated_at=iso_now_from(mtime),
            inputs_hash=plan_inputs_hash(document, meta),
            path=str(path),
            size_bytes=_directory_size(path),
            mtime=mtime,
            meta={
                "session_id": meta.get("session_id"),
                "channels": meta.get("channels")
                or [entry.get("channel") for entry in document.get("channels") or []],
                "totals": meta.get("totals") or document.get("totals") or {},
                "verifications": len(rounds),
                "warnings": len(meta.get("warnings") or []),
            },
        )


def scan_asset_dir(directory: Path, kind: str) -> Iterator[Entry]:
    """A stored calibration or target curve: one file, one entry."""
    if kind not in ASSET_KINDS or kind == "preset":  # presets are directories: see PresetStore
        return
    for path in sorted(directory.glob("*.*")) if directory.is_dir() else []:
        if not path.is_file() or path.name.endswith(".tmp"):
            continue
        size, mtime = _stat(path)
        yield Entry(
            kind=kind,
            id=path.stem,
            title=path.stem,
            created_at=iso_now_from(mtime),
            updated_at=iso_now_from(mtime),
            inputs_hash=hash_file(path),
            path=str(path),
            size_bytes=size,
            mtime=mtime,
            meta={"file": path.name},
        )


def iso_now_from(epoch: float) -> str:
    """ISO-8601 UTC for a ``stat`` timestamp."""
    if not epoch:
        return ""
    return datetime.fromtimestamp(epoch, tz=UTC).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------------
# the index
# ---------------------------------------------------------------------------------


class HistoryIndex:
    """``<data>/index.sqlite3``: one row per artefact, and the notes that go with them.

    A connection per operation rather than one shared handle: the API answers requests on
    several threads, and SQLite's own locking is better at this than a lock we would write.
    ``WAL`` is set so a reader (a console listing history) never blocks a writer (a session
    finishing).
    """

    def __init__(self, roots: StoreRoots | DataDir | Path | str) -> None:
        if isinstance(roots, StoreRoots):
            self.roots = roots
        elif isinstance(roots, DataDir):
            self.roots = StoreRoots.resolve(data_dir=roots.root)
        else:
            self.roots = StoreRoots.resolve(data_dir=Path(roots))
        self.path = self.roots.data.index_path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self.schema_version = 0
        self.migrated: list[int] = []
        self.open()

    # -- connection ---------------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.path), timeout=30.0)
        connection.row_factory = sqlite3.Row
        with contextlib.suppress(sqlite3.OperationalError):
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA busy_timeout=5000")
        return connection

    def open(self) -> int:
        """Create or migrate the database; return the schema version it ended at."""
        with self._lock, self._connect() as connection:
            version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            declared = int(self.roots.data.manifest().get("schema_version") or 0)
            from_version = max(version, declared)
            if from_version > SCHEMA_VERSION:
                raise SchemaVersionError(
                    f"{self.path} was written by a newer minirew (schema {from_version} > "
                    f"{SCHEMA_VERSION}); upgrade minirew instead of opening it here"
                )
            for target in range(from_version + 1, SCHEMA_VERSION + 1):
                sql = MIGRATIONS.get(target)
                if sql is None:  # pragma: no cover - only a build that forgot a migration
                    raise SchemaVersionError(f"no migration to schema version {target}")
                connection.executescript(sql)
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS migrations (version INTEGER PRIMARY KEY,"
                    " applied_at TEXT NOT NULL, from_version INTEGER NOT NULL DEFAULT 0)"
                )
                connection.execute(
                    "INSERT OR REPLACE INTO migrations (version, applied_at, from_version)"
                    " VALUES (?, ?, ?)",
                    (target, iso_now(), from_version),
                )
                connection.execute(f"PRAGMA user_version={target}")
                self.migrated.append(target)
            self.schema_version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        if self.schema_version != declared:
            self.roots.data.write_manifest(schema_version=self.schema_version, roots=self.roots)
        return self.schema_version

    # -- write -------------------------------------------------------------

    def put(self, entry: Entry, *, keep_notes: bool = True) -> Entry:
        """Insert or update one row (the note survives a rescan, which is the point of notes)."""
        with self._lock, self._connect() as connection:
            existing = connection.execute(
                "SELECT notes FROM entries WHERE kind=? AND id=?", (entry.kind, entry.id)
            ).fetchone()
            notes = entry.notes
            if keep_notes and existing is not None and not notes:
                notes = str(existing["notes"] or "")
            connection.execute(
                """
                INSERT INTO entries (kind, id, title, created_at, updated_at, created_epoch,
                                     inputs_hash, notes, path, size_bytes, mtime, meta)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(kind, id) DO UPDATE SET
                    title=excluded.title,
                    created_at=excluded.created_at,
                    updated_at=excluded.updated_at,
                    created_epoch=excluded.created_epoch,
                    inputs_hash=excluded.inputs_hash,
                    notes=excluded.notes,
                    path=excluded.path,
                    size_bytes=excluded.size_bytes,
                    mtime=excluded.mtime,
                    meta=excluded.meta
                """,
                (
                    entry.kind,
                    entry.id,
                    entry.title,
                    entry.created_at,
                    entry.updated_at,
                    stamp_epoch(entry.created_at),
                    entry.inputs_hash,
                    notes,
                    entry.path,
                    entry.size_bytes,
                    entry.mtime,
                    json.dumps(entry.meta, sort_keys=True, default=str),
                ),
            )
        entry.notes = notes
        return entry

    def set_notes(self, kind: str, entry_id_: str, notes: str) -> Entry:
        """Replace an entry's note (an empty string clears it); 404-ish is a ``None`` return."""
        kind = _kind(kind)
        with self._lock, self._connect() as connection:
            found = connection.execute(
                "SELECT id FROM entries WHERE kind=? AND id=?", (kind, entry_id_)
            ).fetchone()
            if found is None:
                raise HistoryError(f"no {kind} {entry_id_!r} in the index")
            connection.execute(
                "UPDATE entries SET notes=?, updated_at=? WHERE kind=? AND id=?",
                (str(notes or ""), iso_now(), kind, entry_id_),
            )
        entry = self.get(kind, entry_id_)
        assert entry is not None  # pragma: no cover - the row was just there
        return entry

    def remove(self, kind: str, entry_id_: str) -> bool:
        """Drop one row (the caller is responsible for the file; see :meth:`HistoryStore.delete`)."""
        kind = _kind(kind)
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                "DELETE FROM entries WHERE kind=? AND id=?", (kind, entry_id_)
            )
            return cursor.rowcount > 0

    # -- read --------------------------------------------------------------

    def get(self, kind: str, entry_id_: str) -> Entry | None:
        kind = _kind(kind)
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM entries WHERE kind=? AND id=?", (kind, entry_id_)
            ).fetchone()
        return None if row is None else _entry_of(row)

    def rows(
        self,
        kinds: str | Sequence[str] | None = None,
        *,
        since: Any = None,
        until: Any = None,
        search: str | None = None,
        limit: int | None = None,
        newest_first: bool = True,
    ) -> list[Entry]:
        """The listing query: kind, date window, free text over id/title/notes, cap."""
        wanted = _kinds(kinds)
        clauses: list[str] = []
        args: list[Any] = []
        if len(wanted) < len(ENTRY_KINDS):
            clauses.append(f"kind IN ({','.join('?' for _ in wanted)})")
            args.extend(wanted)
        start, stop = _window(since, until)
        if start:
            clauses.append("created_epoch >= ?")
            args.append(start)
        if stop:
            clauses.append("created_epoch <= ?")
            args.append(stop)
        if search:
            clauses.append("(id LIKE ? OR title LIKE ? OR notes LIKE ? OR inputs_hash LIKE ?)")
            needle = f"%{search}%"
            args.extend([needle, needle, needle, needle])
        sql = "SELECT * FROM entries"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += f" ORDER BY created_epoch {'ASC' if not newest_first else 'DESC'}, kind, id"
        if limit:
            sql += " LIMIT ?"
            args.append(int(limit))
        with self._lock, self._connect() as connection:
            return [_entry_of(row) for row in connection.execute(sql, args)]

    def counts(self) -> dict[str, dict[str, Any]]:
        """Per-kind row count, bytes and the oldest/newest stamp (the ``history stats`` table)."""
        out: dict[str, dict[str, Any]] = {}
        with self._lock, self._connect() as connection:
            for row in connection.execute(
                "SELECT kind, COUNT(*) AS n, COALESCE(SUM(size_bytes), 0) AS bytes,"
                " MIN(created_at) AS first_at, MAX(created_at) AS last_at"
                " FROM entries GROUP BY kind"
            ):
                out[str(row["kind"])] = {
                    "count": int(row["n"]),
                    "size_bytes": int(row["bytes"] or 0),
                    "first_at": row["first_at"],
                    "last_at": row["last_at"],
                }
        for kind in ENTRY_KINDS:
            out.setdefault(kind, {"count": 0, "size_bytes": 0, "first_at": None, "last_at": None})
        return {kind: out[kind] for kind in ENTRY_KINDS if kind in out}

    def referenced_sessions(self) -> dict[str, list[str]]:
        """``{session_id: [plan ids]}`` - the reason a session is protected from a prune."""
        out: dict[str, list[str]] = {}
        for plan in self.rows("plan"):
            session = str(plan.meta.get("session_id") or plan.title or "")
            if session:
                out.setdefault(session, []).append(plan.id)
        return out

    # -- reconcile ---------------------------------------------------------

    def scanners(self) -> dict[str, Callable[[], Iterator[Entry]]]:
        roots = self.roots
        return {
            "profile": lambda: scan_profiles(roots.profiles_dir),
            "session": lambda: scan_sessions(roots.runs_dir),
            "plan": lambda: scan_plans(roots.plans_dir),
            "calibration": lambda: scan_asset_dir(
                roots.data.asset_dir("calibration"), "calibration"
            ),
            "target": lambda: scan_asset_dir(roots.data.asset_dir("target"), "target"),
            "preset": lambda: PresetStore(roots).scan(),
        }

    def sync(self, *, kinds: str | Sequence[str] | None = None) -> dict[str, int]:
        """Reconcile the index with the filesystem; returns ``{added, updated, dropped, scanned}``.

        Cheap by construction: a row whose file has the same size and mtime is not re-hashed,
        so a listing after the first one costs a directory walk and a handful of hashes.
        """
        report = {"scanned": 0, "added": 0, "updated": 0, "dropped": 0}
        for kind, scanner in self.scanners().items():
            if kinds is not None and kind not in _kinds(kinds):
                continue
            seen: set[str] = set()
            for entry in scanner():
                seen.add(entry.id)
                report["scanned"] += 1
                known = self.get(entry.kind, entry.id)
                if known is None:
                    self.put(entry)
                    report["added"] += 1
                elif _changed(known, entry):
                    entry.notes = known.notes
                    self.put(entry)
                    report["updated"] += 1
            for row in self.rows(kind):
                if row.id not in seen and not row.exists:
                    self.remove(row.kind, row.id)
                    report["dropped"] += 1
        return report


def _changed(known: Entry, fresh: Entry) -> bool:
    """Whether a rescan says something different (the fields a row is identified by)."""
    return (
        known.inputs_hash != fresh.inputs_hash
        or known.created_at != fresh.created_at
        or known.size_bytes != fresh.size_bytes
        or known.mtime != fresh.mtime
        or known.meta != fresh.meta
        or known.title != fresh.title
    )


def _entry_of(row: sqlite3.Row) -> Entry:
    try:
        meta = json.loads(str(row["meta"] or "{}"))
    except json.JSONDecodeError:  # pragma: no cover - a hand-edited index
        meta = {}
    return Entry(
        kind=str(row["kind"]),
        id=str(row["id"]),
        title=str(row["title"] or ""),
        created_at=str(row["created_at"] or ""),
        updated_at=str(row["updated_at"] or ""),
        inputs_hash=str(row["inputs_hash"] or ""),
        notes=str(row["notes"] or ""),
        path=str(row["path"] or ""),
        size_bytes=None if row["size_bytes"] is None else int(row["size_bytes"]),
        mtime=float(row["mtime"] or 0.0),
        meta=meta if isinstance(meta, dict) else {},
    )


def _kind(kind: str) -> str:
    text = str(kind).strip().lower()
    if text not in ENTRY_KINDS:
        raise HistoryError(f"unknown entry kind {kind!r} (try one of: {', '.join(ENTRY_KINDS)})")
    return text


def _kinds(kinds: str | Sequence[str] | None) -> tuple[str, ...]:
    if kinds is None:
        return ENTRY_KINDS
    if isinstance(kinds, str):
        text = kinds.strip()
        if not text or text in ("all", "*"):
            return ENTRY_KINDS
        return tuple(_kind(item) for item in text.split(",") if item.strip())
    return tuple(_kind(str(item)) for item in kinds)


def _window(since: Any, until: Any) -> tuple[float, float]:
    """``(start, stop)`` seconds for a date filter, ``0`` meaning unbounded."""
    start = parse_moment(since) if since else 0.0
    stop = parse_moment(until) if until else 0.0
    # A filter written as a bare date means "up to and including that day".
    if stop and len(str(until).strip()) == 10:
        stop += 86_400.0 - 1.0
    return start, stop


# ---------------------------------------------------------------------------------
# the assets the data dir owns: calibrations, target curves, presets
# ---------------------------------------------------------------------------------


class AssetStore:
    """One kind of named text file in the data dir, with the index kept in step.

    A UMIK calibration and a target-curve file are the same shape: a small text file the
    operator got from somewhere else (the UMIK's calibration ZIP, REW's export, a
    house-curve text file) and wants to refer to by name from then on.  Storing the file
    here is what turns "the path on my laptop" into an id that a session or a plan can
    quote years later, and it gives the index something to hash.
    """

    kind = ""

    def __init__(self, roots: StoreRoots, index: HistoryIndex | None = None) -> None:
        self.roots = roots
        self.index = index
        self.directory = roots.data.asset_dir(self.kind) if self.kind else roots.data.root
        self.directory.mkdir(parents=True, exist_ok=True)

    def validate(self, text: str, *, name: str, path: Path) -> dict[str, Any]:
        """Check the file is what this kind claims to be; return the summary for ``meta``."""
        return {}

    def path_for(self, name: str, *, suffix: str = ".txt") -> Path:
        return self.directory / f"{entry_id(name, what=f'{self.kind} id')}{suffix}"

    def put(
        self,
        name: str | None,
        text: str,
        *,
        notes: str | None = None,
        title: str | None = None,
        suffix: str = ".txt",
    ) -> Entry:
        """Validate ``text`` and store it under ``name`` (a re-store replaces the file)."""
        if not str(text or "").strip():
            raise HistoryError(f"a {self.kind} needs content")
        ident = entry_id(name or derived_id(title or name or self.kind), what=f"{self.kind} id")
        path = self.path_for(ident, suffix=suffix)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(str(text), encoding="utf-8")
        try:
            meta = self.validate(str(text), name=ident, path=path)
        except Exception:
            path.unlink(missing_ok=True)  # a rejected upload must not linger as a stored asset
            raise
        size, mtime = _stat(path)
        entry = Entry(
            kind=self.kind,
            id=ident,
            title=str(title or ident),
            created_at=iso_now(),
            updated_at=iso_now(),
            inputs_hash=hash_file(path),
            notes=str(notes or ""),
            path=str(path),
            size_bytes=size,
            mtime=mtime,
            meta=meta,
        )
        if self.index is not None:
            self.index.put(entry, keep_notes=notes is None)
        return entry

    def read(self, name: str, *, suffix: str = ".txt") -> str:
        path = self.path_for(name, suffix=suffix)
        if not path.is_file():
            raise HistoryError(f"no {self.kind} {name!r} in {self.directory}")
        return path.read_text(encoding="utf-8")

    def rows(self) -> list[Entry]:
        return list(self.scan())

    def scan(self) -> Iterator[Entry]:
        return scan_asset_dir(self.directory, self.kind)

    def delete(self, name: str) -> None:
        path = self.path_for(name)
        if not path.is_file():
            raise HistoryError(f"no {self.kind} {name!r} in {self.directory}")
        path.unlink()


class CalibrationStore(AssetStore):
    """Stored mic calibrations, validated by the same parser the measurement path uses."""

    kind = "calibration"

    def validate(self, text: str, *, name: str, path: Path) -> dict[str, Any]:
        from .calibration import load_calibration

        # Read back through the file because that is how the measurement path reads it: one
        # validator for both doors, so a calibration that stores cannot also measure with.
        try:
            calibration = load_calibration(path)
        except Exception as exc:  # noqa: BLE001 - re-raised in the store's own vocabulary
            raise HistoryError(f"{name} is not a usable mic calibration: {exc}") from exc
        low, high = calibration.band_hz
        return {
            "calibration_kind": calibration.kind,
            "points": len(calibration),
            "band_hz": [round(low, 2), round(high, 2)],
            "serial": calibration.serial,
            "summary": calibration.summary(),
        }


class TargetCurveStore(AssetStore):
    """Stored target curves (the file flavour of ``target: "flat" | "harman"``)."""

    kind = "target"

    def validate(self, text: str, *, name: str, path: Path) -> dict[str, Any]:
        from .target import parse_target_curve

        try:
            curve = parse_target_curve(text, name=name, where=f"target {name}")
        except Exception as exc:  # noqa: BLE001 - re-raised in the store's own vocabulary
            raise HistoryError(f"{name} is not a usable target curve: {exc}") from exc
        low, high = curve.band_hz
        return {
            "points": len(curve),
            "band_hz": [round(low, 2), round(high, 2)],
            "range_db": [round(curve.range_db[0], 2), round(curve.range_db[1], 2)],
            "fingerprint": curve.fingerprint,
            "summary": curve.summary(),
        }


class PresetStore:
    """``<data>/presets/<name>/`` - a Flex HT preset and every version of it.

    A preset is the one artefact in this store that people *re-save under the same name*:
    "the Flex HT's current file, plus last month's".  So a preset is a name with an
    append-only version list, and each version keeps its own file and its own note.  The
    filename repeats the digest (``0004-1a2b3c4d5e6f.xml``) so a downloaded version cannot
    be confused with the one that replaced it - the same reasoning as the plan artefacts in
    :mod:`minirew.server.store`.

    This is also what ``POST /api/optimize`` reads its ``template_preset`` from, which is
    what makes "plan from the preset the box is actually running" possible: the operator
    saves the current export once and every later plan preserves the half it does not own.
    """

    META = "meta.json"
    #: Versions kept per preset before the oldest are dropped (history, not an archive).
    MAX_VERSIONS = 50
    kind = "preset"

    def __init__(self, roots: StoreRoots, index: HistoryIndex | None = None) -> None:
        self.roots = roots
        self.index = index
        self.directory = roots.data.asset_dir("preset")
        self.directory.mkdir(parents=True, exist_ok=True)

    # -- paths --------------------------------------------------------------

    def directory_for(self, name: str) -> Path:
        return self.directory / entry_id(name, what="preset name")

    def meta_path(self, name: str) -> Path:
        return self.directory_for(name) / self.META

    def path_for(self, name: str, version: int | None = None) -> Path:
        directory = self.directory_for(name)
        if version is None:
            version = int((self.read_meta(name) or {}).get("latest") or 0)
            if not version:
                raise HistoryError(f"no preset {name!r} in {self.directory}")
        record = self.record(name, version)
        return directory / str(record["file"])

    def read_meta(self, name: str) -> dict[str, Any]:
        meta = _read_json(self.meta_path(name))
        if not meta:
            return {}
        meta.setdefault("name", entry_id(name, what="preset name"))
        meta.setdefault("versions", [])
        return meta

    def record(self, name: str, version: int) -> dict[str, Any]:
        for item in self.read_meta(name).get("versions") or []:
            if int(item.get("version") or 0) == int(version):
                return dict(item)
        raise HistoryError(f"preset {name!r} has no version {version}")

    # -- write --------------------------------------------------------------

    def put(
        self,
        name: str | None,
        xml: str,
        *,
        notes: str | None = None,
        source: Mapping[str, Any] | None = None,
        replace: bool = False,
    ) -> dict[str, Any]:
        """Store one preset version; returns the version record (with its ``version`` number).

        ``replace=True`` rewrites the *newest* version instead of appending - what the console
        uses when the same save is re-uploaded after a metadata fix rather than a new device
        state.
        """
        from .minidsp import config_io

        preset = entry_id(name or "preset", what="preset name")
        text = str(xml or "")
        if "<" not in text:
            raise HistoryError(f"preset {preset!r} is not XML")
        try:
            config_io.loads(text.encode("utf-8"), source=f"preset {preset}")
        except Exception as exc:  # noqa: BLE001 - re-raised in the store's own vocabulary
            raise HistoryError(
                f"preset {preset!r} is not readable Flex HT settings: {exc}"
            ) from exc
        directory = self.directory_for(preset)
        directory.mkdir(parents=True, exist_ok=True)
        meta = self.read_meta(preset)
        versions = [dict(item) for item in meta.get("versions") or []]
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        number = int(meta.get("latest") or 0)
        if versions and str(versions[-1].get("sha256") or "") == digest and not replace:
            # The console saves after every verify; a preset that did not change must not
            # become a version, or the list says the box was re-flashed when it was not.
            return {**dict(versions[-1]), "name": preset, "unchanged": True}
        if replace and versions:
            versions.pop()
            number = max(number - 1, 0)
        number += 1
        filename = f"{number:04d}-{digest[:12]}.xml"
        path = directory / filename
        path.write_text(text, encoding="utf-8")
        record = {
            "version": number,
            "file": filename,
            "sha256": digest,
            "bytes": int(path.stat().st_size),
            "created_at": iso_now(),
            "notes": str(notes or ""),
            "source": dict(source or {}),
        }
        versions.append(record)
        dropped = versions[: -self.MAX_VERSIONS] if len(versions) > self.MAX_VERSIONS else []
        versions = versions[-self.MAX_VERSIONS :]
        for item in dropped:
            (directory / str(item.get("file"))).unlink(missing_ok=True)
        payload = {
            "name": preset,
            "updated_at": iso_now(),
            "latest": number,
            "versions": versions,
            "dropped": len(dropped),
        }
        self.meta_path(preset).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        self._index(preset, notes=notes)
        return {**record, "name": preset, "dropped": [i.get("file") for i in dropped]}

    def set_labels(
        self,
        name: str,
        *,
        inputs: Mapping[int, str] | None = None,
        outputs: Mapping[int, str] | None = None,
        version: int | None = None,
        notes: str | None = None,
    ) -> dict[str, Any]:
        """Rename a stored preset's input/output labels, and keep the result as a new version.

        The sixteen ``<label>`` elements are the only text a Flex HT preset holds, and they
        are metadata rather than signal path: renaming ``Output1`` writes no ``hex`` word and
        needs no device write (ADR 0004: the daemon's config body has no label field - a label
        gets to the box when the *file* is loaded).  So this is a store operation, and the
        store's rule is that a saved preset is only ever appended to: the rename lands as
        version N+1 with a note saying what was renamed, and version N stays the record of
        what the box was labelled before.

        Nothing is written when no label actually changes, so pressing "save" twice on the
        console does not fill the history with a no-op.
        """
        from .minidsp import config_io

        source_version = int(version) if version else int(self.read_meta(name).get("latest") or 0)
        text = self.path_for(name, version).read_text(encoding="utf-8")
        config = config_io.loads(text.encode("utf-8"), source=f"preset {name} v{source_version}")
        changes = config.set_labels(inputs=inputs, outputs=outputs)
        labels = {
            "input": list(config.input_labels),
            "output": list(config.output_labels),
        }
        if not changes:
            return {
                "name": name,
                "version": source_version,
                "changed": [],
                "unchanged": True,
                "labels": labels,
            }
        config.refresh_lastsaved()
        note = str(notes or "") or "labels: " + ", ".join(
            f"{label} \u2192 {new}" if old else f"{label}: {new}" for label, old, new in changes
        )
        record = self.put(
            name,
            config.serialize().decode("utf-8"),
            notes=note,
            source={"operation": "labels", "from_version": source_version},
        )
        return {
            "name": name,
            "version": record.get("version"),
            "changed": [{"name": n, "old": old, "new": new} for n, old, new in changes],
            "unchanged": False,
            "labels": labels,
            "record": record,
        }

    def delete_version(self, name: str, version: int) -> dict[str, Any]:
        """Drop one version (the newest may go too; the preset needs at least one left)."""
        meta = self.read_meta(name)
        versions = [dict(item) for item in meta.get("versions") or []]
        keep = [item for item in versions if int(item.get("version") or 0) != int(version)]
        if len(keep) == len(versions):
            raise HistoryError(f"preset {name!r} has no version {version}")
        if not keep:
            raise HistoryError(
                f"preset {name!r} would have no versions left; delete the preset instead"
            )
        directory = self.directory_for(name)
        for item in versions:
            if int(item.get("version") or 0) == int(version):
                (directory / str(item.get("file"))).unlink(missing_ok=True)
        payload = {
            **meta,
            "updated_at": iso_now(),
            "latest": max(int(item.get("version") or 0) for item in keep),
            "versions": keep,
        }
        self.meta_path(name).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        self._index(name)
        return {"name": name, "deleted_version": int(version), "versions": len(keep)}

    def note_version(self, name: str, version: int, notes: str) -> dict[str, Any]:
        """Annotate one version (what was flashed, and what happened afterwards)."""
        meta = self.read_meta(name)
        versions = [dict(item) for item in meta.get("versions") or []]
        found = False
        for item in versions:
            if int(item.get("version") or 0) == int(version):
                item["notes"] = str(notes or "")
                found = True
        if not found:
            raise HistoryError(f"preset {name!r} has no version {version}")
        self.meta_path(name).write_text(
            json.dumps({**meta, "updated_at": iso_now(), "versions": versions}, indent=2) + "\n",
            encoding="utf-8",
        )
        self._index(name)
        return {"name": name, "version": int(version), "notes": str(notes or "")}

    def delete(self, name: str) -> None:
        directory = self.directory_for(name)
        if not directory.is_dir():
            raise HistoryError(f"no preset {name!r} in {self.directory}")
        shutil.rmtree(directory)

    # -- read ---------------------------------------------------------------

    def names(self) -> list[str]:
        return sorted(
            path.name for path in self.directory.glob("*") if (path / self.META).is_file()
        )

    def has(self, name: str) -> bool:
        return self.meta_path(name).is_file()

    def versions(self, name: str) -> list[dict[str, Any]]:
        if not self.has(name):
            raise HistoryError(f"no preset {name!r} in {self.directory}")
        return [dict(item) for item in self.read_meta(name).get("versions") or []]

    def detail(self, name: str) -> dict[str, Any]:
        """Everything a preset's history page needs (also what the index row carries)."""
        meta = self.read_meta(name)
        if not meta:
            raise HistoryError(f"no preset {name!r} in {self.directory}")
        versions = [dict(item) for item in meta.get("versions") or []]
        latest = versions[-1] if versions else {}
        return {
            "name": str(meta.get("name") or name),
            "updated_at": meta.get("updated_at"),
            "latest": meta.get("latest"),
            "versions": versions,
            "count": len(versions),
            "latest_notes": latest.get("notes") or "",
            "latest_created_at": latest.get("created_at"),
            "latest_sha256": latest.get("sha256"),
            "latest_source": latest.get("source") or {},
        }

    def scan(self) -> Iterator[Entry]:
        for name in self.names():
            detail = self.detail(name)
            versions = detail["versions"]
            paths = [self.directory_for(name) / str(item["file"]) for item in versions]
            newest = paths[-1] if paths else None
            size, mtime = _stat(newest) if newest else (None, 0.0)
            yield Entry(
                kind=self.kind,
                id=name,
                title=f"{name} v{detail.get('latest') or 0}",
                created_at=str(versions[0]["created_at"]) if versions else "",
                updated_at=str(detail.get("updated_at") or ""),
                inputs_hash=str(detail.get("latest_sha256") or ""),
                notes=str(detail.get("latest_notes") or ""),
                path=str(self.directory_for(name)),
                size_bytes=sum(int(item.get("bytes") or 0) for item in versions) or size,
                mtime=mtime,
                meta={
                    "versions": detail["versions"],
                    "latest": detail.get("latest"),
                    "count": detail["count"],
                    "source": detail.get("latest_source") or {},
                },
            )

    def _index(self, name: str, *, notes: str | None = None) -> None:
        if self.index is None:
            return
        for entry in self.scan():
            if entry.id == name:
                if notes is not None:
                    entry.notes = notes
                self.index.put(entry)
                return

    def rows(self) -> list[Entry]:
        return list(self.scan())


# ---------------------------------------------------------------------------------
# retention
# ---------------------------------------------------------------------------------


#: Statuses that mean a run on disk is not finished (and so must not be pruned).
UNFINISHED_RUN_STATUSES = ("running", "incomplete", "unknown")


@dataclass(frozen=True)
class RetentionPolicy:
    """How much history to keep, per kind.

    ``keep_last`` is the floor that makes a prune safe on a small store ("never take me below
    the last N of anything"), ``keep_days`` is the ceiling that makes it useful on a big one.
    Both default the way a careful operator would set them by hand: keep ten of everything,
    and throw nothing away just because it is old until they say a number of days.

    Three protections, because the cheap artefacts are not the valuable ones:

    * ``protect_noted`` - a note means someone wrote a reason down;
    * ``protect_referenced`` - a plan still cites that session, so deleting the session
      deletes the evidence behind a preset somebody is about to flash;
    * ``protect_unfinished`` - a run whose journal still has pending jobs is a resume, not history.
    """

    keep_last: int = 10
    keep_days: int | None = None
    kinds: tuple[str, ...] = ENTRY_KINDS
    protect_noted: bool = True
    protect_referenced: bool = True
    protect_unfinished: bool = True

    def __post_init__(self) -> None:
        # ``kinds="session"`` arrives from a CLI flag and a request body alike; a bare string
        # must not be walked one character at a time.
        object.__setattr__(self, "kinds", _kinds(self.kinds))
        object.__setattr__(self, "keep_last", max(0, int(self.keep_last)))

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any] | None) -> RetentionPolicy:
        """Read a request body / config block (absent keys keep the defaults)."""
        data = data or {}
        days = data.get("keep_days")
        kinds = data.get("kinds")
        return cls(
            keep_last=int(data.get("keep_last", cls.keep_last)),
            keep_days=None if days in (None, "", 0, "0") else int(days),
            kinds=_kinds(kinds) if kinds else ENTRY_KINDS,
            protect_noted=bool(data.get("protect_noted", cls.protect_noted)),
            protect_referenced=bool(data.get("protect_referenced", cls.protect_referenced)),
            protect_unfinished=bool(data.get("protect_unfinished", cls.protect_unfinished)),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "keep_last": int(self.keep_last),
            "keep_days": self.keep_days,
            "kinds": list(self.kinds),
            "protect_noted": bool(self.protect_noted),
            "protect_referenced": bool(self.protect_referenced),
            "protect_unfinished": bool(self.protect_unfinished),
        }

    def summary(self) -> str:
        days = "any age" if not self.keep_days else f"up to {self.keep_days} days old"
        return f"keep the last {self.keep_last} of each kind, {days}"


@dataclass
class PrunePlan:
    """What a prune would take, what it refused, and why both.

    Every entry gets a reason on one side or the other, because "the command deleted my last
    month of measurements" is only survivable if it can be explained afterwards.
    """

    doomed: list[Entry] = field(default_factory=list)
    kept: list[dict[str, str]] = field(default_factory=list)
    policy: dict[str, Any] = field(default_factory=dict)
    dry_run: bool = True
    deleted: list[dict[str, Any]] = field(default_factory=list)
    failed: list[dict[str, str]] = field(default_factory=list)

    @property
    def bytes_to_free(self) -> int:
        return sum(int(entry.size_bytes or 0) for entry in self.doomed)

    def as_dict(self) -> dict[str, Any]:
        return {
            "dry_run": bool(self.dry_run),
            "policy": dict(self.policy),
            "count": len(self.doomed),
            "size_bytes": self.bytes_to_free,
            "prune": [entry.to_json_dict() for entry in self.doomed],
            "kept": list(self.kept),
            "deleted": list(self.deleted),
            "failed": list(self.failed),
        }


def plan_prune(
    index: HistoryIndex, policy: RetentionPolicy, *, now: float | None = None
) -> PrunePlan:
    """Decide what a prune would remove (nothing is deleted here - see :meth:`HistoryStore.prune`)."""
    from time import time

    moment = time() if now is None else float(now)
    plan = PrunePlan(policy=policy.as_dict())
    referenced = index.referenced_sessions()
    for kind in policy.kinds:
        rows = index.rows(kind)  # newest first
        for position, entry in enumerate(rows):
            reason = _prune_refusal(entry, position, policy, referenced, moment)
            if reason:
                plan.kept.append({"kind": kind, "id": entry.id, "reason": reason})
                continue
            plan.doomed.append(entry)
    return plan


def _prune_refusal(
    entry: Entry,
    position: int,
    policy: RetentionPolicy,
    referenced: Mapping[str, Sequence[str]],
    now: float,
) -> str:
    """Why this entry survives (empty string means: nothing protects it, it goes)."""
    if position < policy.keep_last:
        return f"within the last {policy.keep_last}"
    if policy.protect_noted and entry.notes.strip():
        return "noted"
    if policy.protect_referenced and entry.kind == "session":
        plans = list(referenced.get(entry.id) or [])
        if plans:
            return f"referenced by plan {', '.join(sorted(plans))}"
    if (
        policy.protect_unfinished
        and entry.kind == "session"
        and str(entry.meta.get("status") or "unknown") in UNFINISHED_RUN_STATUSES
    ):
        return "run is not finished"
    if policy.keep_days:
        age_days = (now - (entry.created_epoch or now)) / 86_400.0
        if age_days <= float(policy.keep_days):
            return f"younger than {policy.keep_days} days"
    # Nothing protects it: that is the prune's answer, not a reason to keep it.
    return ""


# ---------------------------------------------------------------------------------
# the façade the CLI and the API both use
# ---------------------------------------------------------------------------------


class HistoryStore:
    """Everything the history commands and routes need, over one data dir.

    ``minirew history list`` and ``GET /api/history`` are the same call on this object, which
    is the only way the two can be trusted to agree about what exists.
    """

    def __init__(
        self,
        roots: StoreRoots | None = None,
        *,
        root: str | Path | None = None,
        data_dir: str | Path | None = None,
        sync: bool = True,
    ) -> None:
        self.roots = (roots or StoreRoots.resolve(root=root, data_dir=data_dir)).ensure()
        self.index = HistoryIndex(self.roots)
        self.presets = PresetStore(self.roots, self.index)
        self.calibrations = CalibrationStore(self.roots, self.index)
        self.targets = TargetCurveStore(self.roots, self.index)
        self._synced = False
        if sync:
            self.sync()

    # -- keep in step -------------------------------------------------------

    def sync(self, *, kinds: str | Sequence[str] | None = None) -> dict[str, int]:
        """Reconcile the index with what is on disk (cheap after the first call)."""
        report = self.index.sync(kinds=kinds)
        self._synced = True
        return report

    def sync_once(self) -> dict[str, int]:
        """Sync at most once per process lifetime - what a request handler calls."""
        if self._synced:
            return {"scanned": 0, "added": 0, "updated": 0, "dropped": 0}
        return self.sync()

    # -- listing ------------------------------------------------------------

    def rows(
        self,
        kinds: str | Sequence[str] | None = None,
        *,
        since: Any = None,
        until: Any = None,
        search: str | None = None,
        limit: int | None = None,
        resync: bool = True,
    ) -> list[Entry]:
        if resync:
            # Every listing reconciles with the filesystem: a run made by `minirew measure`
            # on the box, or copied in from a laptop, has to appear in the same table as one
            # made over HTTP. The scan stats directories and only rewrites changed rows.
            self.sync()
        return self.index.rows(
            kinds, since=since, until=until, search=search, limit=limit, newest_first=True
        )

    def entry(self, kind: str, ident: str, *, resync: bool = True) -> Entry:
        """One entry, rescanned from disk when the row is stale or missing."""
        kind = _kind(kind)
        if resync:
            self.sync(kinds=kind)
        entry = self.index.get(kind, ident)
        if entry is None:
            raise HistoryError(f"no {kind} {ident!r} in {self.describe()}")
        return entry

    def note(self, kind: str, ident: str, notes: str) -> Entry:
        """Attach (or clear) the operator's note on an artefact."""
        entry = self.entry(kind, ident, resync=True)
        updated = self.index.set_notes(entry.kind, entry.id, notes)
        if entry.kind == "preset":
            self.presets.note_version(entry.id, int(entry.meta.get("latest") or 0), notes)
        return updated

    # -- write --------------------------------------------------------------

    def put_asset(
        self, kind: str, name: str | None, text: str, *, notes: str | None = None
    ) -> Entry:
        """Store a calibration, a target curve or a preset version by ``kind``."""
        kind = _kind(kind)
        if kind == "preset":
            record = self.presets.put(name, text, notes=notes)
            entry = self.index.get("preset", str(record["name"]))
            if entry is None:  # pragma: no cover - put() indexed it a moment ago
                raise HistoryError(f"preset {record['name']!r} vanished as it was stored")
            return entry
        if kind not in ("calibration", "target"):
            raise HistoryError(
                f"{kind} is not something you upload: profiles are stored with"
                " POST /api/profiles, sessions by measuring and plans by optimising"
            )
        store: AssetStore = self.calibrations if kind == "calibration" else self.targets
        return store.put(name, text, notes=notes)

    def file_path(self, kind: str, ident: str, name: str | None = None) -> Path:
        """One stored asset file, for a download (the API jails it like every other path)."""
        kind = _kind(kind)
        if kind == "preset":
            path = self.presets.path_for(ident, None if name is None else int(name))
        elif kind == "calibration":
            path = self.calibrations.path_for(ident)
        elif kind == "target":
            path = self.targets.path_for(ident)
        else:
            raise HistoryError(f"{kind} has no single file to hand out (it is a directory store)")
        if not path.is_file():
            raise HistoryError(f"no file for {kind} {ident!r}")
        return path

    def delete(self, kind: str, ident: str, *, force: bool = False) -> dict[str, Any]:
        """Remove an artefact *and* its row; returns what went (size, path) for the log line."""
        # Resync everything, not just this kind: the protection on a session is a *plan*, and a
        # plan fitted a moment ago is exactly the case that has to be seen.
        self.sync()
        entry = self.entry(kind, ident, resync=False)
        if not force and entry.kind == "session":
            # The specific reason first: "a plan cites this" is the answer that changes what
            # you do, and a run with no journal also has no status to complain about.
            plans = self.index.referenced_sessions().get(entry.id) or []
            if plans:
                raise HistoryError(
                    f"plan {', '.join(sorted(plans))} was fitted to session {entry.id}:"
                    " deleting it deletes the evidence behind that preset (use --force)"
                )
            status = str(entry.meta.get("status") or "unknown")
            if status in UNFINISHED_RUN_STATUSES:
                raise HistoryError(
                    f"session {entry.id} is {status}; prune or delete it with --force"
                    " if you really do not want to resume it"
                )
        path = Path(entry.path) if entry.path else None
        freed = int(entry.size_bytes or 0)
        if entry.kind == "preset":
            self.presets.delete(entry.id)
        elif entry.kind == "calibration":
            self.calibrations.delete(entry.id)
        elif entry.kind == "target":
            self.targets.delete(entry.id)
        elif path is not None and path.is_dir():
            shutil.rmtree(path)
        elif path is not None and path.is_file():
            path.unlink()
        else:
            raise HistoryError(f"{entry.kind} {entry.id} has nothing on disk to delete")
        self.index.remove(entry.kind, entry.id)
        return {
            "kind": entry.kind,
            "id": entry.id,
            "path": str(path) if path else None,
            "size_bytes": freed,
            "deleted": True,
        }

    # -- retention ----------------------------------------------------------

    def prune(
        self, policy: RetentionPolicy, *, dry_run: bool = True, force: bool = False
    ) -> PrunePlan:
        """Apply a retention policy (dry run by default: the plan *is* the useful output)."""
        if force:
            # "force" means the protections are the thing being overridden, so they come off the
            # plan as well as off the delete - otherwise the entries never reach the deletion.
            policy = replace(policy, protect_noted=False, protect_referenced=False)
        # The plans are scanned even when the prune is only about sessions: "a plan cites this
        # run" is one of the three reasons a session survives.
        self.sync(kinds=tuple(dict.fromkeys((*policy.kinds, "plan"))))
        plan = plan_prune(self.index, policy)
        plan.dry_run = bool(dry_run)
        if dry_run:
            return plan
        for entry in list(plan.doomed):
            try:
                gone = self.delete(entry.kind, entry.id, force=force)
                plan.deleted.append(gone)
            except (HistoryError, OSError) as exc:
                plan.failed.append({"kind": entry.kind, "id": entry.id, "error": str(exc)})
                plan.kept.append(
                    {"kind": entry.kind, "id": entry.id, "reason": f"delete failed: {exc}"}
                )
        gone_keys = {f"{row['kind']}:{row['id']}" for row in plan.deleted}
        plan.doomed = [entry for entry in plan.doomed if entry.key not in gone_keys]
        return plan

    # -- report -------------------------------------------------------------

    def stats(self) -> dict[str, Any]:
        self.sync()  # "how much history is there" is a question about the disk, not the cache
        counts = self.index.counts()
        return {
            "data_dir": str(self.roots.data.root),
            "index_path": str(self.roots.data.index_path),
            "schema_version": int(self.index.schema_version),
            "migrated": list(self.index.migrated),
            "manifest": self.roots.data.manifest(),
            "roots": self.roots.as_dict(),
            "kinds": counts,
            "total_bytes": int(sum(int(row["size_bytes"]) for row in counts.values())),
            "total_count": int(sum(int(row["count"]) for row in counts.values())),
        }

    def detail(self, entry: Entry) -> dict[str, Any]:
        """Per-kind extras a stored artefact can say about itself without a session hub."""
        if entry.kind == "preset":
            return self.presets.detail(entry.id)
        if entry.kind == "calibration":
            return {"calibration": entry.meta}
        if entry.kind == "target":
            return {"target": entry.meta}
        if entry.kind == "profile":
            return {"rig": _read_json(Path(entry.path))}
        if entry.kind == "plan":
            return {
                "meta": _read_json(Path(entry.path) / "meta.json"),
                "verifications": _read_json(Path(entry.path) / "verification.json").get(
                    "verifications"
                )
                or [],
            }
        if entry.kind == "session":
            directory = Path(entry.path)
            return {
                "manifest": _read_json(directory / "manifest.json"),
                "api": _read_json(directory / "api.json"),
                "status": str(entry.meta.get("status") or ""),
            }
        return {}  # pragma: no cover - every kind above is a branch

    def describe(self) -> str:
        return f"data dir {self.roots.data.root} (runs in {self.roots.runs_dir})"

    def version(self) -> dict[str, Any]:
        """The block ``GET /api/version`` advertises so a client can check the vocabulary."""
        return {
            "entry_kinds": list(ENTRY_KINDS),
            "schema_version": int(self.index.schema_version),
            "data_dir": str(self.roots.data.root),
            "asset_kinds": list(ASSET_KINDS),
            "prune_protections": ["noted", "referenced-by-plan", "unfinished-run"],
        }


__all__ = [
    "ASSET_KINDS",
    "DEFAULT_RUNS_DIRNAME",
    "ENTRY_KINDS",
    "ENV_DATA_DIR",
    "ENV_XDG_DATA_HOME",
    "INDEX_FILE",
    "MANIFEST_FILE",
    "MIGRATIONS",
    "SCHEMA_VERSION",
    "STORE_DIRNAME",
    "SYSTEM_DATA_DIR",
    "UNFINISHED_RUN_STATUSES",
    "AssetStore",
    "CalibrationStore",
    "DataDir",
    "Entry",
    "HistoryError",
    "HistoryIndex",
    "HistoryStore",
    "PresetStore",
    "PrunePlan",
    "RetentionPolicy",
    "SchemaVersionError",
    "StoreRoots",
    "TargetCurveStore",
    "canonical_json",
    "default_data_dir",
    "derived_id",
    "entry_id",
    "ensure_roots",
    "hash_document",
    "hash_file",
    "hash_tree",
    "iso_now_from",
    "parse_moment",
    "plan_inputs_hash",
    "plan_prune",
    "run_status",
    "scan_asset_dir",
    "scan_plans",
    "scan_profiles",
    "scan_sessions",
    "session_inputs_hash",
    "stamp_epoch",
]
