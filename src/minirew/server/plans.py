"""``POST /api/optimize`` and ``/api/plans`` - the optimiser's output over HTTP.

Nothing here re-derives a filter: :func:`minirew.report.plan_from_session` and
:func:`minirew.report.write_artifacts` already produce ``plan.json``, the markdown/HTML
report, the REW PEQ text and - given a template preset - the Flex HT settings XML,
headless.  This module adds the three things an HTTP front end needs and nothing else:

* **naming and a home for each run of it**: ``<root>/plans/<plan-id>/``, the same directory
  layout ``minirew optimize --out`` writes, so a plan fetched over the API is a directory
  you can also hand to ``minirew report --check``;
* **``plan.json`` plus a ``meta.json``** that records which session it came from and which
  request asked for it (the plan document itself is deliberately machine-reproducible and
  does not carry the request);
* **artefact download by meaning** (``.../artifacts/plan``, ``/report``, ``/html``,
  ``/xml``, ``/rew:<channel>``, ``/plot:<channel>``) instead of by path, under a
  **content-addressed filename** (``plan-a1b2c3d4e5f6.json``, see
  :mod:`minirew.server.store`), which is what the UI's download buttons want;
* **``constraints``** - the filter count, the cut-only policy and the frequency range a run
  was fitted under, editable per request and echoed back, so the console's constraint form
  and the plan's own ``[optimizer]`` block can never drift apart;
* **verification** (``POST /api/plans/{id}/verify``): re-measure once the preset is loaded
  and read back *measured vs target vs predicted-post-EQ* per channel, so the promise in the
  report can be checked against the room.

The Flex HT template is supplied three ways and none of them needs a path from the client:
``template_xml`` carries the operator's current preset export inline, ``template`` names a
file the server can already see, and ``template_preset`` names a version in the preset store
(:mod:`minirew.history`, ``mini-pep.4``) - which is what lets a plan say "preserve whatever is
in the box now" without anybody pasting a megabyte of XML.
"""

from __future__ import annotations

import contextlib
import json
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..config import AppConfig
from ..history import HistoryError
from ..logging import get_logger, log_with_fields
from ..report import plan_from_session, write_artifacts
from ..util import iso_now
from .auth import get_hub, get_plans, require_token
from .errors import ApiError
from .store import (
    DIGEST_HEX,
    SHA_QUERY_HELP,
    check_digest,
    describe_file,
    download_headers,
    download_name,
    file_sha256,
    media_type,
    resolve_inside,
    safe_name,
)

router = APIRouter(tags=["optimizer"], dependencies=[Depends(require_token)])

#: Artefact kinds that are one fixed file inside a plan directory.
PLAN_ARTIFACTS: dict[str, str] = {
    "plan": "plan.json",
    "report": "report.md",
    "markdown": "report.md",
    "md": "report.md",
    "html": "report.html",
    "xml": "flex-ht-settings.xml",
    "preset": "flex-ht-settings.xml",
    "verification": "verification.json",
}
#: Artefact kinds that need a channel: ``rew:L``, ``plot:SubFront``.
CHANNEL_ARTIFACTS = {"rew": ("peq", "{channel}.rew.txt"), "plot": ("plots", "{channel}.svg")}
#: The API's own provenance file inside a plan directory.
PLAN_META = "meta.json"
#: Every verification of one plan, newest last (written by :meth:`PlanStore.verify`).
VERIFICATION_FILE = "verification.json"
#: What a verification record calls itself, so a reader can tell it from a plan.
VERIFICATION_SCHEMA = "minirew-plan-verification/1"
#: How far the measured post-EQ curve may sit from the predicted one and still be "as planned".
DEFAULT_VERIFY_TOLERANCE_DB = 2.0
#: The verdicts a verification row can carry (advertised in ``GET /api/version``).
VERIFY_VERDICTS = ("as-planned", "better", "worse", "no-fit", "unverified")
#: Verdicts a UI colours green/amber/red, in the API's own words.
VERIFY_VERDICT_KINDS = {
    "as-planned": "ok",
    "better": "ok",
    "worse": "bad",
    "no-fit": "warn",
    "unverified": "warn",
}
#: A verification keeps its last few rounds in one file; older ones are history, not data.
MAX_VERIFICATIONS = 20

log = get_logger("server")


class OptimizeRequest(BaseModel):
    """``POST /api/optimize``: which session to plan, and the overrides to plan it with."""

    model_config = ConfigDict(extra="forbid")

    #: The session to plan from (a session id / run id).  ``run_id`` is accepted as an alias.
    session_id: str | None = None
    run_id: str | None = None
    #: Smoothing band to fit on; must be one the session measured (default: 1/6).
    smoothing: str | None = None
    #: Listening position to time-align against (default: the best covered one).
    position: str | None = None
    #: The output the delays are measured against.  Default: the config's ``[delays]``
    #: reference, else whichever output arrived first.  This is ``minirew delays --reference``
    #: over the wire, so a remote plan and a local one can be given the same zero point.
    delay_reference: str | None = None
    #: The reserve put on that output, ms, so every delay stays non-negative (a Flex HT delay
    #: word is unsigned).  Default: ``[delays] headroom_ms``, 12 ms.
    delay_headroom_ms: float | None = Field(default=None, ge=0.0, le=1000.0)
    #: Narrow the plan to these channels (default: everything measured).
    channels: list[str] | None = None
    #: Target override: a built-in preset (``flat``, ``harman``) or a curve file the server reads.
    target: str | None = None
    #: Constraint: how many biquads one output may spend (``0`` fits no EQ at all).
    max_filters: int | None = Field(default=None, ge=0, le=64)
    #: Constraint: forbid positive-gain filters (the shipped policy; boosts eat headroom).
    cut_only: bool | None = None
    #: Constraint: lowest frequency a filter may sit at (the device's own bound, 20 Hz by default).
    min_frequency_hz: float | None = Field(default=None, gt=0.0)
    #: Constraint: highest frequency a filter may sit at (8 kHz by default on the Flex HT).
    max_frequency_hz: float | None = Field(default=None, gt=0.0)
    #: Consolidate a sub pair into one PEQ (the default, and the reference workflow).
    with_multisub: bool = True
    #: Render the per-channel SVGs (needs matplotlib; the reports drop the figures instead).
    plots: bool = True
    #: Current Flex HT preset export, inline: the half the plan does not name is preserved.
    template_xml: str | None = None
    #: ...or a path to such a file, readable by the server process.
    template: str | None = None
    #: ...or the name it was saved under in the preset store (``GET /api/history/preset``),
    #: which is how "plan from the preset the box is actually running" is said over HTTP
    #: without anybody pasting a path or a megabyte of XML (``mini-pep.4``).
    template_preset: str | None = None
    #: Which stored version of it (default: the newest).
    template_version: int | None = Field(default=None, ge=1)
    #: Ask for a specific plan id (must not exist yet).
    plan_id: str | None = None

    @property
    def session(self) -> str:
        """The session id, from either field."""
        session_id = self.session_id or self.run_id
        if not session_id:
            raise ApiError.bad_request("session_id (or run_id) is required")
        return session_id

    @model_validator(mode="after")
    def _band(self) -> OptimizeRequest:
        if (
            self.min_frequency_hz is not None
            and self.max_frequency_hz is not None
            and self.min_frequency_hz >= self.max_frequency_hz
        ):
            raise ValueError("min_frequency_hz must be below max_frequency_hz")
        return self

    def apply_to(self, config: AppConfig) -> AppConfig:
        """This request's constraint/target overrides, folded into ``config``.

        One place on purpose: the constraint chips the console shows are read back out of the
        config this produced, so the numbers on screen are the numbers the fitter saw.
        """
        limits = config.optimizer
        updates: dict[str, Any] = {}
        if self.max_filters is not None:
            updates["max_filters_per_output"] = int(self.max_filters)
        if self.cut_only is not None:
            updates["cut_only"] = bool(self.cut_only)
        low = self.min_frequency_hz
        high = self.max_frequency_hz
        if low is not None:
            updates["min_frequency_hz"] = float(low)
        if high is not None:
            updates["max_frequency_hz"] = float(high)
        if (
            updates.get("min_frequency_hz") is not None
            and updates.get("max_frequency_hz") is not None
            and updates["min_frequency_hz"] >= updates["max_frequency_hz"]
        ):
            raise ApiError.bad_request(
                "min_frequency_hz must be below max_frequency_hz",
                min_frequency_hz=updates["min_frequency_hz"],
                max_frequency_hz=updates["max_frequency_hz"],
            )
        if updates:
            config = config.model_copy(update={"optimizer": limits.model_copy(update=updates)})
        if self.target:
            path = Path(self.target)
            update = (
                {"kind": "file", "path": str(path)} if path.is_file() else {"kind": self.target}
            )
            config = config.model_copy(update={"target": config.target.model_copy(update=update)})
        return config

    def constraints(self, config: AppConfig) -> dict[str, Any]:
        """The constraints the fit actually ran under (resolved, not what was omitted)."""
        limits = config.optimizer
        return {
            "max_filters_per_output": int(limits.max_filters_per_output),
            "cut_only": bool(limits.cut_only),
            "min_frequency_hz": float(limits.min_frequency_hz),
            "max_frequency_hz": float(limits.max_frequency_hz),
            "max_total_gain_db": float(limits.max_total_gain_db),
            "max_total_cut_db": float(limits.max_total_cut_db),
            "gain_step_db": float(limits.gain_step_db),
            "target_tolerance_db": float(limits.target_tolerance_db),
            "target": self.target,
            "with_multisub": bool(self.with_multisub),
            "channels": list(self.channels) if self.channels else None,
            "position": self.position,
            "asked": self.model_dump(exclude_none=True, exclude={"plan_id", "template_xml"}),
        }


class VerifyRequest(BaseModel):
    """``POST /api/plans/{plan_id}/verify``: which re-measurement to compare against the plan."""

    model_config = ConfigDict(extra="forbid")

    #: The session measured *after* the preset was loaded (``run_id`` is an alias).
    session_id: str | None = None
    run_id: str | None = None
    #: Smoothing band to read the post-EQ curves at (default: the plan's own band).
    smoothing: str | None = None
    #: Seat to read them at (default: the best covered one in that session).
    position: str | None = None
    #: Narrow the comparison (default: every channel the plan fitted).
    channels: list[str] | None = None
    #: How far measured-post-EQ may sit from predicted-post-EQ and still count as delivered.
    tolerance_db: float | None = Field(default=None, gt=0.0, le=24.0)
    #: Ask for a specific verification id (must not be used yet).
    verify_id: str | None = None

    @property
    def session(self) -> str:
        session_id = self.session_id or self.run_id
        if not session_id:
            raise ApiError.bad_request("session_id (or run_id) is required")
        return session_id


class PlanStore:
    """``<root>/plans``: each optimiser run in its own directory, addressable by id."""

    def __init__(
        self, plans_dir: str | Path, *, runs_dir: str | Path, config: AppConfig | None = None
    ):
        self.plans_dir = Path(plans_dir)
        self.plans_dir.mkdir(parents=True, exist_ok=True)
        self.runs_dir = Path(runs_dir)
        self.config = config or AppConfig()
        self._lock = threading.Lock()

    # -- run ----------------------------------------------------------------

    def optimize(self, body: OptimizeRequest, runs_dir: Path | None = None) -> dict[str, Any]:
        """Plan a session and write its artefacts; returns the plan's own summary."""
        session_id = body.session
        runs_dir = Path(runs_dir) if runs_dir is not None else self.runs_dir
        session_dir = resolve_inside(runs_dir, safe_name(session_id, what="session id"))
        if not (session_dir / "manifest.json").is_file():
            raise ApiError.not_found(f"session {session_id!r} to plan from", session_id=session_id)
        plan_id = self._new_plan_id(body.plan_id)
        out = self.plans_dir / plan_id
        out.mkdir(parents=True, exist_ok=True)
        config = body.apply_to(self.config)
        template = self._template(body, out)
        plan = plan_from_session(
            session_dir,
            config=config,
            smoothing=body.smoothing,
            position=body.position,
            channels=body.channels,
            with_multisub=body.with_multisub,
            delay_reference=body.delay_reference,
            delay_headroom_ms=body.delay_headroom_ms,
        )
        artifacts = write_artifacts(plan, out, template=template, plots=body.plots, config=config)
        document = plan.to_json_dict()
        payload = {
            "plan_id": plan_id,
            "created_at": iso_now(),
            "session_id": session_id,
            "schema": plan.schema,
            "generated_at": plan.generated_at,
            "smoothing": plan.target.get("smoothing"),
            "channels": list(plan.channel_names),
            "totals": plan.compute_totals(),
            "constraints": body.constraints(config),
            "warnings": list(plan.warnings),
            "notes": list(artifacts.notes),
            "xml_warnings": list(artifacts.xml_warnings),
            "verifications": 0,
            "request": body.model_dump(exclude_none=True),
        }
        (out / PLAN_META).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        log_with_fields(
            log,
            "info",
            "plan written",
            plan_id=plan_id,
            session_id=session_id,
            channels=len(plan.channel_names),
            filters=plan.n_filters,
        )
        return {
            **payload,
            "artifacts": self.artifacts(plan_id),
            "plan": document,
            "url": f"/api/plans/{plan_id}",
        }

    # -- read ---------------------------------------------------------------

    def rows(self) -> list[dict[str, Any]]:
        """One row per plan, oldest first (a corrupt ``meta.json`` is reported, not fatal)."""
        rows: list[dict[str, Any]] = []
        for directory in sorted(path for path in self.plans_dir.iterdir() if path.is_dir()):
            meta = self._meta(directory)
            rows.append(
                {
                    "plan_id": directory.name,
                    "created_at": meta.get("created_at") or _mtime(directory),
                    "session_id": meta.get("session_id"),
                    "channels": meta.get("channels") or [],
                    "totals": meta.get("totals") or {},
                    "constraints": meta.get("constraints") or {},
                    "verifications": int(meta.get("verifications") or 0),
                    "warning_count": len(meta.get("warnings") or []),
                    "url": f"/api/plans/{directory.name}",
                }
            )
        return rows

    def get(self, plan_id: str) -> dict[str, Any]:
        """The plan document plus its metadata and artefact list."""
        directory = self.path_for(plan_id)
        document = _read_json(directory / "plan.json", what=f"plan {plan_id}")
        meta = self._meta(directory)
        return {
            "plan_id": directory.name,
            "meta": meta,
            "artifacts": self.artifacts(plan_id),
            "plan": document,
            "totals": document.get("totals") or {},
            "constraints": meta.get("constraints") or document.get("limits") or {},
            "channels": [entry.get("channel") for entry in document.get("channels") or []],
            "verification": self.verification_summary(plan_id),
        }

    def path_for(self, plan_id: str) -> Path:
        directory = self.plans_dir / safe_name(plan_id, what="plan id")
        if not (directory / "plan.json").is_file():
            raise ApiError.not_found(f"plan {plan_id!r}", plan_id=plan_id)
        return directory

    def artifacts(self, plan_id: str) -> list[dict[str, Any]]:
        """Every file in a plan directory, with its ``kind``, digest and download name.

        The ``url`` carries ``?sha=<digest>`` and the ``download_name`` repeats it, so a link
        the console renders is self-describing: the browser's download bar, the cache key and
        the integrity check all say the same twelve hex characters.
        """
        directory = self.path_for(plan_id)
        kinds = dict(_kind_by_file())
        rows: list[dict[str, Any]] = []
        for path in sorted(p for p in directory.rglob("*") if p.is_file()):
            relative = path.relative_to(directory).as_posix()
            row = describe_file(directory, path)
            digest = file_sha256(path)
            row["sha256"] = digest
            row["digest"] = digest[:DIGEST_HEX]
            row["download_name"] = download_name(path, digest)
            row["url"] = f"/api/plans/{plan_id}/files/{relative}?sha={digest[:DIGEST_HEX]}"
            row["kind"] = kinds.get(relative)
            row["plan_id"] = plan_id
            if row["kind"] is not None:
                row["kind_url"] = (
                    f"/api/plans/{plan_id}/artifacts/{row['kind']}?sha={digest[:DIGEST_HEX]}"
                )
            if row["kind"] is None:
                for prefix, kind in (("peq/", "rew:"), ("plots/", "plot:")):
                    if relative.startswith(prefix):
                        row["kind"] = f"{kind}{path.stem.replace('.rew', '')}"
                        row["kind_url"] = (
                            f"/api/plans/{plan_id}/artifacts/{row['kind']}"
                            f"?sha={digest[:DIGEST_HEX]}"
                        )
            rows.append(row)
        return rows

    def artifact_path(self, plan_id: str, kind: str) -> Path:
        """Resolve an artefact *kind* (``report``, ``rew:SubFront``, ...) to a file."""
        directory = self.path_for(plan_id)
        key, _, extra = str(kind).partition(":")
        key = key.strip().lower()
        if key in PLAN_ARTIFACTS:
            path = directory / PLAN_ARTIFACTS[key]
        elif key in CHANNEL_ARTIFACTS:
            folder, pattern = CHANNEL_ARTIFACTS[key]
            channel = extra.strip() or self._only_channel(directory, key)
            path = directory / folder / pattern.format(channel=channel)
        else:
            raise ApiError.bad_request(
                f"unknown artefact kind {kind!r}",
                valid_kinds=sorted(PLAN_ARTIFACTS) + sorted(CHANNEL_ARTIFACTS) + ["plot:<channel>"],
            )
        if not path.is_file():
            raise ApiError.not_found(f"artefact {kind!r} in plan {plan_id}", kind=kind)
        return path

    def file_path(self, plan_id: str, relative: str) -> Path:
        directory = self.path_for(plan_id)
        path = resolve_inside(directory, relative)
        if not path.is_file():
            raise ApiError.not_found(f"file {relative!r} in plan {plan_id}")
        return path

    # -- verify --------------------------------------------------------------

    def verify(
        self,
        plan_id: str,
        body: VerifyRequest,
        *,
        runs_dir: Path | None = None,
        qc: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Compare a post-preset re-measurement with what the plan predicted.

        The re-measurement is read with **no filters fitted** (``max_filters_per_output = 0``):
        every engine that produces a *curve* still runs (merge, smoothing, the target the plan
        was fitted against) while the PEQ search is skipped, so the numbers are the same kind
        of number as the plan's - and the room is heard through whatever the device is doing,
        not through a second guess at it.

        Per channel that gives three curves and three RMS figures: ``rms_measured_db`` (pre-EQ,
        from the plan), ``rms_predicted_db`` (the plan's own post-EQ fit) and
        ``rms_measured_post_eq_db`` (this session), each against the same target.
        """
        directory = self.path_for(plan_id)
        document = _read_json(directory / "plan.json", what=f"plan {plan_id}")
        meta = self._meta(directory)
        session_id = body.session
        runs_dir = Path(runs_dir) if runs_dir is not None else self.runs_dir
        session_dir = resolve_inside(runs_dir, safe_name(session_id, what="session id"))
        if not (session_dir / "manifest.json").is_file():
            raise ApiError.not_found(
                f"session {session_id!r} to verify with", session_id=session_id
            )
        planned = {str(entry.get("channel")): entry for entry in document.get("channels") or []}
        wanted = body.channels or sorted(planned) or None
        band = body.smoothing or meta.get("smoothing") or _plan_smoothing(document)
        config = _verify_config(self.config, meta)
        post = plan_from_session(
            session_dir,
            config=config,
            smoothing=band,
            position=body.position,
            channels=wanted,
            with_multisub=False,
        )
        tolerance = float(body.tolerance_db or DEFAULT_VERIFY_TOLERANCE_DB)
        verdicts = {str(row.get("channel")): row for row in (qc or []) if row.get("channel")}
        rows: list[dict[str, Any]] = []
        for entry in post.channels:
            before = planned.get(entry.channel) or {}
            before_metrics = before.get("metrics") or {}
            after_metrics = entry.metrics or {}
            predicted = before_metrics.get("rms_after_db")
            measured_after = after_metrics.get("rms_before_db")
            delta = (
                None
                if predicted is None or measured_after is None
                else round(float(measured_after) - float(predicted), 3)
            )
            delivered = (
                None
                if before_metrics.get("rms_before_db") is None or measured_after is None
                else round(float(before_metrics["rms_before_db"]) - float(measured_after), 3)
            )
            verdict = _verdict(before_metrics, predicted, delta, tolerance)
            rows.append(
                {
                    "channel": entry.channel,
                    "output": entry.output,
                    "class": entry.channel_class,
                    "group": entry.group,
                    "n_filters": int(entry.n_filters or 0),
                    "rms_measured_db": _r(before_metrics.get("rms_before_db")),
                    "rms_predicted_db": _r(predicted),
                    "rms_measured_post_eq_db": _r(measured_after),
                    "delta_db": delta,
                    "delivered_db": delivered,
                    "max_measured_post_eq_db": _r(after_metrics.get("max_before_db")),
                    "verdict": verdict,
                    "verdict_kind": VERIFY_VERDICT_KINDS.get(verdict, ""),
                    "tolerance_db": tolerance,
                    "qc_verdict": (verdicts.get(entry.channel) or {}).get("verdict"),
                    "spl_post_eq_db": (verdicts.get(entry.channel) or {}).get("spl_db"),
                    "curves": {
                        "planned": _curve_view(before.get("curves") or {}),
                        "post_eq": _curve_view(entry.curves or {}),
                    },
                }
            )
        record: dict[str, Any] = {
            "verify_id": self._new_verify_id(directory, body.verify_id),
            "schema": VERIFICATION_SCHEMA,
            "plan_id": directory.name,
            "created_at": iso_now(),
            "session_id": session_id,
            "smoothing": post.target.get("smoothing"),
            "position": (post.to_json_dict().get("session") or {}).get("delay_position"),
            "channels": [row["channel"] for row in rows],
            "tolerance_db": tolerance,
            "summary": _verify_summary(rows),
            "rows": rows,
            "warnings": list(post.warnings),
            "notes": [
                "the post-EQ curves are read with no filters fitted: this is what the room "
                "measured with the preset loaded, not a second optimiser run",
                f"'as-planned' means within {tolerance:g} dB of the plan's own post-EQ RMS",
            ],
            "request": body.model_dump(exclude_none=True),
            "url": f"/api/plans/{directory.name}/verification",
        }
        with self._lock:
            history = self._verification_file(directory)
            rounds = ((history.get("verifications") or []) + [record])[-MAX_VERIFICATIONS:]
            history["plan_id"] = directory.name
            history["schema"] = VERIFICATION_SCHEMA
            history["verifications"] = rounds
            (directory / VERIFICATION_FILE).write_text(
                json.dumps(history, indent=2) + "\n", encoding="utf-8"
            )
            self._note_verification(directory, rounds)
        log_with_fields(
            log,
            "info",
            "plan verified",
            plan_id=directory.name,
            session_id=session_id,
            verdicts=record["summary"]["counts"],
        )
        return {**record, "artifacts": self.artifacts(directory.name)}

    def verification(self, plan_id: str) -> dict[str, Any]:
        """Every verification recorded for a plan, oldest first (404 when there is none)."""
        directory = self.path_for(plan_id)
        rounds = self._verification_file(directory).get("verifications") or []
        if not rounds:
            raise ApiError.not_found(
                f"verification of plan {plan_id} (no re-measurement recorded yet)",
                plan_id=plan_id,
            )
        return {
            "plan_id": directory.name,
            "schema": VERIFICATION_SCHEMA,
            "count": len(rounds),
            "verdicts": list(VERIFY_VERDICTS),
            "verifications": rounds,
            "latest": rounds[-1],
            "artifacts": self.artifacts(plan_id),
        }

    def verification_summary(self, plan_id: str) -> dict[str, Any] | None:
        """The last verification, trimmed to what a list row needs (``None`` when never)."""
        rounds = self._verification_file(self.path_for(plan_id)).get("verifications") or []
        if not rounds:
            return None
        latest = rounds[-1]
        return {
            "count": len(rounds),
            "verify_id": latest.get("verify_id"),
            "created_at": latest.get("created_at"),
            "session_id": latest.get("session_id"),
            "summary": latest.get("summary") or {},
            "url": f"/api/plans/{plan_id}/verification",
        }

    # -- internals ----------------------------------------------------------

    def _meta(self, directory: Path) -> dict[str, Any]:
        path = directory / PLAN_META
        if not path.is_file():
            return {}
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {}

    def _new_plan_id(self, requested: str | None) -> str:
        if requested:
            name = safe_name(requested, what="plan id")
            if (self.plans_dir / name).exists():
                raise ApiError.conflict(f"plan {name!r} already exists", plan_id=name)
            return name
        stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
        candidate = f"plan-{stamp}-{uuid.uuid4().hex[:3]}"
        while (self.plans_dir / candidate).exists():
            candidate = f"plan-{stamp}-{uuid.uuid4().hex[:3]}"
        return candidate

    def _only_channel(self, directory: Path, kind: str) -> str:
        """``.../artifacts/rew`` with no channel: fine for a one-channel plan, else ask."""
        folder = CHANNEL_ARTIFACTS[kind][0]
        files = sorted((directory / folder).glob("*")) if (directory / folder).is_dir() else []
        if len(files) == 1:
            return files[0].stem.replace(".rew", "")
        raise ApiError.bad_request(
            f"kind {kind!r} needs a channel: append ':<channel>', e.g. {kind}:L",
            channels=[path.stem.replace(".rew", "") for path in files],
        )

    def _config(self, body: OptimizeRequest) -> AppConfig:
        """The operator config with this request's constraint/target overrides."""
        return body.apply_to(self.config)

    def _verification_file(self, directory: Path) -> dict[str, Any]:
        path = directory / VERIFICATION_FILE
        if not path.is_file():
            return {"plan_id": directory.name, "schema": VERIFICATION_SCHEMA, "verifications": []}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {"plan_id": directory.name, "schema": VERIFICATION_SCHEMA, "verifications": []}
        if not isinstance(data, dict) or not isinstance(data.get("verifications"), list):
            return {"plan_id": directory.name, "schema": VERIFICATION_SCHEMA, "verifications": []}
        return data

    def _note_verification(self, directory: Path, rounds: list[dict[str, Any]]) -> None:
        """Keep ``meta.json``'s count in step, so ``GET /api/plans`` does not re-read history."""
        path = directory / PLAN_META
        if not path.is_file():
            return
        try:
            meta = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return
        if not isinstance(meta, dict):
            return
        latest = rounds[-1] if rounds else {}
        meta["verifications"] = len(rounds)
        meta["latest_verification"] = {
            key: latest.get(key)
            for key in ("verify_id", "created_at", "session_id", "summary", "tolerance_db")
        }
        path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")

    def _new_verify_id(self, directory: Path, requested: str | None) -> str:
        used = {
            str(row.get("verify_id"))
            for row in self._verification_file(directory).get("verifications") or []
        }
        if requested:
            name = safe_name(requested, what="verification id")
            if name in used:
                raise ApiError.conflict(f"verification {name!r} already exists", verify_id=name)
            return name
        stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
        candidate = f"verify-{stamp}-{uuid.uuid4().hex[:3]}"
        while candidate in used:
            candidate = f"verify-{stamp}-{uuid.uuid4().hex[:3]}"
        return candidate

    def _template(self, body: OptimizeRequest, out: Path) -> Path | None:
        """Where the Flex HT template comes from: inline text (stored next to the plan) or a path."""
        if body.template_xml:
            path = out / "template-source.xml"
            path.write_text(body.template_xml, encoding="utf-8")
            return path
        if body.template:
            path = Path(body.template)
            if not path.is_file():
                raise ApiError.not_found(
                    f"template preset {body.template!r}", template=body.template
                )
            return path
        return None


def _kind_by_file() -> dict[str, str]:
    """``{filename: kind}`` for the fixed-name artefacts (``plan.json`` -> ``plan``)."""
    out: dict[str, str] = {}
    for kind, name in PLAN_ARTIFACTS.items():
        out.setdefault(name, kind)
    out[PLAN_META] = "meta"
    return out


def _read_json(path: Path, *, what: str) -> dict[str, Any]:
    if not path.is_file():
        raise ApiError.not_found(what)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ApiError(500, "invalid_json", f"{what} is not valid JSON: {exc}") from exc


def _mtime(directory: Path) -> str:
    return datetime.fromtimestamp(directory.stat().st_mtime, tz=UTC).isoformat(timespec="seconds")


# ---- verification helpers -----------------------------------------------------


def _r(value: Any) -> float | None:
    """Round for publication (``None`` stays ``None`` - a missing number is not a zero)."""
    return None if value is None else round(float(value), 3)


def _plan_smoothing(document: dict[str, Any]) -> str | None:
    """The band a stored plan was fitted on (read from the document, not from the request)."""
    for key in ("target", "session"):
        band = (document.get(key) or {}).get("smoothing")
        if band:
            return str(band)
    for entry in document.get("channels") or []:
        band = (entry.get("target") or {}).get("smoothing")
        if band:
            return str(band)
    return None


def _verify_config(config: AppConfig, meta: dict[str, Any]) -> AppConfig:
    """The config a verification is read under: the plan's target, and **no filters**.

    Zeroing ``max_filters_per_output`` is not a trick to make it fast (though it is fast): a
    filter search designed on top of a room that already has the EQ applied would describe the
    room twice.  The zero-filter pass produces exactly the curves and deviation metrics the
    plan publishes, which is what makes the two comparable.
    """
    target = (meta.get("request") or {}).get("target")
    if target:
        path = Path(str(target))
        update = {"kind": "file", "path": str(path)} if path.is_file() else {"kind": str(target)}
        config = config.model_copy(update={"target": config.target.model_copy(update=update)})
    limits = config.optimizer.model_copy(update={"max_filters_per_output": 0})
    return config.model_copy(update={"optimizer": limits})


def _curve_view(curves: dict[str, Any]) -> dict[str, Any]:
    """A channel's ``curves`` block as plain lists (the same keys the plan document uses)."""
    return {
        str(key): [float(v) for v in value] if isinstance(value, list | tuple) else value
        for key, value in curves.items()
    }


def _verdict(
    before_metrics: dict[str, Any], predicted: float | None, delta: float | None, tolerance: float
) -> str:
    """One channel's verdict: did the EQ deliver what the plan said it would?

    ``no-fit`` is a channel the plan never equalised (a sub pair leg that shares its filters,
    a channel the null rule refused), so there is no promise to check.
    """
    if predicted is None or delta is None:
        return "no-fit" if not before_metrics else "unverified"
    if abs(delta) <= tolerance:
        return "as-planned"
    return "better" if delta < 0 else "worse"


#: Worst-first, so a plan with one "worse" channel never reads as green.
_VERDICT_RANK = ("worse", "unverified", "no-fit", "as-planned", "better")


def _verify_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """The one-line answer the console puts next to the plan's name."""
    counts = dict.fromkeys(VERIFY_VERDICTS, 0)
    deltas: list[float] = []
    for row in rows:
        verdict = str(row.get("verdict") or "unverified")
        counts[verdict] = counts.get(verdict, 0) + 1
        if row.get("delta_db") is not None:
            deltas.append(float(row["delta_db"]))
    overall = "unverified"
    for verdict in _VERDICT_RANK:
        if counts.get(verdict):
            overall = verdict
            break
    return {
        "channels": len(rows),
        "counts": counts,
        "verdict": overall,
        "verdict_kind": VERIFY_VERDICT_KINDS.get(overall, ""),
        "worst_delta_db": max(deltas, key=abs) if deltas else None,
        "mean_delta_db": round(sum(deltas) / len(deltas), 3) if deltas else None,
    }


# ---------------------------------------------------------------------------------
# routes
# ---------------------------------------------------------------------------------


@router.post("/api/optimize", status_code=201, summary="plan a measured session")
def optimize(body: OptimizeRequest, request: Request) -> dict[str, Any]:
    """Fit PEQs, delays, trims and crossovers for one session and write its artefacts.

    Runs in a worker thread (FastAPI dispatches ``def`` endpoints there), so a fit that
    takes seconds does not block the event loop, and a refusal - an unknown channel, a
    plan whose preset would clip - comes back as the error envelope.
    """
    hub = get_hub(request)
    store: PlanStore = get_plans(request)
    if body.template_preset and not body.template:
        body = _with_stored_template(body, request)
    if body.target:
        body = _with_stored_target(body, request)
    return store.optimize(body, runs_dir=hub.runs_dir)


#: The `[target] kind` words the config understands (``config.TargetKind``).
TARGET_KIND_WORDS = ("flat", "harman", "points", "file")


def _with_stored_target(body: OptimizeRequest, request: Request) -> OptimizeRequest:
    """Resolve ``target`` against the stored target curves, or leave a known word alone.

    ``target`` has always been able to name a curve *file*; this makes it able to name a curve
    that was uploaded to the store (`GET /api/history/target`), which is how "fit it to the
    curve I measured the room with last month" is said without a path. Anything that is neither
    a config word, a readable file nor a stored id is refused here rather than reaching
    :meth:`TargetConfig.base_points`, which falls through to the Harman table for an unknown
    kind - and a plan fitted to a curve nobody asked for is a silent wrong answer.
    """
    from .history import get_history

    text = str(body.target or "").strip()
    if not text or text.lower() in TARGET_KIND_WORDS or Path(text).is_file():
        return body
    store = get_history(request)
    try:
        entry = store.entry("target", text, resync=True)
    except HistoryError as exc:
        raise ApiError.not_found(
            f"target {text!r}: not a stored curve, a config word"
            f" ({', '.join(TARGET_KIND_WORDS)}) or a readable file",
            target=text,
            stored=[row.id for row in store.targets.rows()],
        ) from exc
    return body.model_copy(update={"target": str(Path(entry.path))})


def _with_stored_template(body: OptimizeRequest, request: Request) -> OptimizeRequest:
    """Point ``template`` at a stored preset version's file (the preset store is a file store).

    ``PlanStore`` already reads ``template`` as a path, so the store is resolved here rather
    than given a second code path: the preset *is* a file, and the plan keeps the provenance
    of which version of it it was fitted onto (both the name in the request and the copy the
    plan writes beside itself).
    """
    from .history import get_history

    store = get_history(request)
    name = str(body.template_preset or "")
    try:
        path = store.presets.path_for(name, body.template_version)
    except (HistoryError, ValueError) as exc:
        known = (
            [item["version"] for item in store.presets.versions(name)]
            if store.presets.has(name)
            else []
        )
        raise ApiError.not_found(
            f"stored preset {name!r}"
            + (f" version {body.template_version}" if body.template_version else ""),
            preset=name,
            versions=known,
        ) from exc
    return body.model_copy(update={"template": str(path)})


@router.get("/api/plans", summary="list plans")
def list_plans(request: Request) -> dict[str, Any]:
    store: PlanStore = get_plans(request)
    rows = store.rows()
    return {"count": len(rows), "plans": rows}


@router.get("/api/plans/{plan_id}", summary="one plan (the plan.json document)")
def get_plan(plan_id: str, request: Request) -> dict[str, Any]:
    store: PlanStore = get_plans(request)
    return store.get(plan_id)


@router.get("/api/plans/{plan_id}/artifacts", summary="list a plan's artefacts")
def plan_artifacts(plan_id: str, request: Request) -> dict[str, Any]:
    store: PlanStore = get_plans(request)
    rows = store.artifacts(plan_id)
    return {
        "plan_id": plan_id,
        "count": len(rows),
        "artifacts": rows,
        "kinds": sorted(PLAN_ARTIFACTS) + sorted(CHANNEL_ARTIFACTS),
    }


@router.get(
    "/api/plans/{plan_id}/artifacts/{kind}",
    summary="download an artefact by kind (content-addressed filename)",
)
def plan_artifact(
    plan_id: str,
    kind: str,
    request: Request,
    sha: str | None = Query(None, description=SHA_QUERY_HELP),
) -> FileResponse:
    store: PlanStore = get_plans(request)
    path = store.artifact_path(plan_id, kind)
    digest = check_digest(path, sha)
    return FileResponse(
        path, media_type=media_type(path), headers=download_headers(path, digest=digest)
    )


@router.get(
    "/api/plans/{plan_id}/files/{path:path}",
    summary="download an artefact by path (content-addressed filename)",
)
def plan_file(
    plan_id: str,
    path: str,
    request: Request,
    sha: str | None = Query(None, description=SHA_QUERY_HELP),
) -> FileResponse:
    store: PlanStore = get_plans(request)
    resolved = store.file_path(plan_id, path)
    digest = check_digest(resolved, sha)
    return FileResponse(
        resolved, media_type=media_type(resolved), headers=download_headers(resolved, digest=digest)
    )


@router.post(
    "/api/plans/{plan_id}/verify",
    status_code=201,
    summary="compare a post-preset re-measurement with the plan",
)
def verify_plan(plan_id: str, body: VerifyRequest, request: Request) -> dict[str, Any]:
    """Read one re-measurement back against the plan it came from.

    The operator's flow is: flash the preset, re-measure the same seats, POST the new session
    here.  Each channel comes back with *measured / predicted / measured-post-EQ* curves and
    the RMS each one has against the target, so "the EQ did what it promised" is a number, not
    a feeling.  The record is stored in the plan directory as ``verification.json``, so the
    evidence outlives the browser tab.
    """
    hub = get_hub(request)
    store: PlanStore = get_plans(request)
    qc: list[dict[str, Any]] = []
    # The QC rows make the answer more useful (a clipped verification is a weak one); they
    # never make it fail - the re-measurement is what is being checked, not this server's
    # memory of how the sweeps went.
    with contextlib.suppress(Exception):
        qc = hub.qc(body.session)
    return store.verify(plan_id, body, runs_dir=hub.runs_dir, qc=qc)


@router.get(
    "/api/plans/{plan_id}/verification",
    summary="every verification recorded for a plan (newest last)",
)
def plan_verification(plan_id: str, request: Request) -> dict[str, Any]:
    store: PlanStore = get_plans(request)
    return store.verification(plan_id)


__all__ = [
    "CHANNEL_ARTIFACTS",
    "DEFAULT_VERIFY_TOLERANCE_DB",
    "MAX_VERIFICATIONS",
    "PLAN_ARTIFACTS",
    "PLAN_META",
    "VERIFICATION_FILE",
    "VERIFICATION_SCHEMA",
    "VERIFY_VERDICTS",
    "VERIFY_VERDICT_KINDS",
    "OptimizeRequest",
    "PlanStore",
    "VerifyRequest",
    "router",
]
