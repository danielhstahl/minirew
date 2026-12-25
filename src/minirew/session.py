"""Measurement session: per-channel scheduling, retries, resume and the run store.

``minirew measure`` is this module.  A :class:`MeasurementSession` turns a
:class:`~minirew.rig.Rig` into a list of jobs (output x mic position), runs them
one at a time (the audio path is half-duplex by nature: only one output is driven
while everything else is silent), and writes each result into a run directory that
doubles as the resume journal:

::

    runs/<run-id>/
        manifest.json            rig + backend + options the run was started with
        state.json               per-job status/retries/warnings (rewritten atomically)
        L@mlp/ir.npz             impulse response samples
        L@mlp/fr.csv             raw transfer function (freq, mag, phase, group delay)
        L@mlp/fr_1-6.csv         one file per requested smoothing
        L@mlp/meta.json          levels, clip report, provenance
        summary.json / summary.csv

Re-running with ``--resume <run-id>`` skips jobs already marked ``done`` and retries
the rest, which matters because a 7-output x 4-position sweep takes minutes and the
fifth one can fail for a real-world reason (cable bumped, sub muted at the amp).
A clipped capture is retried automatically at a lower level - the epic's
"clipped-check impulse response" is enforced here, not left to the operator.
"""

from __future__ import annotations

import csv
import json
import traceback
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from .audio_io import AudioBackend, Capture
from .calibration import SPLCalibration, load_calibration
from .errors import CaptureError, ClippedCaptureError, ConfigError, MeasurementFailed, MinirewError
from .fake import backend_for
from .impulse import (
    ImpulseOptions,
    ImpulseResponse,
    impulse_quality_warnings,
    measure_impulse_response,
)
from .rig import ChannelSpec, MicPosition, Rig
from .signals import SweepSpec, describe_sweep, make_log_sweep, place_in_channels, sweep_start_index
from .spl import SPLReading, measure_spl, noise_floor_dbfs
from .transfer import TransferFunction, ir_to_transfer, normalize_smoothing, read_response_txt
from .util import Duration, format_table, iso_now, slug, unique, write_json

JOB_STATUSES = ("pending", "running", "done", "failed", "skipped")
ProgressFn = Callable[..., None]


# ---------------------------------------------------------------------------------
# Jobs and results
# ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class Job:
    """One output measured from one microphone position."""

    channel: str
    position: str

    @property
    def id(self) -> str:
        return f"{self.channel}@{self.position}"

    @property
    def dirname(self) -> str:
        return slug(self.id)

    @classmethod
    def from_id(cls, text: str) -> Job:
        channel, _, position = text.partition("@")
        return cls(channel=channel, position=position or "mlp")


@dataclass
class JobState:
    """Journal entry for a job (this is what ``--resume`` reads)."""

    id: str
    channel: str
    position: str
    status: str = "pending"
    attempts: int = 0
    error: str | None = None
    warnings: list[str] = field(default_factory=list)
    play_level_dbfs: float | None = None
    kind: str = ""
    group: str = ""
    output: int | None = None
    updated_at: str | None = None
    artifacts: list[str] = field(default_factory=list)

    @property
    def finished(self) -> bool:
        return self.status in ("done", "skipped")

    def to_json_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_json_dict(cls, data: dict[str, Any]) -> JobState:
        known = set(cls.__dataclass_fields__)
        return cls(**{k: v for k, v in data.items() if k in known})


@dataclass
class Measurement:
    """Everything one job produced."""

    channel: str
    position: str
    samplerate: int
    ir: ImpulseResponse
    transfer: TransferFunction
    smoothed: dict[str, TransferFunction]
    spl: SPLReading
    play_level_dbfs: float
    kind: str = ""
    group: str = ""
    sweep: str = ""
    clip_retries: int = 0
    warnings: list[str] = field(default_factory=list)
    capture: dict[str, Any] = field(default_factory=dict)
    started_at: str = ""
    duration_s: float = 0.0

    @property
    def job(self) -> Job:
        return Job(self.channel, self.position)

    @property
    def clipped(self) -> bool:
        return bool(self.ir.clip and self.ir.clip.clipped)

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "channel": self.channel,
            "position": self.position,
            "samplerate": self.samplerate,
            "play_level_dbfs": self.play_level_dbfs,
            "kind": self.kind,
            "group": self.group,
            "sweep": self.sweep,
            "clip_retries": self.clip_retries,
            "clipped": self.clipped,
            "warnings": self.warnings,
            "spl": self.spl.to_json_dict(),
            "impulse": self.ir.to_json_dict(),
            "transfer": self.transfer.summary(),
            "smoothings": sorted(self.smoothed),
            "capture": self.capture,
            "started_at": self.started_at,
            "duration_s": round(self.duration_s, 3),
        }

    def table_row(self) -> list[str]:
        snr = self.ir.snr_db
        error = None if self.spl.target_db is None else self.spl.error_db
        return [
            self.channel,
            self.group or "-",
            self.position,
            f"{self.spl.spl_db:.1f}",
            "-" if self.spl.target_db is None else f"{self.spl.target_db:.1f}",
            "-" if error is None else f"{error:+.1f}",
            f"{self.ir.peak_dbfs:.1f}",
            f"{self.ir.arrival_ms:+.3f}",
            "-" if snr is None else f"{snr:.1f}",
            "clip" if self.clipped else "",
            "retry" if self.ir.clip and not self.clipped and self.clip_retries else "",
            "; ".join(self.warnings),
        ]


@dataclass
class RunReport:
    """Outcome of a whole session run."""

    run_id: str
    root: Path
    jobs: list[JobState]
    measurements: list[Measurement] = field(default_factory=list)
    duration_s: float = 0.0
    backend: str = ""
    warnings: list[str] = field(default_factory=list)
    deferred: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(job.status in ("done", "skipped") for job in self.jobs)

    @property
    def counts(self) -> dict[str, int]:
        out = dict.fromkeys(JOB_STATUSES, 0)
        for job in self.jobs:
            out[job.status] = out.get(job.status, 0) + 1
        return out

    @property
    def failed(self) -> list[JobState]:
        return [job for job in self.jobs if job.status == "failed"]

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "root": str(self.root),
            "backend": self.backend,
            "duration_s": round(self.duration_s, 3),
            "counts": self.counts,
            "warnings": self.warnings,
            "deferred": self.deferred,
            "jobs": [job.to_json_dict() for job in self.jobs],
            "measurements": [m.to_json_dict() for m in self.measurements],
        }

    def table(self) -> str:
        rows = [m.table_row() for m in self.measurements]
        for job in self.failed:
            rows.append(
                [
                    job.channel,
                    job.group or "-",
                    job.position,
                    "",
                    "",
                    "",
                    "",
                    "",
                    "",
                    "",
                    "",
                    f"FAILED: {job.error}",
                ]
            )
        return format_table(
            [
                "channel",
                "group",
                "position",
                "spl",
                "target",
                "err dB",
                "peak",
                "arrival ms",
                "snr",
                "clip",
                "retry",
                "notes",
            ],
            rows,
            align="<<<>>>>>>^^<",
        )

    def summary(self) -> str:
        counts = ", ".join(f"{k}={v}" for k, v in self.counts.items() if v)
        out = f"run {self.run_id}: {counts} in {self.duration_s:.1f}s via {self.backend}"
        if self.deferred:
            out += f" ({len(self.deferred)} deferred: {', '.join(self.deferred)})"
        return out


# ---------------------------------------------------------------------------------
# Run store
# ---------------------------------------------------------------------------------


class MeasurementStore:
    """Run directory layout: artifacts on disk plus the resume journal."""

    MANIFEST = "manifest.json"
    STATE = "state.json"

    def __init__(self, root: str | Path, run_id: str):
        self.root = Path(root)
        self.run_id = run_id
        self.path = self.root / slug(run_id)

    # -- lifecycle ----------------------------------------------------------

    @classmethod
    def create(
        cls, root: str | Path, run_id: str, manifest: dict[str, Any], *, exist_ok: bool = True
    ) -> MeasurementStore:
        store = cls(root, run_id)
        if store.path.exists() and not exist_ok:
            raise ConfigError(
                f"run {run_id} already exists at {store.path} (use resume to continue it)"
            )
        store.path.mkdir(parents=True, exist_ok=True)
        if not store.manifest_path.exists():
            write_json(store.manifest_path, manifest)
        return store

    @classmethod
    def open(cls, root: str | Path, run_id: str, *, create: bool = False) -> MeasurementStore:
        """Open an existing run, or create it when ``create`` is set."""
        store = cls(root, run_id)
        if not store.path.is_dir():
            if create:
                store.path.mkdir(parents=True, exist_ok=True)
                return store
            raise ConfigError(f"no run directory {store.path} to resume")
        return store

    @property
    def manifest_path(self) -> Path:
        return self.path / self.MANIFEST

    @property
    def state_path(self) -> Path:
        return self.path / self.STATE

    def manifest(self) -> dict[str, Any]:
        if not self.manifest_path.is_file():
            return {}
        return json.loads(self.manifest_path.read_text(encoding="utf-8"))

    # -- state --------------------------------------------------------------

    def load_state(self) -> dict[str, JobState]:
        if not self.state_path.is_file():
            return {}
        data = json.loads(self.state_path.read_text(encoding="utf-8"))
        return {
            key: JobState.from_json_dict(value) for key, value in (data.get("jobs") or {}).items()
        }

    def save_state(
        self, states: Mapping[str, JobState], *, extra: dict[str, Any] | None = None
    ) -> None:
        payload: dict[str, Any] = {
            "updated_at": iso_now(),
            "jobs": {k: v.to_json_dict() for k, v in states.items()},
        }
        payload.update(extra or {})
        write_json(self.state_path, payload)

    # -- artifacts ----------------------------------------------------------

    def measurement_dir(self, job: Job) -> Path:
        path = self.path / job.dirname
        path.mkdir(parents=True, exist_ok=True)
        return path

    def save_measurement(self, measurement: Measurement) -> list[str]:
        directory = self.measurement_dir(measurement.job)
        np.savez_compressed(directory / "ir.npz", h=np.asarray(measurement.ir.h, dtype=float))
        measurement.transfer.write_csv(directory / "fr.csv")
        names = ["ir.npz", "fr.csv"]
        for label, tf in measurement.smoothed.items():
            name = f"fr_{label.replace('/', '-')}.csv"
            tf.write_csv(directory / name)
            names.append(name)
        payload = measurement.to_json_dict()
        write_json(directory / "meta.json", payload)
        names.append("meta.json")
        return names

    def load_measurement(self, job: Job) -> Measurement:
        directory = self.path / job.dirname
        meta_path = directory / "meta.json"
        if not meta_path.is_file():
            raise ConfigError(f"no measurement for {job.id} in {self.path}")
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        with np.load(directory / "ir.npz") as blob:
            h = np.asarray(blob["h"], dtype=float)
        impulse_meta = meta.get("impulse") or {}
        # flight_samples is what makes a stored IR re-timable: the analysis window was cut
        # *around* the arrival, so the arrival's real time lives only in the metadata - and
        # ``minirew delays`` has to read it back (MeasuredIR.from_impulse) to align
        # channels against each other instead of against their own windows.
        flight = impulse_meta.get("flight_samples")
        ir = ImpulseResponse(
            h=h,
            samplerate=int(meta["samplerate"]),
            arrival_sample=float(impulse_meta.get("arrival_ms", 0.0)) * meta["samplerate"] / 1000.0,
            onset_sample=float(impulse_meta.get("onset_ms", 0.0)) * meta["samplerate"] / 1000.0,
            peak_sample=int(impulse_meta.get("peak_sample", 0)),
            lag_samples=float(impulse_meta.get("lag_samples", 0.0)),
            flight_samples=None if flight is None else float(flight),
            alignment=str(impulse_meta.get("alignment", "self")),
            noise_floor_dbfs=impulse_meta.get("noise_floor_dbfs"),
            snr_db=impulse_meta.get("snr_db"),
            meta=dict(impulse_meta.get("meta") or {}),
        )
        transfer = read_response_txt(directory / "fr.csv", columns="phase")
        smoothed: dict[str, TransferFunction] = {}
        for label in meta.get("smoothings") or []:
            candidate = directory / f"fr_{label.replace('/', '-')}.csv"
            if candidate.is_file():
                smoothed[label] = read_response_txt(candidate, columns="phase")
        spl_meta = meta.get("spl") or {}
        spl = SPLReading(
            spl_db=float(spl_meta.get("spl_db", 0.0)),
            leq_dbfs=float(spl_meta.get("leq_dbfs", -200.0)),
            peak_dbfs=float(spl_meta.get("peak_dbfs", -200.0)),
            weighting=str(spl_meta.get("weighting", "z")),
            time_weight=str(spl_meta.get("time_weight", "slow")),
            noise_floor_dbfs=spl_meta.get("noise_floor_dbfs"),
            channel=meta["channel"],
            position=meta["position"],
            play_level_dbfs=spl_meta.get("play_level_dbfs"),
            target_db=spl_meta.get("target_db"),
        )
        return Measurement(
            channel=str(meta["channel"]),
            position=str(meta["position"]),
            samplerate=int(meta["samplerate"]),
            ir=ir,
            transfer=transfer,
            smoothed=smoothed,
            spl=spl,
            play_level_dbfs=float(meta.get("play_level_dbfs", -20.0)),
            kind=str(meta.get("kind", "")),
            group=str(meta.get("group", "")),
            sweep=str(meta.get("sweep", "")),
            clip_retries=int(meta.get("clip_retries", 0)),
            warnings=list(meta.get("warnings") or []),
            capture=dict(meta.get("capture") or {}),
            started_at=str(meta.get("started_at", "")),
            duration_s=float(meta.get("duration_s", 0.0)),
        )

    def write_summary(self, report: RunReport) -> dict[str, Path]:
        write_json(self.path / "summary.json", report.to_json_dict())
        rows_path = self.path / "summary.csv"
        with open(rows_path, "w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            writer.writerow(
                [
                    "channel",
                    "position",
                    "spl_db",
                    "peak_dbfs",
                    "arrival_ms",
                    "snr_db",
                    "clipped",
                    "clip_retries",
                    "warnings",
                ]
            )
            for measurement in report.measurements:
                writer.writerow(
                    [
                        measurement.channel,
                        measurement.position,
                        f"{measurement.spl.spl_db:.2f}",
                        f"{measurement.ir.peak_dbfs:.2f}",
                        f"{measurement.ir.arrival_ms:.4f}",
                        "" if measurement.ir.snr_db is None else f"{measurement.ir.snr_db:.2f}",
                        int(measurement.clipped),
                        measurement.clip_retries,
                        "; ".join(measurement.warnings),
                    ]
                )
        return {"summary.json": self.path / "summary.json", "summary.csv": rows_path}


# ---------------------------------------------------------------------------------
# Session
# ---------------------------------------------------------------------------------


class MeasurementSession:
    """Drive one rig through a backend, one (output, position) job at a time."""

    def __init__(
        self,
        rig: Rig,
        backend: AudioBackend | str = "fake",
        *,
        root: str | Path = "runs",
        run_id: str | None = None,
        resume: bool = False,
        channels: Sequence[str] | None = None,
        positions: Sequence[str] | None = None,
        level_dbfs: float | None = None,
        tail_s: float | None = None,
        spl_calibration: SPLCalibration | None = None,
        progress: ProgressFn | None = None,
        check_clip: bool = True,
        min_snr_db: float | None = None,
        verbose: bool = False,
    ):
        self.rig = rig
        # ``"fake"`` never means an empty FakeBackend: CI gets a world built from the rig,
        # so ``minirew measure --backend fake`` measures something realistic.
        self.backend: AudioBackend = backend_for(backend, rig)
        #: Name recorded in the manifest (concrete class name for an injected backend).
        self.backend_name = getattr(self.backend, "name", str(backend))
        self.root = Path(root)
        self.run_id = run_id or self._new_run_id()
        self.resume = resume
        self.channels = rig.select_channels(channels)
        self.positions = rig.select_positions(positions)
        self.level_override = level_dbfs
        self.tail_s = tail_s
        self.progress = progress or (lambda *a, **k: None)
        self.check_clip = check_clip
        self.min_snr_db = rig.min_snr_db if min_snr_db is None else min_snr_db
        self.verbose = bool(verbose)
        self.spl_calibration = spl_calibration or self._default_spl_calibration()
        manifest = {
            "run_id": self.run_id,
            "created_at": iso_now(),
            "backend": self.backend_name,
            "rig": self.rig.to_json_dict(),
            "requested_channels": [c.name for c in self.channels],
            "requested_positions": [p.name for p in self.positions],
            "level_dbfs_override": self.level_override,
            "tail_s": self.tail_s,
            "spl_calibration": self.spl_calibration.to_json_dict(),
        }
        self.store = MeasurementStore.open(self.root, self.run_id, create=True)
        if resume and self.store.manifest_path.exists():
            # A resumed run keeps its original creation time.
            manifest["created_at"] = self.store.manifest().get("created_at", manifest["created_at"])
        write_json(self.store.manifest_path, manifest)
        self._states: dict[str, JobState] = {}

    # -- planning -----------------------------------------------------------

    def _new_run_id(self) -> str:
        return (
            "run-"
            + iso_now().replace("-", "").replace(":", "").replace("T", "-").replace("+", "Z")[:15]
        )

    def _default_spl_calibration(self) -> SPLCalibration:
        mic = None
        if self.rig.calibration_file:
            mic = load_calibration(self.rig.calibration_file)
        backend_name = getattr(self.backend, "name", "")
        if str(backend_name).lower() == "fake":
            return SPLCalibration.for_backend("fake", mic=mic)
        return SPLCalibration.from_mic_model(self.rig.mic_model, mic=mic)

    def plan(self) -> list[Job]:
        """Job list in a stable order: positions outer, channels inner.

        Channel order follows the rig file, which is also the physical output order,
        so an operator watching/hearing the run can follow along.
        """
        return [
            Job(channel.name, position.name)
            for position in self.positions
            for channel in self.channels
        ]

    def state_for(self, job: Job) -> JobState:
        return self._states.setdefault(
            job.id, JobState(id=job.id, channel=job.channel, position=job.position)
        )

    def sweep_for(self, channel: ChannelSpec) -> SweepSpec:
        spec = self.rig.sweep_for(channel)
        if self.level_override is not None:
            spec = spec.with_level(float(self.level_override))
        return spec

    # -- one job ------------------------------------------------------------

    def measure_channel(
        self, channel: ChannelSpec, position: MicPosition, *, level_dbfs: float | None = None
    ) -> Measurement:
        """Play a sweep out of ``channel`` and turn the capture into a Measurement.

        A clipped capture is not a measurement: the sweep is replayed ``rig.max_clip_retries``
        times, each pass ``rig.clip_retry_step_db`` (6 dB by default) quieter, and
        ``Measurement.clip_retries`` counts those replays.
        """
        sr = self.rig.samplerate
        spec = self.sweep_for(channel)
        if level_dbfs is not None:
            spec = spec.with_level(level_dbfs)
        sweep = make_log_sweep(spec, sr)
        lead = sweep_start_index(spec, sr)
        n_outputs = self.rig.output_channel_count()
        others: dict[int, np.ndarray] = {}
        if self.rig.alignment == "reference" and self.rig.reference_output is not None:
            others[self.rig.reference_output - 1] = sweep
        playback = place_in_channels(sweep, n_outputs, channel.output_index, others=others)

        tail_s = self.tail_s
        if tail_s is None:
            tail_s = max(self.rig.ir_length_s + 0.05, spec.trailing_silence_s)

        options = ImpulseOptions(
            alignment=self.rig.alignment,
            ir_length_s=self.rig.ir_length_s,
            pre_roll_s=self.rig.ir_pre_roll_s,
            threshold_db=self.rig.arrival_threshold_db,
            band_hz=(spec.low_hz, min(spec.high_hz, sr / 2.0 * 0.98)),
            check_clip=self.check_clip,
            window_flat_s=self.rig.window_flat_s,
            window_taper_s=self.rig.window_taper_s,
        )
        # Noise floor from the digital lead-in of the played sweep: the capture
        # cannot contain sweep energy before the sweep starts, so this is a clean
        # (and free) ambient measurement.
        noise_samples = min(int(self.rig.noise_floor_s * sr), lead)

        capture: Capture | None = None
        ir: ImpulseResponse | None = None
        warnings: list[str] = []
        retries = 0
        attempts = max(1, int(self.rig.max_clip_retries) + 1)
        for attempt in range(attempts):
            capture = self.backend.play_capture(
                playback,
                samplerate=sr,
                output=self.rig.output_device,
                input=self.rig.input_device,
                input_channels=self.rig.input_channels,
                tail_s=tail_s,
                context={"position": position.name, "channel": channel.name},
            )
            mic = capture.capsule(self.rig.mic_capsule)
            reference = None
            if self.rig.alignment == "reference" and self.rig.reference_input_channel is not None:
                # reference_input_channel is a 1-based capture channel number.
                reference = capture.channel(int(self.rig.reference_input_channel) - 1)
            try:
                ir = measure_impulse_response(
                    mic,
                    sweep,
                    sr,
                    reference=reference,
                    options=options,
                    sweep_start=lead,
                    noise_floor_samples=noise_samples,
                    meta={
                        "channel": channel.name,
                        "position": position.name,
                        "kind": channel.kind,
                        "sweep": describe_sweep(spec, sr),
                        "input_latency_correction_s": self.rig.input_latency_correction_s,
                    },
                )
            except ClippedCaptureError as exc:
                retries = attempt + 1
                if attempt + 1 >= attempts:
                    raise
                spec = spec.lowered(self.rig.clip_retry_step_db)
                sweep = make_log_sweep(spec, sr)
                lead = sweep_start_index(spec, sr)
                playback = place_in_channels(sweep, n_outputs, channel.output_index, others=others)
                warnings.append(
                    f"clipped at {spec.level_dbfs + self.rig.clip_retry_step_db:.1f} dBFS, "
                    f"replayed at {spec.level_dbfs:.1f} dBFS ({exc})"
                )
                continue
            break
        assert capture is not None and ir is not None

        if self.rig.input_latency_correction_s:
            correction = self.rig.input_latency_correction_s * sr
            ir = ir.delayed(-correction)
            ir.meta["latency_corrected_samples"] = -correction

        warnings.extend(impulse_quality_warnings(ir, min_snr_db=self.min_snr_db))

        transfer = ir_to_transfer(
            ir.h,
            sr,
            meta={"channel": channel.name, "position": position.name, "smoothing": None},
        )
        smoothed: dict[str, TransferFunction] = {}
        for label in self.rig.smoothing:
            fraction = normalize_smoothing(label)
            if fraction is None:
                continue
            smoothed[f"1/{fraction}"] = transfer.smoothed(fraction)

        # Like for like: the floor has to go through the same weighting network as the
        # reading, or a sub sweep measured with C-weighting looks like it is in the noise.
        floor_samples = min(noise_samples, capture.samples)
        noise_floor = (
            noise_floor_dbfs(mic[:floor_samples], sr, weighting=self.rig.spl_weighting)
            if floor_samples > 32
            else None
        )
        spl = measure_spl(
            mic,
            sr,
            self.spl_calibration,
            weighting=self.rig.spl_weighting,
            time_weight=self.rig.spl_time_weight,
            noise_floor_dbfs=noise_floor,
            channel=channel.name,
            position=position.name,
            play_level_dbfs=spec.level_dbfs,
            target_db=channel.spl_target_db,
        )
        if not spl.reliable:
            warnings.append(f"SPL reading only {spl.snr_db:.1f} dB above the noise floor")

        return Measurement(
            channel=channel.name,
            position=position.name,
            samplerate=sr,
            ir=ir,
            transfer=transfer,
            smoothed=smoothed,
            spl=spl,
            play_level_dbfs=spec.level_dbfs,
            kind=channel.kind,
            group=channel.group,
            sweep=describe_sweep(spec, sr),
            clip_retries=retries,
            warnings=unique(warnings),
            capture=capture.to_json_dict(),
            started_at=iso_now(),
        )

    # -- the whole run ------------------------------------------------------

    def run(self) -> RunReport:
        timer = Duration.start()
        jobs = self.plan()
        existing = self.store.load_state() if self.resume else {}
        self._states = {
            job.id: existing.get(
                job.id, JobState(id=job.id, channel=job.channel, position=job.position)
            )
            for job in jobs
        }
        for job in jobs:  # keep the journal's order aligned with the plan
            self._states.setdefault(
                job.id, JobState(id=job.id, channel=job.channel, position=job.position)
            )
        self.store.save_state(self._states)

        measurements: list[Measurement] = []
        global_warnings: list[str] = []
        deferred: list[str] = []
        for job in jobs:
            state = self._states[job.id]
            channel = self.rig.channel(job.channel)
            state.kind, state.group, state.output = channel.kind, channel.group, channel.output
            if state.status == "done" and self.resume:
                try:
                    measurements.append(self.store.load_measurement(job))
                    self.progress("skipped", job=job.id, reason="already done")
                    continue
                except MinirewError as exc:
                    global_warnings.append(
                        f"{job.id}: stored result unreadable ({exc}); measuring again"
                    )
            state.status = "running"
            state.attempts += 1
            state.updated_at = iso_now()
            self.store.save_state(self._states)
            self.progress("start", job=job.id)
            timer = Duration.start()
            try:
                measurement = self.measure_channel(channel, self.rig.position(job.position))
                measurement.duration_s = timer.seconds
                state.artifacts = self.store.save_measurement(measurement)
                state.status = "done"
                state.warnings = list(measurement.warnings)
                state.play_level_dbfs = measurement.play_level_dbfs
                state.error = None
                measurements.append(measurement)
                self.progress(
                    "done",
                    job=job.id,
                    spl=round(measurement.spl.spl_db, 2),
                    # The QC numbers the control API turns into a live verdict.  They are
                    # published here rather than read back by the client because they exist
                    # exactly once, in this object, the moment the job finishes.
                    target_db=(
                        None
                        if measurement.spl.target_db is None
                        else round(measurement.spl.target_db, 2)
                    ),
                    peak_dbfs=round(measurement.ir.peak_dbfs, 2),
                    snr_db=(
                        None if measurement.ir.snr_db is None else round(measurement.ir.snr_db, 2)
                    ),
                    arrival_ms=round(measurement.ir.arrival_ms, 4),
                    noise_floor_dbfs=(
                        None
                        if measurement.ir.noise_floor_dbfs is None
                        else round(measurement.ir.noise_floor_dbfs, 2)
                    ),
                    clipped=measurement.clipped,
                    retries=measurement.clip_retries,
                    level_dbfs=measurement.play_level_dbfs,
                    warnings=list(measurement.warnings),
                )
            except (ClippedCaptureError, CaptureError, MeasurementFailed) as exc:
                state.status = "failed"
                state.error = f"{type(exc).__name__}: {exc}"
                self.progress("failed", job=job.id, error=state.error)
            except Exception as exc:  # noqa: BLE001 - one bad job must not kill the run
                state.status = "failed"
                state.error = f"{type(exc).__name__}: {exc}"
                if self.verbose:
                    traceback.print_exc()
                if "channels" in str(exc):
                    # A missing output is a rig-file/backend mismatch, not a measurement
                    # failure: the run stays valid and the fix is stated once.
                    deferred.append(job.channel)
                    state.status = "skipped"
                    state.error = "output not available on the backend"
                    self.progress("skipped", job=job.id, reason=state.error)
                else:
                    self.progress("failed", job=job.id, error=state.error)
            state.updated_at = iso_now()
            self.store.save_state(self._states)

        if deferred:
            global_warnings.append(
                "skipped, output not present on the backend: " + ", ".join(sorted(set(deferred)))
            )
        report = RunReport(
            run_id=self.run_id,
            root=self.store.path,
            jobs=[self._states[job.id] for job in jobs],
            measurements=measurements,
            duration_s=timer.seconds,
            deferred=sorted(set(deferred)),
            backend=self.backend_name,
            warnings=global_warnings,
        )
        self.store.write_summary(report)
        return report


def run_measurement(
    rig: Rig,
    backend: AudioBackend | str = "fake",
    **kwargs: Any,
) -> RunReport:
    """Convenience wrapper: build a session and run it immediately."""
    return MeasurementSession(rig, backend, **kwargs).run()


__all__ = [
    "JOB_STATUSES",
    "Job",
    "JobState",
    "Measurement",
    "MeasurementSession",
    "MeasurementStore",
    "ProgressFn",
    "RunReport",
    "run_measurement",
]
