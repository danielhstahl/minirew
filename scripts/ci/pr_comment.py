#!/usr/bin/env python3
"""Write a report block onto the pull request, or say why it cannot (mini-hv3.9).

Both of the new reporters (``scripts/ci/coverage_report.py`` and
``scripts/ci/bench_report.py``) want the same thing: put their Markdown block where a reviewer
sees it without leaving the pull request.  The step summary is that place on a run page and
everywhere there is no pull request to comment on; the PR comment is the one that survives
being on the phone.  This module is the only place that talks to GitHub, which keeps it small
enough to test with a stub ``gh`` on PATH and no network at all.

The bargain this module exists to enforce:

* **reporting is never a failure.** Every problem - no token, no ``gh``, no pull request, an API
  that answered 500 - is a printed line and a zero exit.  The block is already in the step
  summary; losing the comment must not turn a green job red.  That is also what makes it safe
  from a fork, where the token is read-only by design.
* **one comment per report per PR**, found by an HTML marker in the body and updated in place,
  so forty pushes do not leave forty comments.
* **least privilege, and no secret in a log line.** The token is read from the environment and
  handed to ``gh api`` on stdin as JSON; nothing here prints it or puts it in a URL.

Exit-code-wise nothing here exits: the callers import it and print the status line it returns.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

#: What ``gh api`` is called through.  A module attribute so a test can point it at a stub
#: without touching PATH, even though the PATH stub is the path used by the guard tests.
GH = "gh"

#: How long one ``gh api`` call is allowed to take.  A hung API call must not hang a CI step
#: whose whole job is "be a nice-to-have extra".
TIMEOUT_SECONDS = 60

_EVENT_NUMBER = re.compile(r"^\s*\"number\"\s*:\s*(\d+)\s*,?\s*$", re.MULTILINE)


@dataclass(frozen=True)
class Outcome:
    """What happened.  ``line`` is what the caller prints; ``posted`` gates the wording."""

    posted: bool
    action: str  # created | updated | skipped
    detail: str

    @property
    def line(self) -> str:
        return f"pr comment: {self.action}: {self.detail}"


def skipped(detail: str) -> Outcome:
    """The only non-posting outcome, and always a sentence saying what was missing."""
    return Outcome(posted=False, action="skipped", detail=detail)


def token(env: Mapping[str, str] | None = None) -> str:
    """The token ``gh`` would use, or "" when there is none.

    ``gh`` prefers ``GH_TOKEN`` and falls back to ``GITHUB_TOKEN``; the workflow-provided
    ``GITHUB_TOKEN`` on a pull_request run is read-only unless the job asked for
    ``pull-requests: write``, which is exactly the case that has to degrade out loud.
    """
    environ = os.environ if env is None else env
    return (environ.get("GH_TOKEN") or environ.get("GITHUB_TOKEN") or "").strip()


def repository(env: Mapping[str, str] | None = None) -> str:
    """``owner/repo`` for the API path, from the environment ``gh`` was given."""
    environ = os.environ if env is None else env
    value = (environ.get("GITHUB_REPOSITORY") or "").strip().strip("/")
    if value:
        return value
    # No environment (a local run against a clone): ask gh, which knows the origin remote.
    data = _gh(["repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"], env=env)
    if isinstance(data, str) and "/" in data:
        return data.strip()
    return ""


def pull_request_number(env: Mapping[str, str] | None = None) -> str:
    """The open pull request for this run, or "".

    Three sources, in the order they are trustworthy:

    * ``MINIREW_PR_NUMBER`` - the escape hatch, and the only one that works locally;
    * ``GITHUB_EVENT_NUMBER`` / the ``number`` field of ``GITHUB_EVENT_PATH`` - what Actions
      hands a ``pull_request`` run;
    * ``refs/pull/<n>/merge`` in ``GITHUB_REF`` - the shape a fork's run still carries.
    """
    environ = os.environ if env is None else env
    explicit = (
        environ.get("MINIREW_PR_NUMBER") or environ.get("GITHUB_EVENT_NUMBER") or ""
    ).strip()
    if explicit.isdigit():
        return explicit
    event = (environ.get("GITHUB_EVENT_PATH") or "").strip()
    if event and Path(event).is_file():
        try:
            payload: Any = json.loads(Path(event).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            payload = None
        if isinstance(payload, dict):
            number = payload.get("number")
            if isinstance(number, int) or str(number).isdigit():
                return str(number)
    match = re.search(r"(?:^|/)pull/(\d+)(?:/|$)", environ.get("GITHUB_REF", ""))
    return match.group(1) if match else ""


def available(env: Mapping[str, str] | None = None) -> tuple[bool, str]:
    """Can a comment be posted at all?  The second half of the tuple is the reason it cannot."""
    environ = os.environ if env is None else env
    if shutil.which(environ.get("MINIREW_GH", GH)) is None:
        return False, f"`{GH}` is not installed on this runner"
    if not token(environ):
        return False, "no GITHUB_TOKEN (or GH_TOKEN) in the environment"
    repo = repository(environ)
    if not repo:
        return False, "this is not a GitHub repository (no GITHUB_REPOSITORY and no origin remote)"
    number = pull_request_number(environ)
    if not number:
        return False, "this run is not a pull_request event (no pull request to comment on)"
    return True, f"pull request #{number} of {repo}"


# ---------------------------------------------------------------------------------
# the two gh calls
# ---------------------------------------------------------------------------------


def _gh(args: list[str], *, env: Mapping[str, str] | None = None, stdin: str = "") -> Any:
    """Run ``gh``, parse its stdout as JSON, and never raise.

    Returns the parsed JSON, the raw stdout when it is not JSON, or ``None`` on any failure;
    the failure text goes to stderr so the job log says what the API said.
    """
    environ = os.environ if env is None else env
    program = environ.get("MINIREW_GH", GH)
    command = [program, *args]
    try:
        run = subprocess.run(  # noqa: S603 - a fixed program name, arguments are ours
            command,
            input=stdin,
            capture_output=True,
            text=True,
            timeout=TIMEOUT_SECONDS,
            check=False,
            env=dict(environ),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"note: `{program}` could not run: {exc}", file=sys.stderr)
        return None
    if run.returncode != 0:
        # No token in argv or in this message: gh's own error text is safe to echo, the
        # environment it failed in is not.
        detail = (run.stderr or run.stdout).strip().splitlines()
        print(
            f"note: `{program} {' '.join(args[:2])}` exited {run.returncode}: {detail[:1]}",
            file=sys.stderr,
        )
        return None
    text = run.stdout.strip()
    if not text:
        return ""
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def find_comments(
    marker: str, *, repo: str, number: str, env: Mapping[str, str] | None = None
) -> list[str]:
    """Ids of the comments on this PR that carry ``marker``, oldest first (paginated ascending)."""
    path = f"repos/{repo}/issues/{number}/comments?per_page=100"
    jq = f".[] | select(.body | contains({json.dumps(marker)})) | .id"
    data = _gh(["api", "--paginate", path, "--jq", jq], env=env)
    if data is None or isinstance(data, dict):
        return []
    if isinstance(data, list):
        return [str(item) for item in data if str(item).strip()]
    text = str(data)
    return [line.strip() for line in text.splitlines() if line.strip()]


def _post(path: str, body: str, *, method: str, env: Mapping[str, str] | None = None) -> Any:
    """One comment write.  The body goes as JSON on stdin, never in argv."""
    payload = json.dumps({"body": body})
    args = ["api"]
    if method != "POST":
        args += ["-X", method]
    return _gh([*args, path, "--input", "-"], env=env, stdin=payload)


def _html_url(data: Any) -> str:
    return str(data.get("html_url") or "") if isinstance(data, dict) else ""


# ---------------------------------------------------------------------------------
# the one public entry point
# ---------------------------------------------------------------------------------


def publish(
    markdown: str,
    *,
    marker: str,
    title: str,
    env: Mapping[str, str] | None = None,
    force: bool = False,
    forbid: bool = False,
) -> Outcome:
    """Create-or-update this report's comment on the pull request.

    ``marker`` is the HTML comment that identifies *this* report's comment (one per report, so
    the coverage block and the benchmark block do not overwrite each other).  ``force`` says
    "try even though the environment does not look like a pull request", and ``forbid`` says
    "the caller was told not to" (``--no-comment``).  Neither changes anything else: a refusal
    to post is always a printed line and never a non-zero exit.
    """
    if forbid:
        return skipped("--no-comment was given; the block is only in the step summary")
    ok, why = available(env)
    if not ok and not force:
        return skipped(f"{why}; the block is only in the step summary")
    if not ok and force and not token(env):
        return skipped(f"{why}; --comment asked for a post that needs a token")
    repo = repository(env)
    number = pull_request_number(env)
    if not repo or not number:
        return skipped(
            "could not work out which pull request this is "
            "(set MINIREW_PR_NUMBER=123 to point it at one); the block is only in the step summary"
        )
    body = f"{marker}\n\n{markdown.rstrip()}\n\n_{title}_\n"
    existing = find_comments(marker, repo=repo, number=number, env=env)
    if existing:
        target = existing[0]
        data = _post(f"repos/{repo}/issues/comments/{target}", body, method="PATCH", env=env)
        if data is None:
            return skipped(f"updating comment #{target} failed; the block is in the step summary")
        extra = f" ({len(existing)} matching comments, oldest kept)" if len(existing) > 1 else ""
        return Outcome(True, "updated", f"#{target} on {repo}#{number}{extra}")
    data = _post(f"repos/{repo}/issues/{number}/comments", body, method="POST", env=env)
    if data is None:
        return skipped(
            "posting failed (a fork's token cannot write?); the block is in the step summary"
        )
    url = _html_url(data)
    return Outcome(True, "created", f"on {repo}#{number}{f' at {url}' if url else ''}")
