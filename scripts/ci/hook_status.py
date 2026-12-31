#!/usr/bin/env python3
"""Did the after-commit act-mcp check get installed here, and did it actually run for HEAD?

Three questions, one line each (`scripts/ci/hook_status.sh` is this script's entry point,
and `make hooks-status` / `make ci-status` are that entry point):

``hook``       is ``scripts/dev/post-commit`` installed, and does the installed copy still
               match it?  Delegated to ``scripts/dev/install-hooks.sh --status --json``,
               because that script owns the markers.
``runner``     which action runner does ``scripts/ci/run_all.sh --list`` resolve to here -
               act-mcp, act or local?  Same function, same precedence, no second copy.
``heartbeat``  does ``.ci/last-run.json`` record a real run of *this* HEAD, by that runner?

Nothing here re-runs anything: the answer comes from the record the last run left behind,
which is the point.  A clone where nobody ran `make hooks`, a hook that died halfway, a
record two commits old and a run that quietly fell back to `local` while act-mcp was
answering all exit non-zero and name the one command that fixes them.

Exit codes (the first failure found is the code; every line is still printed):

``0`` hook installed and current, HEAD has a green run recorded.
``1`` the hook is missing, stale, or somebody else's - fix: ``make hooks``.
``2`` HEAD has no trustworthy run recorded (missing, another commit, a failed-to-record
      fallback, or a ``--dryrun`` plan).
``3`` the recorded run did not use act-mcp while act-mcp resolves here - the rule this
      repository exists for.
``4`` the recorded run did not pass - read the jobs, then fix them before pushing.
``5`` this directory is not a git repository, so there is no HEAD to ask about.

An explicit runner choice (``git config mact.runner`` / ``$MINIREW_RUNNER``) is respected,
not second-guessed: a clone told to use ``local`` is not failing the act-mcp rule, it was
ordered to.  The line says it is forced, so the choice stays visible.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import run_workflows as rw  # noqa: E402 - scripts/ is not a package; same-dir import

ROOT_DEFAULT = HERE.parents[1]

#: The installer owns the hook, so the hook line is its answer, not a copy of it.
INSTALLER = "scripts/dev/install-hooks.sh"
#: The fix for anything the hook line can get wrong.
FIX_HOOKS = "make hooks"

HOOK_OK, HOOK_BAD = "OK", "FAIL"


def git(root: Path, *args: str) -> str:
    """``git -C root ...`` as a string; ``""`` when git or the answer is missing."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return proc.stdout.strip() if proc.returncode == 0 else ""


def hook_state(root: Path) -> dict[str, Any]:
    """What ``install-hooks.sh --status`` says, as a dict.

    The text fallback exists for a tree whose installer predates ``--json``: the exit code
    still separates good from bad, and that is enough to keep doctor honest.
    """
    script = root / INSTALLER
    if not script.is_file():
        return {
            "installed": False,
            "ours": False,
            "current": False,
            "state": "absent",
            "path": "",
            "detail": f"{INSTALLER} is missing, so there is nothing to install from",
        }
    try:
        proc = subprocess.run(
            ["bash", str(script), "--status", "--json"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "installed": False,
            "ours": False,
            "current": False,
            "state": "error",
            "path": "",
            "detail": f"{INSTALLER} --status would not run: {type(exc).__name__}: {exc}",
        }
    raw = proc.stdout.strip().splitlines()[-1] if proc.stdout.strip() else ""
    try:
        data = json.loads(raw)
        if isinstance(data, dict) and "state" in data:
            data["current"] = bool(data.get("current"))
            data["installed"] = bool(data.get("installed"))
            return data
    except (json.JSONDecodeError, IndexError):
        pass
    detail = (
        raw
        or next(
            (line for line in (proc.stderr or "").splitlines() if line.strip()),
            f"exit {proc.returncode}",
        )
    ).removeprefix("install-hooks: ")
    return {
        "installed": proc.returncode == 0 or "not installed" not in detail,
        "ours": proc.returncode == 0 or "not ours" not in detail,
        "current": proc.returncode == 0,
        "state": "current" if proc.returncode == 0 else "stale",
        "path": "",
        "detail": detail,
    }


def runner_state(root: Path) -> dict[str, Any]:
    """The runner ``run_all.sh --list`` would print, plus whether something forced it.

    ``detect_runner`` is the same call ``run_all.sh --list`` makes, so the answer cannot
    drift from what a real run would use; its "no act-mcp available" note is captured here
    rather than printed, because this script is asked the question, not asked to run it.
    """
    forced = os.environ.get("MINIREW_RUNNER", "").strip()
    forced_by = "$MINIREW_RUNNER" if forced else ""
    if not forced:
        configured = git(root, "config", "mact.runner")
        if configured:
            forced, forced_by = configured, "git config mact.runner"
    note = io.StringIO()
    try:
        with contextlib.redirect_stderr(note):
            auto = rw.detect_runner(root, "")
            chosen = rw.detect_runner(root, forced) if forced else auto
    except rw.ConfigError as exc:
        return {"error": str(exc), "forced_by": forced_by}
    return {
        "name": chosen.kind,
        "detail": chosen.detail,
        "label": chosen.label(),
        "auto": auto.kind,
        "auto_label": auto.label(),
        "forced_by": forced_by,
        "note": note.getvalue().strip(),
    }


def read_heartbeat(ci_dir: Path) -> dict[str, Any] | None:
    """``.ci/last-run.json`` as a dict, or ``None`` (missing, unreadable, not an object)."""
    path = ci_dir / rw.HEARTBEAT_NAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def heartbeat_state(
    record: dict[str, Any] | None, head: str, runner: dict[str, Any]
) -> dict[str, Any]:
    """Is HEAD covered by the record, and by the runner we would have used?"""
    state: dict[str, Any] = {"recorded": False, "head": head, "record": record}
    if record is None:
        state["problem"] = (
            f"no run is recorded for HEAD ({head[:12] or 'no commits'}): {FIX_HOOKS}, then commit"
            " - or run `make ci` to check HEAD now"
        )
        return state
    recorded = str(record.get("commit", ""))
    if head and recorded != head:
        state["problem"] = (
            f"the recorded run is for {recorded[:12] or 'nothing'}, not HEAD ({head[:12]})"
            f": the commit after it was never checked - {FIX_HOOKS} and re-run, or `make ci`"
        )
        return state
    if record.get("dryrun"):
        state["problem"] = (
            "the recorded run was --dryrun, which is a plan and not a check: make ci to really run it"
        )
        return state
    if not record.get("jobs"):
        note = str(record.get("note", "the run did not record any jobs"))
        state["problem"] = (
            f"the recorded run has no jobs ({note}): run `make ci` to get a real verdict"
        )
        return state
    state["recorded"] = True
    used = str(record.get("runner", "?"))
    state["runner"] = used
    forced = bool(runner.get("forced_by"))
    if not forced and runner.get("auto") == "act-mcp" and used != "act-mcp":
        state["problem"] = (
            f"the recorded run used {used}, but an act-mcp runner is available here"
            f" ({runner.get('auto_label', 'act-mcp')}): run `make ci` so HEAD is checked by act-mcp"
        )
        state["runner_mismatch"] = True
        return state
    if str(record.get("result", "")) not in ("OK", "PASS"):
        state["problem"] = (
            f"the run recorded for HEAD {head[:12]} did not pass"
            f" ({record.get('result', 'no result')} - {record.get('summary', 'no summary')}):"
            " fix it before you push"
        )
        state["red"] = True
        return state
    state["ok"] = True
    return state


def status(root: Path, ci_dir: str = ".ci") -> dict[str, Any]:
    """The three answers, plus the problems and the exit code that follows from them."""
    head, branch = rw.git_head(root)
    hook = hook_state(root)
    runner = runner_state(root)
    record = read_heartbeat(root / ci_dir)

    problems: list[str] = []
    code = 0
    if not git(root, "rev-parse", "--git-dir"):
        problems.append(f"{root} is not a git repository, so there is no HEAD to check")
        code = 5

    if hook.get("current"):
        hook_line = str(hook.get("detail", "installed and current")).removeprefix("install-hooks: ")
    else:
        state = str(hook.get("state"))
        source = str(hook.get("source", "scripts/dev/post-commit"))
        hook_line = {
            "missing": f"after-commit CI check not installed: {FIX_HOOKS}",
            "absent": f"after-commit CI check not installed ({INSTALLER} is missing): see docs/ci.md 2",
            "stale": f"after-commit CI check is older than {source}: {FIX_HOOKS}",
            "foreign": (
                "the installed post-commit hook is not ours, so nothing of ours runs:"
                " see docs/ci.md 2 (install-hooks.sh --force backs the other hook up)"
            ),
        }.get(state, f"{hook.get('detail', state)}: {FIX_HOOKS}")
        problems.append(hook_line)
        code = code or 1

    if "error" in runner:
        runner_line = f"cannot resolve a runner ({runner['error']})"
        problems.append(runner_line)
        code = code or 1
    else:
        runner_line = runner["label"]
        if runner.get("forced_by"):
            runner_line += (
                f" - forced by {runner['forced_by']} (auto-detect: {runner['auto_label']})"
            )
        if runner.get("note"):
            runner_line += f" ({runner['note']})"

    beat = heartbeat_state(record, head, runner)
    if beat.get("ok"):
        rec = record or {}
        counts = rec.get("counts", {})
        heartbeat_line = (
            f"HEAD {head[:12]} checked by {rec.get('recorded_by', '?')} on "
            f"{beat.get('runner', '?')} - {rec.get('result')}:"
            f" {rec.get('summary', '')} ({rec.get('duration_seconds', '?')}s,"
            f" finished {rec.get('finished_at', '?')},"
            f" {len(rec.get('jobs', []))} job(s):"
            f" {counts.get('pass', 0)} pass / {counts.get('fail', 0)} fail /"
            f" {counts.get('skipped', 0)} skipped)"
        )
    else:
        heartbeat_line = beat.get("problem", "no run recorded")
        problems.append(heartbeat_line)
        code = code or (4 if beat.get("red") else 3 if beat.get("runner_mismatch") else 2)

    return {
        "workspace": str(root),
        "head": head,
        "short_head": head[:12],
        "branch": branch,
        "hook": hook,
        "runner": runner,
        "heartbeat": record,
        "lines": {
            "hook": (HOOK_OK if hook.get("current") else HOOK_BAD, hook_line),
            "runner": (
                HOOK_BAD if "error" in runner else HOOK_OK,
                runner_line,
            ),
            "heartbeat": (HOOK_OK if beat.get("ok") else HOOK_BAD, heartbeat_line),
        },
        "problems": problems,
        "fix": FIX_HOOKS,
        "ok": not problems,
        "exit_code": code,
    }


def render(answer: dict[str, Any]) -> str:
    """The three lines, aligned - what a human and a commit message both read."""
    width = max(len(name) for name in answer["lines"]) + 1
    out = []
    for name in ("hook", "runner", "heartbeat"):
        mark, text = answer["lines"][name]
        out.append(f"{name:<{width}} {mark:<4}  {text}")
    return "\n".join(out)


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="scripts/ci/hook_status.sh",
        description=__doc__.splitlines()[0],
    )
    p.add_argument("--json", action="store_true", help="one JSON object instead of the three lines")
    p.add_argument(
        "--ci-dir",
        default=os.environ.get("CI_DIR", ".ci"),
        help="where to look for last-run.json (default .ci, $CI_DIR)",
    )
    p.add_argument("--workspace", default=str(ROOT_DEFAULT), help=argparse.SUPPRESS)
    return p


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    root = Path(args.workspace).resolve()
    answer = status(root, args.ci_dir)
    if args.json:
        print(json.dumps(answer, indent=2))
    else:
        print(render(answer))
    return int(answer["exit_code"])


if __name__ == "__main__":
    sys.exit(main())
