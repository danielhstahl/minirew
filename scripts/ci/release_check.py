#!/usr/bin/env python3
"""The release gate: the version, the changelog and the tag have to agree (``mini-me4.6``).

So the loop can ship versions instead of a moving ``main``.  The rules live here, in one
importable module, so the same verdict comes from a human's shell, from the release workflow,
and from ``tests/test_release_flow.py``:

.. code-block:: text

    release_check.py version                   the version pyproject.toml declares
    release_check.py mode [--tag TAG]          what kind of run this is, and what it may
                                               publish (the workflow's step outputs)
    release_check.py check [--consistency]     the gate: a version bump and a changelog
                                               entry for the commits since the last tag
    release_check.py notes [--out FILE]        the changelog section for this version
    release_check.py built [--dist DIR]        the built sdist/wheel carry that version

Exit code ``0`` pass, ``1`` at least one problem, ``2`` the question cannot be asked here (no
repository, no commits, bad usage).

Why a Python module behind three one-line shell entry points: the ticket asks that
``scripts/ci/release_check.sh`` be unit-tested against positive *and* negative fixture git
repos, and a shell function you cannot import is a shell function you cannot test - the same
call ``tests/test_run_all.py`` makes for ``run_all.sh``.

The version has exactly one source: ``[project] version`` in ``pyproject.toml``.  A tag is
``v`` + that version, plus an optional suffix for the channel:

======================  ================  ==============  ==========  =====================
ref / tag               mode              version         GitHub      PyPI
======================  ================  ==============  ==========  =====================
``refs/tags/v1.2.0``     ``release``       ``1.2.0``       publish    only if the repo sets
                                                                     ``PYPI_PUBLISH=true``
``refs/tags/v1.2.0-rc1`` ``prerelease``    ``1.2.0``       prerelease never
``refs/tags/v1.2.0-dryrun`` ``dry-run``    ``1.2.0``       nothing    nothing
branch / dispatch       ``none``, or dry-run with the ``dry_run`` input   nothing    nothing
======================  ================  ==============  ==========  =====================

A ``-dryrun`` tag rehearses the release it names, so it is held to the changelog and
version-format rules; the two rules that depend on the release *not having happened yet*
("ahead of the last tag", "not already tagged") become notes there, because a rehearsal tag
is usually cut from the very commit the real tag will later point at.  ``--consistency`` is
that same subset without a release ref in play, which is what ``ci.yml`` runs on every commit.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tarfile
import tomllib
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

REPO_DEFAULT = Path(__file__).resolve().parents[2]
PYPROJECT = "pyproject.toml"
LOCKFILE = "uv.lock"
CHANGELOG = "docs/CHANGELOG.md"
#: The changelog heading that holds unreleased work (not a version, so never a release entry).
UNRELEASED = "Unreleased"
#: A release entry needs at least one of these - the ticket's "added/fixed/breaking".
REQUIRED_SECTIONS = ("Added", "Fixed", "Breaking")
#: ``###`` headings a release section may carry; anything else is a typo to fix now.
ALLOWED_SECTIONS = ("Added", "Changed", "Deprecated", "Removed", "Fixed", "Breaking", "Security")
#: Tag suffixes that mean "rehearse and publish nothing" (``v1.2.0-dryrun``).
DRY_RUN_SUFFIXES = ("dryrun", "dry-run", "dr")
#: Tag suffixes that make the tag a pre-release of its version (``v1.2.0-rc1``).
PRERELEASE_RE = re.compile(r"^(?:alpha|beta|rc|pre|preview|dev)[0-9]*$", re.IGNORECASE)
_TRUE = ("1", "true", "yes", "on")


# ---------------------------------------------------------------------------------------
# versions and tags
# ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Version:
    """A ``X.Y.Z`` version with an optional pre-release part, comparable in semver order.

    Ordering runs through :attr:`sort_key` rather than the field tuple: ``1.2.0-rc1`` has to
    sort *below* ``1.2.0``, which a plain dataclass comparison gets backwards.
    """

    major: int
    minor: int
    patch: int
    pre: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "pre", (self.pre or "").lower())

    def __str__(self) -> str:
        return self.plain + self.pre

    def __lt__(self, other: object) -> bool:
        return isinstance(other, Version) and self.sort_key < other.sort_key

    def __le__(self, other: object) -> bool:
        return isinstance(other, Version) and self.sort_key <= other.sort_key

    def __gt__(self, other: object) -> bool:
        return isinstance(other, Version) and self.sort_key > other.sort_key

    def __ge__(self, other: object) -> bool:
        return isinstance(other, Version) and self.sort_key >= other.sort_key

    @property
    def triple(self) -> tuple[int, int, int]:
        return (self.major, self.minor, self.patch)

    @property
    def plain(self) -> str:
        """``X.Y.Z`` with no pre-release part - what a tag and a changelog heading name."""
        return f"{self.major}.{self.minor}.{self.patch}"

    @property
    def sort_key(self) -> tuple[int, int, int, int, str]:
        """Sort key: a pre-release sorts *below* its final release (semver §11)."""
        return (self.major, self.minor, self.patch, 1 if not self.pre else 0, self.pre)


VERSION_RE = re.compile(
    r"^(?P<major>0|[1-9]\d*)\.(?P<minor>0|[1-9]\d*)\.(?P<patch>0|[1-9]\d*)"
    r"(?P<pre>[._-]?(?:alpha|beta|rc|pre|preview|dev)[0-9]*)?"
    r"(?:\+[0-9A-Za-z][0-9A-Za-z.-]*)?$",
    re.IGNORECASE,
)


def parse_version(text: str) -> Version | None:
    """``1.2.3``, ``1.2.3rc1``, ``1.2.3-rc1`` -> :class:`Version`; anything else -> ``None``."""
    match = VERSION_RE.match((text or "").strip())
    if match is None:
        return None
    pre = (match.group("pre") or "").lstrip("._-").lower()
    return Version(
        int(match.group("major")), int(match.group("minor")), int(match.group("patch")), pre
    )


TAG_RE = re.compile(
    # The channel suffix has to start with a letter, so `v1.2.3.4` and `v1.2.3-4` are refused
    # rather than read as a version with a strange tail.
    r"^v(?P<major>0|[1-9]\d*)\.(?P<minor>0|[1-9]\d*)\.(?P<patch>0|[1-9]\d*)"
    r"(?:[-._]?(?P<suffix>[A-Za-z][0-9A-Za-z.-]*))?$"
)


@dataclass(frozen=True)
class Tag:
    """A ``v``-prefixed release tag: ``v1.2.0``, ``v1.2.0-rc1``, ``v1.2.0-dryrun``."""

    name: str
    #: The ``X.Y.Z`` the tag names - what pyproject.toml has to say.
    triple: tuple[int, int, int]
    #: The channel, lower-cased and separator-free: ``""``, ``rc1``, ``dryrun``.
    suffix: str = ""

    @property
    def version(self) -> Version:
        pre = self.suffix if PRERELEASE_RE.match(self.suffix) else ""
        return Version(*self.triple, pre)

    @property
    def base(self) -> str:
        return f"{self.triple[0]}.{self.triple[1]}.{self.triple[2]}"

    @property
    def is_dry_run(self) -> bool:
        return self.suffix in DRY_RUN_SUFFIXES

    @property
    def is_prerelease(self) -> bool:
        return bool(self.suffix) and not self.is_dry_run


def parse_tag(name: str) -> Tag | None:
    """``v1.2.0-rc1`` -> :class:`Tag`; ``main``, ``1.2.0``, ``release-1`` -> ``None``."""
    text = (name or "").strip()
    match = TAG_RE.match(text)
    if match is None:
        return None
    suffix = (match.group("suffix") or "").lower().lstrip("-._")
    triple = (int(match.group("major")), int(match.group("minor")), int(match.group("patch")))
    return Tag(name=text, triple=triple, suffix=suffix)


def latest(tags: list[Tag]) -> Tag | None:
    """The highest of ``tags`` (semver order), newest name winning a tie."""
    return max(tags, key=lambda tag: (tag.version.sort_key, tag.name)) if tags else None


# ---------------------------------------------------------------------------------------
# the two files that carry a version
# ---------------------------------------------------------------------------------------


def pyproject_version(repo: Path) -> str | None:
    """``[project] version`` from pyproject.toml, or ``None`` (missing file, bad TOML)."""
    path = repo / PYPROJECT
    if not path.is_file():
        return None
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError:
        return None
    version = (data.get("project") or {}).get("version")
    return str(version) if version is not None else None


def lock_version(repo: Path, dist: str = "minirew") -> str | None:
    """The project's own version as recorded in uv.lock (advisory: ``uv sync`` needs neither)."""
    path = repo / LOCKFILE
    if not path.is_file():
        return None
    block = re.search(
        rf'^name = "{re.escape(dist)}"\nversion = "([^"]+)"',
        path.read_text(encoding="utf-8"),
        re.MULTILINE,
    )
    return block.group(1) if block else None


def hardcoded_versions(repo: Path) -> list[str]:
    """Files under ``src/`` that hard-code a version literal - the thing this forbids.

    ``minirew.__version__`` comes from :mod:`importlib.metadata`, so there is one place to
    bump.  A literal ``__version__ = "1.2.3"`` anywhere in the package is a second source,
    and the second source is always the one that goes stale.
    """
    pattern = re.compile(r"""^\s*__version__\s*(?::[^=\n]+)?=\s*['"]""")
    hits: list[str] = []
    source = repo / "src"
    if not source.is_dir():
        return hits
    for path in sorted(source.rglob("*.py")):
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if pattern.match(line):
                hits.append(f"{path.relative_to(repo)}:{number}: {line.strip()}")
    return hits


# ---------------------------------------------------------------------------------------
# the changelog
# ---------------------------------------------------------------------------------------


@dataclass
class Section:
    """One ``## [Name] - YYYY-MM-DD`` block, with the bullets under each ``###`` heading."""

    name: str
    title: str
    line: int
    date: str = ""
    subsections: dict[str, list[str]] = field(default_factory=dict)

    @property
    def is_version(self) -> bool:
        return parse_version(self.name) is not None

    @property
    def bullets(self) -> int:
        return sum(len(items) for items in self.subsections.values())

    def missing(self) -> list[str]:
        """Which of Added/Fixed/Breaking this release entry lacks."""
        return [name for name in REQUIRED_SECTIONS if name not in self.subsections]

    def unknown(self) -> list[str]:
        return [name for name in self.subsections if name not in ALLOWED_SECTIONS]


HEADING_RE = re.compile(r"^##\s+\[(?P<name>[^\]]+)\](?:\s*-\s*(?P<date>\d{4}-\d{2}-\d{2}))?\s*$")
SUBHEADING_RE = re.compile(r"^###\s+(?P<name>.+?)\s*$")
BULLET_RE = re.compile(r"^\s*[-*]\s+\S")


def changelog_sections(text: str) -> list[Section]:
    """Every ``## [x]`` section, in file order; a bare ``## `` heading closes the current one."""
    sections: list[Section] = []
    current: Section | None = None
    subsection: str | None = None
    for number, line in enumerate(text.splitlines(), 1):
        heading = HEADING_RE.match(line)
        if heading:
            current = Section(
                name=heading.group("name").strip(),
                title=line.strip(),
                line=number,
                date=heading.group("date") or "",
            )
            sections.append(current)
            subsection = None
            continue
        if line.startswith("## "):
            current = None
            subsection = None
            continue
        if current is None:
            continue
        sub = SUBHEADING_RE.match(line)
        if sub:
            subsection = sub.group("name").strip()
            current.subsections.setdefault(subsection, [])
            continue
        if subsection and BULLET_RE.match(line):
            current.subsections[subsection].append(line.strip())
    return sections


def read_changelog(repo: Path) -> list[str]:
    path = repo / CHANGELOG
    return path.read_text(encoding="utf-8").splitlines() if path.is_file() else []


def changelog_for(repo: Path, name: str) -> Section | None:
    """The ``## [name]`` section of the changelog, if it has one."""
    for section in changelog_sections("\n".join(read_changelog(repo))):
        if section.name == name:
            return section
    return None


def changelog_body_for(repo: Path, name: str) -> str:
    """The changelog text for one version, heading demoted - a GitHub Release body."""
    lines = read_changelog(repo)
    section = changelog_for(repo, name)
    if section is None:
        return ""
    starts = [
        other.line for other in changelog_sections("\n".join(lines)) if other.line > section.line
    ]
    body = lines[section.line - 1 : min(starts) - 1 if starts else len(lines)]
    if body:
        body[0] = f"# {body[0].lstrip('#').strip()}"
    return "\n".join(body).strip() + "\n"


# ---------------------------------------------------------------------------------------
# git
# ---------------------------------------------------------------------------------------


class GitError(RuntimeError):
    """git refused, which usually means this is not a repository or has no commits."""


def git(repo: Path, *args: str) -> str:
    """``git -C repo ...``, stripped; :class:`GitError` on a non-zero exit."""
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise GitError(proc.stderr.strip() or f"git {' '.join(args)} exited {proc.returncode}")
    return proc.stdout.strip()


def head_ref(repo: Path) -> str:
    """The ref a release would be cut from: Actions' ``GITHUB_REF``, else the local HEAD."""
    for name in ("RELEASE_REF", "GITHUB_REF"):
        value = os.environ.get(name, "").strip()
        if value:
            return value
    try:
        branch = git(repo, "symbolic-ref", "--short", "-q", "HEAD")
        return f"refs/heads/{branch}" if branch else git(repo, "rev-parse", "HEAD")
    except GitError:
        return "refs/heads/local"


def ref_name(ref: str) -> str:
    """``refs/tags/v1.2.0`` -> ``v1.2.0``."""
    return ref.rsplit("/", 1)[-1] if ref else ""


def tags_reachable(repo: Path) -> list[str]:
    """Every tag whose commit is reachable from HEAD, newest first ("" excluded)."""
    for args in (
        ["tag", "--merged", "HEAD", "--sort=-creatordate"],
        ["tag", "--sort=-creatordate"],
    ):
        try:
            out = git(repo, *args)
        except GitError:
            continue
        return [line.strip() for line in out.splitlines() if line.strip()]
    return []


def last_tag(repo: Path) -> str:
    """The most recent tag reachable from HEAD as ``git describe`` sees it ("" when none)."""
    try:
        return git(repo, "describe", "--tags", "--abbrev=0", "HEAD")
    except GitError:
        return ""


def commits_since(repo: Path, base: str, path: str | None = None) -> int:
    """Commits since ``base`` (every commit when there is no base), optionally for one path."""
    spec = [f"{base}..HEAD"] if base else ["HEAD"]
    if path:
        spec += ["--", path]
    try:
        return int(git(repo, "rev-list", "--count", *spec) or 0)
    except GitError:
        return 0


def tag_commit(repo: Path, name: str) -> str:
    """The commit a tag points at ("" when there is no such tag)."""
    try:
        return git(repo, "rev-list", "-n", "1", name)
    except GitError:
        return ""


# ---------------------------------------------------------------------------------------
# the mode
# ---------------------------------------------------------------------------------------


@dataclass
class Mode:
    """What kind of run this is, and what it is therefore allowed to publish."""

    ref: str
    name: str
    version: str = ""
    mode: str = "none"
    tag: str = ""
    prerelease: bool = False
    publish_release: bool = False
    publish_pypi: bool = False
    reasons: list[str] = field(default_factory=list)

    @property
    def is_release_ref(self) -> bool:
        return self.mode != "none"

    def outputs(self) -> dict[str, str]:
        """The step outputs the workflow gates its ``if:`` lines on (see ``release_mode.sh``)."""
        return {
            "mode": self.mode,
            "ref_is_release": "true" if self.is_release_ref else "false",
            "tag": self.tag,
            "version": self.version,
            "prerelease": "true" if self.prerelease else "false",
            "publish_release": "true" if self.publish_release else "false",
            "publish_pypi": "true" if self.publish_pypi else "false",
        }

    def summary(self) -> str:
        if self.mode == "none":
            return (
                f"not a release ref ({self.ref or 'no ref'}): nothing to build, nothing to publish"
            )
        return (
            f"{self.mode} of {self.tag}: GitHub release "
            f"{'yes' if self.publish_release else 'no'}, PyPI {'yes' if self.publish_pypi else 'no'}"
        )


def env_flag(name: str) -> bool:
    return str(os.environ.get(name, "")).strip().lower() in _TRUE


def resolve_mode(repo: Path, tag: str = "") -> Mode:
    """Decide the mode from the ref/tag, the dispatch ``dry_run`` input and ``PYPI_PUBLISH``.

    Tag precedence: ``--tag``, then ``$RELEASE_TAG``, then the name of ``$GITHUB_REF`` /
    ``$RELEASE_REF`` when that name looks like a release tag.  Nothing is inferred from a
    commit message, a branch name or the changelog.
    """
    ref = head_ref(repo)
    name = ref_name(ref)
    version = pyproject_version(repo) or ""
    declared = parse_version(version)
    base = declared.plain if declared else version

    chosen = (tag or os.environ.get("RELEASE_TAG", "")).strip() or (
        name if name.startswith("v") else ""
    )
    parsed = parse_tag(chosen) if chosen else None
    if chosen and parsed is None:
        return Mode(
            ref=ref, name=name, version=version, reasons=[f"{chosen!r} is not a v<version> tag"]
        )
    if parsed is None:
        if not (env_flag("DISPATCH_DRY_RUN") or env_flag("INPUT_DRY_RUN")):
            return Mode(
                ref=ref,
                name=name,
                version=version,
                reasons=[f"{ref or 'no ref'} is not a v* tag, and this is not a dry-run dispatch"],
            )
        # A dry-run dispatch on a branch rehearses whatever pyproject.toml currently declares.
        parsed = Tag(
            name=f"v{base}-dryrun",
            triple=declared.triple if declared else (0, 0, 0),
            suffix="dryrun",
        )

    mode = "dry-run" if parsed.is_dry_run else ("prerelease" if parsed.is_prerelease else "release")
    pypi_allowed = env_flag("PYPI_PUBLISH")
    reasons: list[str] = []
    if mode == "release" and not pypi_allowed:
        reasons.append(
            "PyPI publish is off: set the repository variable PYPI_PUBLISH=true to turn it on"
        )
    if mode == "prerelease":
        reasons.append(f"{parsed.name} is a pre-release: PyPI is never published from one")
    return Mode(
        ref=ref,
        name=name,
        version=parsed.base,
        mode=mode,
        tag=parsed.name,
        prerelease=parsed.is_prerelease,
        publish_release=mode in ("release", "prerelease"),
        publish_pypi=mode == "release" and pypi_allowed,
        reasons=reasons,
    )


# ---------------------------------------------------------------------------------------
# the gate
# ---------------------------------------------------------------------------------------


@dataclass
class Context:
    """Everything the rules look at, resolved once."""

    repo: Path
    mode: Mode
    version: str
    version_parsed: Version | None
    #: The tag the new version has to be ahead of ("" when nothing releasable is tagged yet).
    base_tag: str = ""
    #: ``git describe``'s last tag, rehearsal tags included - reported, not used for the bump.
    last_tag: str = ""
    commits_since_base: int = 0
    changelog_commits: int = 0
    #: ``False`` for a rehearsal or for ``--consistency``: report the release-state rules, do
    #: not fail on them.
    strict: bool = True


def base_tag_for(repo: Path, mode: Mode) -> str:
    """The newest *release* tag below HEAD, ignoring the tag being built and every rehearsal.

    ``v1.2.0-dryrun`` is cut to rehearse a release and is pushed before ``v1.2.0``, so
    counting it would make the real tag look unbumped; and Actions runs the gate on the tag
    push itself, with that same tag already in the clone, so it is excluded too.
    """
    candidates = [
        tag
        for name in tags_reachable(repo)
        if name != mode.tag and (tag := parse_tag(name)) is not None and not tag.is_dry_run
    ]
    winner = latest(candidates)
    return winner.name if winner else ""


def build_context(repo: Path, mode: Mode, *, consistency: bool = False) -> Context:
    version = pyproject_version(repo) or ""
    ctx = Context(
        repo=repo,
        mode=mode,
        version=version,
        version_parsed=parse_version(version),
        strict=not consistency and mode.mode != "dry-run",
    )
    ctx.last_tag = last_tag(repo)
    ctx.base_tag = base_tag_for(repo, mode)
    ctx.commits_since_base = commits_since(repo, ctx.base_tag)
    ctx.changelog_commits = commits_since(repo, ctx.base_tag, CHANGELOG)
    return ctx


def check_version(ctx: Context) -> tuple[list[str], list[str]]:
    """The version is there, parseable, and has exactly one source."""
    problems: list[str] = []
    notes: list[str] = []
    if not ctx.version:
        problems.append(f"{PYPROJECT} declares no [project] version")
    elif ctx.version_parsed is None:
        problems.append(
            f"{PYPROJECT} version {ctx.version!r} is not a X.Y.Z version; the tag and the "
            "changelog heading are both derived from it"
        )
    if hits := hardcoded_versions(ctx.repo):
        problems.append(
            "version hard-coded in the package, but it must come from importlib.metadata "
            f"(see {PYPROJECT}): " + "; ".join(hits)
        )
    locked = lock_version(ctx.repo)
    if locked and ctx.version and locked != ctx.version:
        notes.append(
            f"{LOCKFILE} still records {locked} while {PYPROJECT} says {ctx.version}; "
            "`uv sync --frozen` installs the new version anyway, `uv lock` re-records it"
        )
    return problems, notes


def check_changelog(ctx: Context) -> tuple[list[str], list[str]]:
    """The changelog exists, is well-formed, and has an entry for the version being shipped."""
    problems: list[str] = []
    notes: list[str] = []
    if not (ctx.repo / CHANGELOG).is_file():
        return [f"{CHANGELOG} is missing: every release needs an entry"], notes
    lines = read_changelog(ctx.repo)
    sections = changelog_sections("\n".join(lines))
    mine = [section for section in sections if section.name == ctx.version]
    if ctx.version and ctx.version_parsed is not None:
        if mine:
            section = mine[0]
            if len(mine) > 1:
                problems.append(f"{CHANGELOG} has {len(mine)} sections for {ctx.version}")
            if missing := section.missing():
                problems.append(
                    f"{CHANGELOG} section [{ctx.version}] is missing "
                    + "/".join(missing)
                    + f"; a release entry needs at least one of {'/'.join(REQUIRED_SECTIONS)}"
                )
            if unknown := section.unknown():
                problems.append(
                    f"{CHANGELOG} section [{ctx.version}] has subsections this format does not "
                    f"know: {', '.join(unknown)} (allowed: {', '.join(ALLOWED_SECTIONS)})"
                )
            if section.bullets == 0:
                problems.append(f"{CHANGELOG} section [{ctx.version}] has no bullets")
            elif ctx.strict and not section.date:
                problems.append(
                    f"{CHANGELOG} section [{ctx.version}] needs a date: `## [{ctx.version}] "
                    "- YYYY-MM-DD`"
                )
        elif ctx.strict:
            problems.append(
                f"{CHANGELOG} has no [{ctx.version}] section: write the release entry "
                "(Added / Fixed / Breaking) before tagging"
            )
        else:
            notes.append(f"{CHANGELOG} has no [{ctx.version}] section yet (rehearsal: not fatal)")
    if any(section.name == UNRELEASED for section in sections):
        notes.append(f"[{UNRELEASED}] holds the work that has not been released yet")
    return problems, notes


def check_since_last_tag(ctx: Context) -> tuple[list[str], list[str]]:
    """For the commits since the last tag: a version bump, and a changelog entry."""
    problems: list[str] = []
    notes: list[str] = []
    if not ctx.base_tag:
        if not ctx.last_tag:
            notes.append("no tags in this repository yet: the first release is not a bump")
        else:
            notes.append(f"{ctx.last_tag} is the only tag, so there is nothing to bump from")
        return problems, notes

    base = parse_tag(ctx.base_tag)
    current = ctx.version_parsed
    if base and current:
        mine = Version(*current.triple)
        if mine.sort_key <= base.version.sort_key and ctx.mode.mode != "prerelease":
            message = (
                f"version not bumped: {PYPROJECT} still says {ctx.version} and "
                f"{ctx.base_tag} is already tagged"
            )
            (problems if ctx.strict else notes).append(
                message if ctx.strict else message + " (rehearsal: reported, not fatal)"
            )
        if mine.sort_key < base.version.sort_key:
            problems.append(
                f"{ctx.version} is older than the last tag {ctx.base_tag}: a release never goes back"
            )
    if ctx.changelog_commits == 0 and ctx.commits_since_base:
        message = (
            f"{CHANGELOG} was not touched in the {ctx.commits_since_base} commit(s) since "
            f"{ctx.base_tag}: every release says what it changed"
        )
        (problems if ctx.strict else notes).append(
            message if ctx.strict else message + " (rehearsal: reported, not fatal)"
        )
    notes.append(
        f"{ctx.commits_since_base} commit(s) since {ctx.base_tag}, "
        f"{ctx.changelog_commits} of them touched {CHANGELOG}"
    )
    if ctx.commits_since_base == 0:
        notes.append(f"HEAD is {ctx.base_tag} itself: nothing new to release")
    return problems, notes


def check_tag(ctx: Context) -> tuple[list[str], list[str]]:
    """The tag names this version, and this version has not been tagged from somewhere else."""
    problems: list[str] = []
    notes: list[str] = []
    if ctx.mode.tag and ctx.version_parsed:
        tag = parse_tag(ctx.mode.tag)
        if tag is None:
            problems.append(f"{ctx.mode.tag} is not a v<version> tag")
        elif tag.base != ctx.version_parsed.plain:
            problems.append(
                f"{ctx.mode.tag} does not name the version in {PYPROJECT} ({ctx.version})"
            )
    existing = tag_commit(ctx.repo, f"v{ctx.version}") if ctx.version else ""
    if not existing:
        return problems, notes
    target = tag_commit(ctx.repo, ctx.mode.tag) if ctx.mode.tag else ""
    if ctx.strict and not ctx.mode.is_release_ref:
        problems.append(
            f"v{ctx.version} is already tagged ({existing[:12]}): bump the version before releasing again"
        )
    elif target and target != existing:
        problems.append(
            f"v{ctx.version} is already tagged at {existing[:12]}, but {ctx.mode.tag} points at "
            f"{target[:12]}: two releases cannot share a version"
        )
    else:
        notes.append(f"v{ctx.version} already exists ({existing[:12]})")
    return problems, notes


def run_check(ctx: Context) -> tuple[list[str], list[str]]:
    """``(problems, notes)``.  A note is a rule that did not apply, never a silent pass."""
    problems: list[str] = []
    notes: list[str] = []
    for rule in (check_version, check_changelog, check_since_last_tag, check_tag):
        found, said = rule(ctx)
        problems += found
        notes += said
    return problems, notes


# ---------------------------------------------------------------------------------------
# the built artefacts
# ---------------------------------------------------------------------------------------


def built_problems(repo: Path, dist: Path) -> tuple[list[str], list[str]]:
    """The sdist and the wheel exist and both carry the version pyproject.toml declares."""
    version = pyproject_version(repo) or ""
    if not dist.is_dir():
        return [f"{dist}: no build output (build the sdist and the wheel first)"], []
    files = sorted(p for p in dist.iterdir() if p.is_file())
    if not files:
        return [f"{dist} is empty"], []
    archives = [p for p in files if p.name.endswith((".whl", ".tar.gz"))]
    if not archives:
        return [f"{dist} holds no wheel and no sdist: " + ", ".join(p.name for p in files)], []
    problems: list[str] = []
    names = [p.name for p in files]
    if not any(name.endswith(".whl") for name in names):
        problems.append(f"{dist}: no wheel")
    if not any(name.endswith(".tar.gz") for name in names):
        problems.append(f"{dist}: no sdist (.tar.gz)")
    # `uv build` drops a `.gitignore` in the output directory, so the artefact check looks at
    # the archives only - anything else that lands there is tooling, not a release file.
    for name in [n for n in names if n.endswith((".whl", ".tar.gz"))]:
        if version and f"-{version}" not in name:
            problems.append(f"{dist / name}: the version in the file name is not {version}")

    for wheel in [p for p in files if p.name.endswith(".whl")]:
        with zipfile.ZipFile(wheel) as archive:
            found = [n for n in archive.namelist() if n.endswith(".dist-info/METADATA")]
            text = archive.read(found[0]).decode("utf-8", "replace") if found else ""
        if not found:
            problems.append(f"{wheel}: no .dist-info/METADATA")
            continue
        declared = re.search(r"^Version:\s*(?P<value>.+?)\s*$", text, re.MULTILINE)
        if declared is None:
            problems.append(f"{wheel}: METADATA declares no Version")
        elif declared.group("value") != version:
            problems.append(
                f"{wheel}: METADATA Version {declared.group('value')!r} is not the {version!r} in "
                f"{PYPROJECT} - the version must have one source"
            )

    for sdist in [p for p in files if p.name.endswith(".tar.gz")]:
        with tarfile.open(sdist) as archive:
            inside = archive.getnames()
        if not any(name.endswith(PYPROJECT) for name in inside):
            problems.append(f"{sdist}: does not contain {PYPROJECT}")
        if not any(name.endswith("PKG-INFO") for name in inside):
            problems.append(f"{sdist}: no PKG-INFO (not a real sdist)")
    return problems, ["built: " + ", ".join(names)]


# ---------------------------------------------------------------------------------------
# reporting and CLI
# ---------------------------------------------------------------------------------------


def write_github_outputs(values: dict[str, str], summary: str) -> list[str]:
    """Append the step outputs and the step summary when Actions gave us those files."""
    output = os.environ.get("GITHUB_OUTPUT", "")
    if output:
        with Path(output).open("a", encoding="utf-8") as handle:
            handle.write("".join(f"{key}={value}\n" for key, value in values.items()))
    body = os.environ.get("GITHUB_STEP_SUMMARY", "")
    if body:
        with Path(body).open("a", encoding="utf-8") as handle:
            handle.write(f"`{summary}`\n")
    return [f"{key}={value}" for key, value in values.items()]


def report(
    headline: str, payload: dict[str, object], problems: list[str], notes: list[str], as_json: bool
) -> int:
    """One verdict, in whichever form the caller asked for it."""
    if as_json:
        print(
            json.dumps(
                {
                    "ok": not problems,
                    "headline": headline,
                    "problems": problems,
                    "notes": notes,
                    **payload,
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0 if not problems else 1
    for note in notes:
        print(f"  note: {note}")
    for problem in problems:
        print(f"  problem: {problem}", file=sys.stderr)
    if problems:
        print(f"release_check: FAIL - {len(problems)} problem(s)", file=sys.stderr)
        return 1
    print(f"release_check: PASS - {headline}")
    return 0


def cmd_version(repo: Path, args: argparse.Namespace) -> int:
    version = pyproject_version(repo)
    if not version:
        print(f"release_check: {PYPROJECT} declares no [project] version", file=sys.stderr)
        return 2
    print(version)
    return 0


def cmd_mode(repo: Path, args: argparse.Namespace) -> int:
    mode = resolve_mode(repo, args.tag)
    if args.print_mode:
        print(mode.mode)
        return 0
    for line in write_github_outputs(mode.outputs(), mode.summary()):
        print(line)
    if not args.quiet:
        print(f"release_check: {mode.summary()}")
        for reason in mode.reasons:
            print(f"  note: {reason}")
    return 0


def cmd_check(repo: Path, args: argparse.Namespace) -> int:
    mode = resolve_mode(repo, args.tag)
    if args.gate_ref and not mode.is_release_ref:
        print(f"release_check: {mode.summary()}")
        return 0
    ctx = build_context(repo, mode, consistency=args.consistency)
    problems, notes = run_check(ctx)
    if args.consistency:
        headline = f"{ctx.version}: the version, the changelog and their format agree"
    elif ctx.strict:
        headline = f"{ctx.version} ({mode.mode}) is ready to tag"
    else:
        headline = f"{ctx.version} ({mode.mode}) rehearsed: the release-state rules were notes"
    return report(
        headline,
        {
            "version": ctx.version,
            "mode": mode.mode,
            "tag": mode.tag,
            "base_tag": ctx.base_tag,
            "last_tag": ctx.last_tag,
            "commits_since_base": ctx.commits_since_base,
            "changelog_commits": ctx.changelog_commits,
            "strict": ctx.strict,
            "publish": {"release": mode.publish_release, "pypi": mode.publish_pypi},
        },
        problems,
        notes,
        args.json,
    )


def cmd_notes(repo: Path, args: argparse.Namespace) -> int:
    version = pyproject_version(repo) or ""
    body = changelog_body_for(repo, version)
    if not body:
        print(f"release_check: {CHANGELOG} has no [{version}] section to publish", file=sys.stderr)
        return 1
    if args.out:
        Path(args.out).write_text(body, encoding="utf-8")
        print(f"release_check: wrote {args.out} for {version} ({len(body.splitlines())} lines)")
        return 0
    print(body, end="")
    return 0


def cmd_built(repo: Path, args: argparse.Namespace) -> int:
    dist = Path(args.dist)
    if not dist.is_absolute():
        dist = repo / dist
    problems, notes = built_problems(repo, dist)
    return report(
        f"{dist.name} carries the version", {"dist": str(dist)}, problems, notes, args.json
    )


def add_common(parser: argparse.ArgumentParser) -> None:
    """The options every subcommand takes, spelled once.

    They live on the subcommands rather than on the top level so the entry point stays a
    single ``bash scripts/ci/release_check.sh <flag>`` per CI step.
    """
    parser.add_argument(
        "--repo", default="", help="repository to inspect (default: this file's repo)"
    )
    parser.add_argument("--json", action="store_true", help="machine-readable report")
    parser.add_argument("--quiet", action="store_true", help="less chatter")


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(
        prog="release_check.py",
        description="Gate a release: version bump + changelog entry, and what may be published.",
    )
    sub = top.add_subparsers(dest="command", required=True)

    version = sub.add_parser("version", help="print the version pyproject.toml declares")
    add_common(version)

    mode = sub.add_parser("mode", help="what kind of run this is, and what it may publish")
    mode.add_argument(
        "--tag", default="", help="the tag being released (default: $RELEASE_TAG / the ref)"
    )
    mode.add_argument("--print-mode", action="store_true", help="print just the mode word")
    add_common(mode)

    check = sub.add_parser("check", help="the gate: version bump + changelog entry")
    check.add_argument("--tag", default="", help="the tag being released")
    check.add_argument(
        "--consistency",
        action="store_true",
        help="only the always-true rules (what ci.yml runs on every commit)",
    )
    check.add_argument(
        "--gate-ref",
        action="store_true",
        help="exit 0 saying nothing-to-do unless this ref is a release or dry-run tag",
    )
    add_common(check)

    notes = sub.add_parser("notes", help="the changelog section for this version")
    notes.add_argument("--out", default="", help="write it here instead of to stdout")
    add_common(notes)

    built = sub.add_parser("built", help="the built sdist/wheel carry this version")
    built.add_argument("--dist", default="dist", help="build output directory (default ./dist)")
    add_common(built)
    return top


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    repo = Path(args.repo).resolve() if args.repo else REPO_DEFAULT
    if not repo.is_dir():
        print(f"release_check: {repo} is not a directory", file=sys.stderr)
        return 2
    if args.command in {"mode", "check"} and not (repo / ".git").exists():
        print(
            f"release_check: {repo} is not a git repository, so there are no tags to compare with",
            file=sys.stderr,
        )
        return 2
    handlers = {
        "version": cmd_version,
        "mode": cmd_mode,
        "check": cmd_check,
        "notes": cmd_notes,
        "built": cmd_built,
    }
    return handlers[args.command](repo, args)


if __name__ == "__main__":
    raise SystemExit(main())
