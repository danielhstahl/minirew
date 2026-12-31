#!/usr/bin/env python3
# ruff: noqa: E501  (the table and message strings below are read as prose)
"""The verdict half of the dependency audit (`mini-hv3.4`): advisories in, pass/fail out.

This is the part of ``scripts/ci/audit.sh`` that has to make the decisions, split out for the
same reason ``release_check.sh`` and ``check_coverage_floor.py`` are: bash is fine at running
tools and shaping a job log, and useless at TOML, JSON and date arithmetic.

It reads one pip-audit JSON report (whatever produced it - ``uv export --frozen`` piped into
pip-audit, an audit of the synced ``.venv``, or a saved artifact replayed with
``--report``), and answers four questions:

* **which advisories apply**, with a severity - pip-audit does not report one, so each
  advisory is looked up at OSV (preferring the GHSA alias, which is the record that carries a
  GitHub rating), and the rating is what the gate keys on;
* **which of them an exception in ``.ci/audit-ignore.toml`` covers**, where an exception is
  only good if it names a reason and an expiry date that has not passed;
* **whether an exception is still earning its place**: one whose expiry has passed, or whose
  advisory no longer appears in the report, fails the run with its reason printed. That is
  what stops the ignore file becoming a mute button somebody leaves switched on;
* **what the log and the job summary should say**, which is a per-advisory table, plus the
  same table as GitHub-flavoured markdown in ``$GITHUB_STEP_SUMMARY``, plus a machine-readable
  verdict JSON next to the raw report.

Exit codes, because ``scripts/ci/audit.sh`` forwards them:

``0``  no unexpired high/critical advisory, and every exception still earns its place
``1``  a failing advisory, an expired exception, an unused exception, or a broken exception file
``2``  the inputs themselves are unusable (no such report, unreadable JSON, bad flag)

A severity that could not be resolved is treated as failing on purpose: "the rating service was
busy" is a reason to look, not a licence to stay green. The exception file is where "this one is
not actionable here" gets said out loud, with a name and a date attached.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

#: Where a severity rating is read from.  GHSA records carry ``database_specific.severity``;
#: OSV-native records sometimes only carry a CVSS vector or score.
OSV_VULN_URL = "https://api.osv.dev/v1/vulns/"

#: The ratings that fail the build when no exception covers them.  ``unknown`` is handled next
#: to it rather than in this tuple: a rating that could not be read is not a high-severity
#: finding, it is the audit not knowing, and "the rating service was busy" must not be a
#: green run - the way to say "this one is not actionable" is an exception with a reason.
FAILING_SEVERITIES = ("critical", "high")

#: The ratings, worst first. Anything outside this list is "unknown".
RATINGS = ("critical", "high", "moderate", "medium", "low")

#: An exception whose reason is shorter than this is a shrug, not a reason.  The coverage floor
#: guard (scripts/ci/check_coverage_floor.py) applies the same idea to its own justification
#: comment for the same reason: a required field nobody reads is a required field nobody obeys.
MIN_REASON_CHARS = 20

#: How long one OSV request may take, and how many are made. A run usually finds zero or one
#: advisory; the cap exists so a hostile number of them cannot hang a CI job.
LOOKUP_TIMEOUT_SECONDS = 15
LOOKUP_CAP = 50


# ---------------------------------------------------------------------------------------
# the records
# ---------------------------------------------------------------------------------------


@dataclass
class Advisory:
    """One (package, version, advisory) triple, with the verdict on it."""

    package: str
    version: str
    id: str
    aliases: list[str] = field(default_factory=list)
    description: str = ""
    fix_versions: list[str] = field(default_factory=list)
    severity: str = "unknown"
    severity_source: str = "not looked up"
    status: str = "informational"
    detail: str = ""

    @property
    def names(self) -> list[str]:
        """Every identifier this advisory is known by, GHSA ids first (they carry ratings)."""
        every = [self.id, *self.aliases]
        return sorted(set(every), key=lambda item: (0 if item.startswith("GHSA-") else 1, item))


@dataclass
class IgnoreEntry:
    """One ``[[exception]]`` from the ignore file, plus how it turned out."""

    id: str
    reason: str
    expires: dt.date
    package: str | None = None
    tracker: str = ""
    matched: int = 0
    #: False when the entry broke a rule of the file (no reason, a stub reason).  It is still
    #: printed, because the file is the record, but it covers nothing: an exception that does
    #: not meet the rules is not an exception.
    valid: bool = True

    @property
    def state(self) -> str:
        if not self.valid:
            return "invalid"
        if self.matched == 0:
            return "unused"
        if self.expires < dt.date.today():
            return "expired"
        return "in force"

    @property
    def days_left(self) -> int:
        return (self.expires - dt.date.today()).days


@dataclass
class Verdict:
    ok: bool = True
    problems: list[str] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)


# ---------------------------------------------------------------------------------------
# severity
# ---------------------------------------------------------------------------------------


def normalize_severity(value: object) -> str:
    """Map whatever a source calls a rating onto :data:`RATINGS`, or ``unknown``."""
    text = str(value or "").strip().lower()
    if text in RATINGS:
        return "moderate" if text == "medium" else text
    return "unknown"


def rating_from_cvss_score(score: float) -> str:
    """The CVSS v3/v4 base-score bands, as GitHub and NVD rate them."""
    if score >= 9.0:
        return "critical"
    if score >= 7.0:
        return "high"
    if score >= 4.0:
        return "moderate"
    if score > 0.0:
        return "low"
    return "unknown"


class SeverityLookup:
    """OSV per-advisory lookups, with the caching and the failure modes in one place.

    ``off`` is what the fixture tests use: a report that already names a severity needs no
    network, and a test that reached api.osv.dev would be a test that goes red when a rating
    changes upstream.
    """

    def __init__(self, mode: str = "auto", base_url: str = OSV_VULN_URL) -> None:
        self.mode = mode
        self.base_url = base_url if base_url.endswith("/") else f"{base_url}/"
        self.cache: dict[str, tuple[str, str]] = {}
        self.lookups = 0
        self.failures: list[str] = []

    def resolve(self, advisory: Advisory) -> tuple[str, str]:
        """``(severity, source)`` for one advisory, from the cheapest source that answers."""
        candidates = advisory.names
        key = "|".join(candidates)
        if key in self.cache:
            return self.cache[key]
        result = ("unknown", "no rating found")
        if self.mode != "off":
            result = self._ask_osv(candidates)
        self.cache[key] = result
        return result

    def _ask_osv(self, candidates: list[str]) -> tuple[str, str]:
        for vuln_id in candidates:
            if self.lookups >= LOOKUP_CAP:
                return "unknown", f"lookup cap ({LOOKUP_CAP}) reached"
            self.lookups += 1
            record = self._get(vuln_id)
            if record is None:
                continue
            rating = normalize_severity((record.get("database_specific") or {}).get("severity"))
            if rating != "unknown":
                return rating, f"osv:{vuln_id}"
            for entry in record.get("severity") or []:
                score = _cvss_score(entry.get("score"))
                if score is not None:
                    rating = rating_from_cvss_score(score)
                    if rating != "unknown":
                        return rating, f"osv:{vuln_id} cvss {score}"
        return "unknown", "no rating found at osv.dev"

    def _get(self, vuln_id: str) -> dict[str, Any] | None:
        url = self.base_url + urllib.parse.quote(vuln_id, safe="")
        request = urllib.request.Request(url, headers={"user-agent": "minirew-audit/1"})
        try:
            with urllib.request.urlopen(request, timeout=LOOKUP_TIMEOUT_SECONDS) as response:
                return json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
            self.failures.append(f"{vuln_id}: {exc}")
            return None


def _cvss_score(raw: object) -> float | None:
    """A base score out of a ``severity`` entry: either ``"7.5"`` or a ``CVSS:3.1/...`` vector."""
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass
    # CVSS vectors carry the base score in a component, and v3/v4 put it nowhere in the vector
    # at all, so a vector on its own cannot be scored here.  Fall through to "no answer".
    return None


# ---------------------------------------------------------------------------------------
# reading the inputs
# ---------------------------------------------------------------------------------------


def load_advisories(raw: object) -> list[Advisory]:
    """Flatten a pip-audit JSON report into advisories, in a stable order.

    Accepts both shapes pip-audit has shipped: a bare list of dependencies, and the
    ``{"dependencies": [...], "fixes": [...]}`` object.  A ``severity`` on a vulnerability is
    honoured if it is there (which is how a saved report replays without a network round trip).
    """
    if isinstance(raw, dict):
        dependencies = raw.get("dependencies") or []
    elif isinstance(raw, list):
        dependencies = raw
    else:
        raise ValueError(f"unrecognised report shape: {type(raw).__name__}")

    found: list[Advisory] = []
    for entry in dependencies:
        if not isinstance(entry, dict):
            continue
        package = str(entry.get("name") or "?")
        version = str(entry.get("version") or "?")
        for vuln in entry.get("vulns") or []:
            if not isinstance(vuln, dict):
                continue
            found.append(
                Advisory(
                    package=package,
                    version=version,
                    id=str(vuln.get("id") or "?"),
                    aliases=[str(a) for a in (vuln.get("aliases") or [])],
                    description=" ".join(str(vuln.get("description") or "").split())[:300],
                    fix_versions=[str(v) for v in (vuln.get("fix_versions") or [])],
                    **_severity_from_report(vuln),
                )
            )
    found.sort(key=lambda a: (a.package.lower(), a.version, a.id))
    return found


def _severity_from_report(vuln: dict[str, Any]) -> dict[str, str]:
    """A report that names a severity needs no lookup - which is how a saved artifact replays."""
    rating = normalize_severity(vuln.get("severity"))
    if rating == "unknown":
        return {"severity": "unknown", "severity_source": ""}
    return {"severity": rating, "severity_source": "report"}


def _as_date(raw: object) -> dt.date | None:
    """TOML gives a ``date``, YAML-style tools a string; anything else is not a date."""
    if isinstance(raw, dt.datetime):
        return raw.date()
    if isinstance(raw, dt.date):
        return raw
    if isinstance(raw, str):
        try:
            return dt.date.fromisoformat(raw.strip())
        except ValueError:
            return None
    return None


def load_exceptions(path: Path) -> tuple[list[IgnoreEntry], list[str]]:
    """Read the exception file: ``(entries, problems)``.

    Every problem here fails the run, because a half-written exception is exactly the quiet
    mute button the file is supposed to prevent: an entry with no reason is a shrug with a
    date on it, and an entry with no expiry is permanent.
    """
    if not path.is_file():
        return [], []
    try:
        parsed = tomllib.loads(path.read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        return [], [f"cannot parse {path}: {exc}"]

    raw = parsed.get("exception")
    if raw is None:
        return [], []
    if not isinstance(raw, list):
        return [], [f"{path}: [[exception]] must be a list of tables"]

    entries: list[IgnoreEntry] = []
    problems: list[str] = []
    for index, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            problems.append(f"{path}: exception #{index} is not a table")
            continue
        where = f"{path}: exception #{index}"
        advisory_id = str(item.get("id") or "").strip()
        reason = " ".join(str(item.get("reason") or "").split())
        expires = _as_date(item.get("expires"))
        valid = True
        if not advisory_id:
            problems.append(f"{where}: no `id` - an exception has to name the advisory it covers")
        if len(reason) < MIN_REASON_CHARS:
            valid = False
            problems.append(
                f"{where}: `reason` is {len(reason)} chars - an exception needs a real reason "
                f"({MIN_REASON_CHARS} chars minimum), not 'will fix' or a bare ticket number"
            )
        if expires is None:
            problems.append(
                f"{where}: `expires` is missing or not an ISO date (YYYY-MM-DD) - an exception "
                "that never expires is a permanent mute button"
            )
        unknown = sorted(set(item) - {"id", "reason", "expires", "package", "tracker"})
        if unknown:
            problems.append(
                f"{where}: unknown key(s) {', '.join(unknown)} - is one of them a typo?"
            )
        if not advisory_id or expires is None:
            continue
        entries.append(
            IgnoreEntry(
                id=advisory_id,
                reason=reason,
                expires=expires,
                package=(str(item["package"]).strip().lower() or None)
                if "package" in item
                else None,
                tracker=str(item.get("tracker") or ""),
                valid=valid,
            )
        )
    return entries, problems


# ---------------------------------------------------------------------------------------
# the decision
# ---------------------------------------------------------------------------------------


def matches(entry: IgnoreEntry, advisory: Advisory) -> bool:
    """Does this exception cover this advisory?

    The id may be written as either name the advisory goes by (CVE or GHSA), and a
    package-scoped exception only covers that package - which is the difference between "this
    advisory is not reachable in this dependency" and "advisories of this id are fine forever".
    """
    if entry.id not in advisory.names:
        return False
    if entry.package is not None:
        return entry.package == advisory.package.lower()
    return True


def decide(
    advisories: list[Advisory],
    entries: list[IgnoreEntry],
    lookup: SeverityLookup,
    problems: list[str],
) -> Verdict:
    """Set every advisory's status, and every exception's state.

    ``problems`` arrives holding whatever was wrong with the exception file itself (see
    :func:`load_exceptions`); the unparseable-entry rule and the expired/unused rules are the
    same kind of finding and end up in the same list, so there is one exit code and one list
    of things to fix.
    """
    verdict = Verdict(problems=list(problems))
    live_entries = [entry for entry in entries if entry.valid]
    for advisory in advisories:
        if advisory.severity == "unknown":
            advisory.severity, advisory.severity_source = lookup.resolve(advisory)
        covering = [entry for entry in live_entries if matches(entry, advisory)]
        for entry in covering:
            entry.matched += 1
        live = [entry for entry in covering if entry.expires >= dt.date.today()]
        if live:
            entry = max(live, key=lambda item: item.expires)
            advisory.status = "ignored"
            advisory.detail = f"exception to {entry.expires.isoformat()}: {entry.reason}"
            continue
        if advisory.severity in FAILING_SEVERITIES or advisory.severity == "unknown":
            advisory.status = "failing"
            expired = [entry for entry in covering if entry.expires < dt.date.today()]
            if expired:
                entry = min(expired, key=lambda item: item.expires)
                advisory.detail = (
                    f"its exception expired {entry.expires.isoformat()}: {entry.reason}"
                )
            elif advisory.severity == "unknown":
                advisory.detail = (
                    f"severity could not be read ({advisory.severity_source}); "
                    "triage it, or add an exception with a reason and a date"
                )
            else:
                advisory.detail = "no exception covers it"
        else:
            advisory.status = "informational"
            advisory.detail = ""

    for entry in entries:
        if entry.state == "expired":
            verdict.problems.append(
                f"EXPIRED  exception on {entry.id}"
                f"{f' ({entry.package})' if entry.package else ''}"
                f" expired {entry.expires.isoformat()} ({abs(entry.days_left)} days ago)"
                f" - reason on file: {entry.reason!r}"
            )
        elif entry.state == "unused":
            verdict.problems.append(
                f"UNUSED   exception on {entry.id}"
                f"{f' ({entry.package})' if entry.package else ''}"
                f" matches nothing in this report - it watches nothing, which is dead weight"
                f" that reads as cover: either the advisory is fixed (delete the entry) or the"
                f" id/package no longer matches."
                f" reason on file: {entry.reason!r}"
            )
    verdict.problems.sort()
    verdict.counts = {
        "advisories": len(advisories),
        "failing": sum(1 for a in advisories if a.status == "failing"),
        "ignored": sum(1 for a in advisories if a.status == "ignored"),
        "informational": sum(1 for a in advisories if a.status == "informational"),
        "exceptions": len(entries),
        "expired_exceptions": sum(1 for e in entries if e.state == "expired"),
        "unused_exceptions": sum(1 for e in entries if e.state == "unused"),
    }
    verdict.ok = not verdict.problems and not any(a.status == "failing" for a in advisories)
    return verdict


# ---------------------------------------------------------------------------------------
# the report
# ---------------------------------------------------------------------------------------

_COLUMNS = (
    ("PACKAGE", "package", 22),
    ("VERSION", "version", 12),
    ("ADVISORY", "id", 20),
    ("SEVERITY", "severity", 10),
    ("FIX", "fix", 12),
    ("STATUS", "status", 14),
)


def _row(values: dict[str, str], widths: dict[str, int]) -> str:
    out = []
    for header, key, _ in _COLUMNS:
        value = values[key]
        width = widths[header]
        out.append(value if len(value) > width else value.ljust(width))
    return "  ".join(out).rstrip()


HEADERS = {key: header for header, key, _ in _COLUMNS}


def render_table(advisories: list[Advisory]) -> list[str]:
    """The per-advisory table for the job log, column-aligned and truncated to fit."""
    if not advisories:
        return ["  (no advisories: nothing in the audited set matches a published advisory)"]
    widths = {header: len(header) for header, _, _ in _COLUMNS}
    cells: list[dict[str, str]] = []
    for advisory in advisories:
        fix = ", ".join(advisory.fix_versions) or "-"
        cells.append(
            {
                "package": advisory.package,
                "version": advisory.version,
                "id": advisory.id,
                "severity": advisory.severity,
                "fix": fix,
                "status": advisory.status.upper(),
            }
        )
    for header, key, cap in _COLUMNS:
        longest = max(len(cell[key]) for cell in cells)
        widths[header] = min(max(len(header), longest), max(len(header), cap))
    lines = [_row(HEADERS, widths)]
    for cell, advisory in zip(cells, advisories, strict=True):
        row = _row(cell, widths)
        note = advisory.detail or advisory.severity_source
        lines.append(f"{row}  {note}".rstrip())
    return lines


def render_markdown(advisories: list[Advisory], counts: dict[str, int], verdict: Verdict) -> str:
    """The same table for ``$GITHUB_STEP_SUMMARY``."""
    out = ["### Dependency audit", ""]
    head = (
        f"**{'PASS' if verdict.ok else 'FAIL'}** - {counts.get('advisories', 0)} advisories, "
        f"{counts.get('failing', 0)} failing, {counts.get('ignored', 0)} ignored, "
        f"{counts.get('informational', 0)} informational"
    )
    out.append(head)
    out.append("")
    if advisories:
        out.append("| package | version | advisory | severity | fix | status | note |")
        out.append("| --- | --- | --- | --- | --- | --- | --- |")
        for a in advisories:
            note = (a.detail or a.severity_source).replace("|", "/")
            out.append(
                f"| {a.package} | {a.version} | {a.id} | {a.severity} | "
                f"{', '.join(a.fix_versions) or '-'} | {a.status} | {note} |"
            )
        out.append("")
    if verdict.problems:
        out.append("```")
        out.extend(verdict.problems)
        out.append("```")
    return "\n".join(out) + "\n"


def write_step_summary(markdown: str) -> bool:
    """Append to ``$GITHUB_STEP_SUMMARY`` when running under Actions; say which happened."""
    target = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if not target:
        return False
    try:
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(markdown)
    except OSError as exc:
        print(f"note: could not write $GITHUB_STEP_SUMMARY ({target}): {exc}", file=sys.stderr)
        return False
    return True


# ---------------------------------------------------------------------------------------
# entry point
# ---------------------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="scripts/ci/audit_report.py",
        description="turn a pip-audit JSON report into a pass/fail verdict and a table",
    )
    parser.add_argument("--raw", required=True, type=Path, help="pip-audit JSON report to judge")
    parser.add_argument(
        "--ignore", type=Path, default=Path(".ci/audit-ignore.toml"), help="exception file"
    )
    parser.add_argument("--out", type=Path, help="where to write the verdict JSON")
    parser.add_argument(
        "--source",
        default="",
        help="one line saying what was audited, echoed into the log and the verdict",
    )
    parser.add_argument(
        "--severity",
        choices=("auto", "off"),
        default="auto",
        help="'off' trusts the report and never calls OSV (offline replay, fixture tests)",
    )
    parser.add_argument("--base-url", default=OSV_VULN_URL, help="OSV vuln endpoint (tests)")
    args = parser.parse_args(argv)

    try:
        raw = json.loads(args.raw.read_text(encoding="utf-8"))
    except FileNotFoundError:
        print(f"audit_report: no report to judge at {args.raw}", file=sys.stderr)
        return 2
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        print(f"audit_report: {args.raw} is not JSON: {exc}", file=sys.stderr)
        return 2
    try:
        advisories = load_advisories(raw)
    except ValueError as exc:
        print(f"audit_report: {args.raw} is not a pip-audit report: {exc}", file=sys.stderr)
        return 2

    entries, problems = load_exceptions(args.ignore)
    lookup = SeverityLookup("off" if not advisories else args.severity, args.base_url)
    verdict = decide(advisories, entries, lookup, problems)
    counts = verdict.counts
    counts["malformed_exceptions"] = len(problems)

    if args.source:
        print(f"audited:    {args.source}")
    print(
        f"advisories: {counts['advisories']} across "
        f"{len({a.package for a in advisories})} package(s)"
    )
    print(f"exceptions: {len(entries)} read from {args.ignore}")
    if args.severity == "off":
        print(
            "severity:   not looked up (--severity off); a rating the report does not carry is 'unknown'"
        )
    else:
        failures = f", {len(lookup.failures)} failed" if lookup.failures else ""
        print(f"severity:   osv.dev ({lookup.lookups} lookup(s){failures})")
    print()
    print("== advisories ==")
    for line in render_table(advisories):
        print(line)
    if entries:
        print()
        print(f"== exceptions ({args.ignore}) ==")
        for entry in entries:
            extra = f" package={entry.package}" if entry.package else ""
            tracker = f" tracker={entry.tracker}" if entry.tracker else ""
            print(
                f"  {entry.id}{extra} expires {entry.expires.isoformat()} "
                f"({entry.days_left:+}d) {entry.state.upper()}{tracker}"
            )
    if verdict.problems:
        print()
        print(f"== problems ({len(verdict.problems)}) ==")
        for problem in verdict.problems:
            print(f"  {problem}")
    print()
    if verdict.ok:
        print(
            f"AUDIT: OK - {counts['failing']} failing, "
            f"{counts['ignored']} ignored with a reason and a date, "
            f"{counts['informational']} informational"
        )
    else:
        print(
            "AUDIT: FAILED - "
            f"{counts['failing']} failing advisor{'y' if counts['failing'] == 1 else 'ies'}, "
            f"{counts['expired_exceptions']} expired exception(s), "
            f"{counts['unused_exceptions']} unused exception(s), "
            f"{counts['malformed_exceptions']} malformed exception(s)"
        )
        print(
            "         either upgrade past it (uv add / uv lock, then commit uv.lock)"
            f" or add an [[exception]] to {args.ignore} carrying id, reason and expires"
        )

    if args.out is not None:
        payload = {
            "schema": 1,
            "generated_by": "scripts/ci/audit_report.py",
            "generated_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
            "source": args.source,
            "raw_report": str(args.raw),
            "ignore_file": str(args.ignore),
            "severity_lookup": args.severity,
            "counts": counts,
            "ok": verdict.ok,
            "problems": verdict.problems,
            "advisories": [asdict(a) for a in advisories],
            "exceptions": [
                {
                    "id": e.id,
                    "package": e.package,
                    "reason": e.reason,
                    "expires": e.expires.isoformat(),
                    "tracker": e.tracker,
                    "matched": e.matched,
                    "state": e.state,
                }
                for e in entries
            ],
        }
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        print(f"\nwrote {args.out}")

    write_step_summary(render_markdown(advisories, counts, verdict))
    return 0 if verdict.ok else 1


if __name__ == "__main__":
    sys.exit(main())
