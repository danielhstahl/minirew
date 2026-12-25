"""Named rig profiles and the rules for handing a file path to a client.

Two small, security-shaped jobs live here.

**Profiles.**  A profile is a :class:`~minirew.rig.Rig` saved under a short name in
``<root>/profiles/<name>.json``, which is what ``POST /api/profiles`` writes and
``POST /api/sessions`` reads back by name.  Validation is the rig model's own
(:meth:`Rig.from_mapping`), so a profile that would break ``minirew measure`` cannot be
created through the API either - one validator, no second dialect.  The name ``default``
is always available and resolves to the built-in reference 5.2 rig, so a fresh server has
something to measure; a stored ``default.json`` shadows it.

**Paths.**  Artifact URLs are relative paths inside one run or plan directory
(``L@mlp/fr.csv``), and a client must not be able to walk out of it with ``..`` or an
absolute path.  :func:`resolve_inside` is the only place that turns a client-supplied
string into a filesystem path, and it raises a 400 :class:`~minirew.server.errors.ApiError`
rather than returning something outside the jail.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from ..errors import ConfigError
from ..rig import Rig, reference_rig
from ..util import iso_now, slug
from .errors import ApiError

#: Characters a profile or plan id may use.  Everything else is refused before it becomes
#: a filename, which is also what keeps ``..``/``/``/``\`` out of the store.
SAFE_NAME_CHARS = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-"
#: The always-available profile backed by :func:`minirew.rig.reference_rig`.
BUILTIN_PROFILE = "default"
#: Extensions the artifact endpoints will hand out, and what they claim to be.
MEDIA_TYPES: dict[str, str] = {
    ".csv": "text/csv",
    ".html": "text/html",
    ".json": "application/json",
    ".log": "text/plain",
    ".md": "text/markdown",
    ".npz": "application/vnd.numpy",
    ".svg": "image/svg+xml",
    ".txt": "text/plain",
    ".xml": "application/xml",
    ".yaml": "application/yaml",
    ".yml": "application/yaml",
}


def safe_name(name: str, *, what: str = "name") -> str:
    """Validate a profile/plan id as a filename; raise 400 when it is not one."""
    text = str(name).strip()
    if not text:
        raise ApiError.bad_request(f"{what} must not be empty")
    if len(text) > 64:
        raise ApiError.bad_request(f"{what} must be 64 characters or fewer")
    if text.strip(SAFE_NAME_CHARS) or text.startswith("."):
        raise ApiError.bad_request(
            f"{what} {text!r} must use letters, digits, dot, dash or underscore"
            " (and must not start with a dot)",
            name=text,
        )
    return text


def resolve_inside(directory: str | Path, relative: str) -> Path:
    """``directory/relative``, refused if it escapes ``directory``."""
    base = Path(directory).resolve()
    text = str(relative)
    if not text or text.startswith(("/", "~", "\\")) or "\x00" in text:
        raise ApiError.bad_request(f"path {relative!r} must be relative and non-empty")
    parts = Path(text).parts
    if ".." in parts or any(part.startswith("/") for part in parts):
        raise ApiError.bad_request(f"path {relative!r} must stay inside the directory")
    candidate = (base / Path(*parts)).resolve()
    if not candidate.is_relative_to(base):
        raise ApiError.bad_request(f"path {relative!r} escapes the directory")
    return candidate


def media_type(path: str | Path) -> str:
    return MEDIA_TYPES.get(Path(path).suffix.lower(), "application/octet-stream")


# ---------------------------------------------------------------------------------
# content-addressed artefact names
#
# A plan directory is immutable once written, but its *files* are rewritten whenever the
# operator re-plans into the same id, and a browser holding a cached `flex-ht-settings.xml`
# while the plan moved underneath it is the worst possible way to learn about a new preset:
# the file you flash is the one you asked for three reloads ago. So a download is named after
# what it *contains* - `<stem>-<sha256[0:12]>.<ext>` - which makes the name a cache key, an
# integrity check and a filename a human can diff, all at once. `?sha=` on the URL is the
# client telling the server what it already has; a mismatch is a refusal, not a surprise.
# ---------------------------------------------------------------------------------

#: Hex characters of SHA-256 that go into a filename (12 is ~2^48: no realistic collision,
#: still short enough to read in a browser's download bar).
DIGEST_HEX = 12
#: Separator between a stem and its digest in a content-addressed name.
DIGEST_JOINER = "-"
#: A digest-only reference may be given short (`?sha=abcdef123456`) or full (64 hex).
SHA_QUERY_HELP = (
    "expected SHA-256 (or its first 12 hex characters); a mismatch is a 409 rather than a "
    "stale file"
)


def file_sha256(path: str | Path) -> str:
    """SHA-256 of one file, streamed (a plan's plots can be megabytes)."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def content_digest(path: str | Path) -> str:
    """The short digest a content-addressed name carries."""
    return file_sha256(path)[:DIGEST_HEX]


def content_addressed_name(name: str | Path, digest: str) -> str:
    """``plan.json`` + ``a1b2c3d4e5f6`` -> ``plan-a1b2c3d4e5f6.json``."""
    path = Path(str(name))
    stem = path.stem or "artefact"
    suffix = path.suffix
    return f"{stem}{DIGEST_JOINER}{digest[:DIGEST_HEX]}{suffix}"


def split_content_name(name: str | Path) -> tuple[str, str | None]:
    """Inverse of :func:`content_addressed_name` (``(stem, digest)``; digest ``None`` if absent)."""
    path = Path(str(name))
    stem = path.stem
    if DIGEST_JOINER in stem:
        base, _, tail = stem.rpartition(DIGEST_JOINER)
        if base and len(tail) == DIGEST_HEX and re.fullmatch(r"[0-9a-fA-F]+", tail):
            return base, tail.lower()
    return stem, None


def check_digest(path: str | Path, expected: str | None) -> str:
    """The file's digest, refusing (409) if the client's ``?sha=`` says otherwise.

    A mismatch means the artefact on disk is not the artefact the client was told about -
    a re-plan over the same id, a hand-edited file, a stale tab.  Handing over the new bytes
    and calling them the old ones is the failure to prevent, so this is an error.
    """
    digest = file_sha256(path)
    if expected is None or str(expected) == "":
        return digest
    wanted = str(expected).strip().lower()
    if not re.fullmatch(r"[0-9a-f]{12}|[0-9a-f]{64}", wanted):
        raise ApiError.bad_request(
            f"sha {expected!r} is not a hex SHA-256 (or its first 12 characters)", sha=expected
        )
    if not digest.startswith(wanted):
        raise ApiError(
            409,
            "artefact_changed",
            f"{Path(path).name} is no longer {wanted}: it is {digest[:DIGEST_HEX]}",
            details={"path": Path(path).name, "expected": wanted, "sha256": digest},
        )
    return digest


def download_name(path: str | Path, digest: str) -> str:
    """The filename a download is offered as - always content-addressed."""
    original = Path(path).name
    if split_content_name(original)[1]:
        return original  # already content-addressed on disk
    return content_addressed_name(original, digest)


def download_headers(
    path: str | Path, *, digest: str | None = None, immutable: bool = True
) -> dict[str, str]:
    """``Content-Disposition`` (+ an immutable cache) for one artefact download."""
    resolved = digest or content_digest(path)
    name = download_name(path, resolved)
    headers = {
        "Content-Disposition": f'attachment; filename="{name}"',
        # RFC 3230's shape, so a proxy that knows the header can already verify it.
        "Digest": f"sha-256={resolved}",
    }
    if immutable:
        # The name *is* the content, so a cache may keep it forever; a re-plan hands out a
        # different name and the browser revalidates by URL, not by hope.
        headers["Cache-Control"] = "public, max-age=31536000, immutable"
    return headers


def describe_file(
    base: str | Path, path: str | Path, *, relative: str | None = None
) -> dict[str, Any]:
    """One file as an artefact record (relative URL material, size, mtime, media type)."""
    path = Path(path)
    stat = path.stat()
    base_dir = Path(base)
    try:
        rel = path.relative_to(base_dir)
    except ValueError:
        rel = path
    return {
        "name": path.name,
        "path": str(relative if relative is not None else rel).replace("\\", "/"),
        "media_type": media_type(path),
        "size_bytes": int(stat.st_size),
        "modified_at": iso_now_from(stat.st_mtime),
    }


def iso_now_from(epoch: float) -> str:
    """ISO-8601 UTC for a ``stat`` timestamp (``iso_now`` is the "now" flavour)."""
    from datetime import UTC, datetime

    return datetime.fromtimestamp(epoch, tz=UTC).isoformat(timespec="seconds")


class ProfileStore:
    """``<root>/profiles``: named rigs, validated by the same model the CLI uses."""

    def __init__(self, directory: str | Path, *, default_rig: Rig | None = None) -> None:
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.default_rig = default_rig or reference_rig()

    # -- paths --------------------------------------------------------------

    def path_for(self, name: str) -> Path:
        return self.directory / f"{safe_name(name, what='profile name')}.json"

    def has(self, name: str) -> bool:
        return self.path_for(name).is_file()

    def names(self) -> list[str]:
        stored = sorted(path.stem for path in self.directory.glob("*.json"))
        if BUILTIN_PROFILE not in stored:
            stored.insert(0, BUILTIN_PROFILE)
        return stored

    # -- read ---------------------------------------------------------------

    def get(self, name: str) -> Rig:
        """The rig a profile names (``default`` is the built-in reference rig)."""
        path = self.path_for(name)
        if not path.is_file():
            if safe_name(name, what="profile name") == BUILTIN_PROFILE:
                return self.default_rig
            raise ApiError.not_found(f"profile {name!r}", profile=name)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ApiError(
                500, "invalid_profile", f"profile {path.name} is not valid JSON: {exc}"
            ) from exc
        return self.validate_mapping(name, data)

    def summary(self, name: str) -> dict[str, Any]:
        """The list-row for one profile (what ``GET /api/profiles`` returns per entry)."""
        path = self.path_for(name)
        builtin = not path.is_file() and safe_name(name) == BUILTIN_PROFILE
        rig = self.get(name)
        row: dict[str, Any] = {
            "name": safe_name(name),
            "builtin": builtin,
            "rig_name": rig.name,
            "samplerate": int(rig.samplerate),
            "channels": [channel.name for channel in rig.channels],
            "enabled_channels": rig.channel_names,
            "positions": rig.position_names,
            "channel_count": len(rig.enabled_channels),
            "position_count": len(rig.positions),
            "output_device": rig.output_device,
            "input_device": rig.input_device,
            "url": f"/api/profiles/{safe_name(name)}",
        }
        if not builtin:
            stat = path.stat()
            row["size_bytes"] = int(stat.st_size)
            row["modified_at"] = iso_now_from(stat.st_mtime)
        else:
            row["size_bytes"] = None
            row["modified_at"] = None
        return row

    def all(self) -> list[dict[str, Any]]:
        """Every profile; a stored file that no longer validates is reported, not fatal."""
        rows = []
        for name in self.names():
            try:
                rows.append(self.summary(name))
            except (ApiError, ConfigError) as exc:  # pragma: no cover - broken file on disk
                rows.append({"name": name, "error": str(exc)})
        return rows

    # -- write --------------------------------------------------------------

    def put(self, name: str | None, mapping: dict[str, Any], *, replace: bool = True) -> Rig:
        """Validate ``mapping`` as a rig and store it under ``name``."""
        profile = safe_name(str(name or mapping.get("name") or "profile"), what="profile name")
        path = self.path_for(profile)
        if path.exists() and not replace:
            raise ApiError(
                409,
                "profile_exists",
                f"profile {profile!r} already exists (POST replaces it unless replace=false)",
                details={"profile": profile},
            )
        rig = self.validate_mapping(profile, mapping)
        # The rig model is the schema: store exactly what it round-trips, so a profile read
        # back through the API is the same object a CLI ``--rig`` file would give.
        payload = rig.to_json_dict()
        payload["_saved_at"] = iso_now()
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)
        return rig

    def delete(self, name: str) -> None:
        profile = safe_name(name, what="profile name")
        path = self.path_for(profile)
        if not path.is_file():
            if profile == BUILTIN_PROFILE:
                raise ApiError.conflict(
                    f"profile {BUILTIN_PROFILE!r} is the built-in reference rig and cannot be deleted",
                    profile=profile,
                )
            raise ApiError.not_found(f"profile {profile!r}", profile=profile)
        path.unlink()

    # -- internals ----------------------------------------------------------

    def validate_mapping(self, name: str, mapping: dict[str, Any]) -> Rig:
        """``Rig.from_mapping`` with the API's error vocabulary (400, not 500)."""
        if not isinstance(mapping, dict):
            raise ApiError.bad_request("a profile must be a rig object (name, channels, ...)")
        data = {key: value for key, value in mapping.items() if not key.startswith("_")}
        try:
            return Rig.from_mapping(data)
        except ConfigError as exc:
            raise ApiError.bad_request(
                f"profile {name!r} is not a valid rig: {exc}", problems=[str(exc)]
            ) from exc


def derived_name(name: str) -> str:
    """A store-safe id from a human string (``"My Rig!"`` -> ``"my-rig"``).

    ``POST /api/profiles`` may be given a name with spaces or accents in it; the rig's own
    name is kept inside the file, and this is only the filename.
    """
    return slug(str(name)) or "profile"


__all__ = [
    "BUILTIN_PROFILE",
    "DIGEST_HEX",
    "MEDIA_TYPES",
    "SAFE_NAME_CHARS",
    "ProfileStore",
    "check_digest",
    "content_addressed_name",
    "content_digest",
    "derived_name",
    "describe_file",
    "download_headers",
    "download_name",
    "file_sha256",
    "media_type",
    "resolve_inside",
    "safe_name",
    "split_content_name",
]
