"""Which output drives which speaker - the identification assistant.

Wiring a seven-output rig is the part of the job where a wrong cable silently ruins
every later measurement: PEQ on the wrong speaker, delay for the wrong seat.  The
assistant resolves the mapping by *measurement* instead of by listening:

1. **probe** every output separately with a short band-limited noise burst while the
   microphone sits at one or more known positions;
2. **fingerprint** each probe with the three things that survive being measured from
   the listening seat: in-band SPL, direct-sound arrival delay (from a matched
   filter against the probe, i.e. the same machinery the measurement path uses) and
   the HF/LF energy ratio;
3. **classify** subwoofers from the spectrum - the outputs whose HF ratio is lowest
   are the subs, no magic threshold needed because the number of subs is known;
4. **assign** outputs to the physical speaker positions with a cost matrix
   (predicted-vs-measured delay and relative level from the rig geometry, plus the
   sub/satellite class) solved by the Hungarian algorithm, and report the margin
   between the chosen and the next-best partner so ambiguous pairs are obvious.

The output is a :class:`IdentificationReport`: the recommended output-to-speaker
mapping, whether it agrees with the rig file, and what to do about anything unclear
(raise the probe level, move the mic, check for a duplicated output).
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

import numpy as np
from scipy.optimize import linear_sum_assignment

from .audio_io import AudioBackend
from .errors import MinirewError
from .fake import backend_for
from .impulse import check_clipping, estimate_delay
from .rig import ChannelSpec, Rig
from .signals import make_noise, place_in_channels
from .util import (
    delay_ms_for_distance,
    format_table,
    lin_to_db,
    rms,
    seconds_to_samples,
)

#: Band the identification probe is played in (pink, smooth, quick).
PROBE_BAND_HZ = (60.0, 6000.0)
#: Below this HF/LF ratio a probe is treated as a subwoofer (after class clustering).
SUB_CLASS_PENALTY = 50.0


@dataclass
class ProbeResult:
    """One output probed from one mic position."""

    output: int
    position: str
    spl_db: float
    delay_ms: float
    hf_ratio_db: float
    snr_db: float
    clipped: bool = False
    band_hz: tuple[float, float] = PROBE_BAND_HZ

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "output": self.output,
            "position": self.position,
            "spl_db": round(self.spl_db, 2),
            "delay_ms": round(self.delay_ms, 3),
            "hf_ratio_db": round(self.hf_ratio_db, 2),
            "snr_db": round(self.snr_db, 2),
            "clipped": self.clipped,
        }


@dataclass
class OutputFingerprint:
    """Everything known about one output after probing every position."""

    output: int
    spl_db: dict[str, float]
    delay_ms: dict[str, float]
    hf_ratio_db: float
    snr_db: float
    clipped: bool = False
    probed_positions: list[str] = field(default_factory=list)

    def mean_delay_ms(self) -> float:
        return float(np.mean(list(self.delay_ms.values()))) if self.delay_ms else float("nan")

    def relative_level_db(self) -> dict[str, float]:
        """SPL per position minus its mean: shape only, no unknown amp sensitivity."""
        if not self.spl_db:
            return {}
        mean = float(np.mean(list(self.spl_db.values())))
        return {key: value - mean for key, value in self.spl_db.items()}

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "output": self.output,
            "spl_db": {k: round(v, 2) for k, v in self.spl_db.items()},
            "delay_ms": {k: round(v, 3) for k, v in self.delay_ms.items()},
            "mean_delay_ms": round(self.mean_delay_ms(), 3),
            "hf_ratio_db": round(self.hf_ratio_db, 2),
            "snr_db": round(self.snr_db, 2),
            "clipped": self.clipped,
        }


@dataclass
class Assignment:
    """Recommended identity for one output."""

    output: int
    speaker: str
    matches_rig: bool
    margin: float
    is_sub: bool
    confidence: str = "medium"
    notes: list[str] = field(default_factory=list)

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "output": self.output,
            "speaker": self.speaker,
            "matches_rig": self.matches_rig,
            "margin": round(self.margin, 3),
            "is_sub": self.is_sub,
            "confidence": self.confidence,
            "notes": self.notes,
        }


@dataclass
class IdentificationReport:
    """Result of an identification run."""

    assignments: list[Assignment]
    fingerprints: list[OutputFingerprint]
    positions: list[str]
    ambiguous: list[str] = field(default_factory=list)
    suggestions: list[str] = field(default_factory=list)
    total_cost: float = 0.0

    def by_output(self) -> dict[int, Assignment]:
        return {a.output: a for a in self.assignments}

    @property
    def agrees_with_rig(self) -> bool:
        return all(a.matches_rig for a in self.assignments)

    @property
    def mapping(self) -> dict[int, str]:
        return {a.output: a.speaker for a in self.assignments}

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "agrees_with_rig": self.agrees_with_rig,
            "total_cost": round(self.total_cost, 3),
            "positions": self.positions,
            "ambiguous": self.ambiguous,
            "suggestions": self.suggestions,
            "assignments": [a.to_json_dict() for a in self.assignments],
            "fingerprints": [f.to_json_dict() for f in self.fingerprints],
        }

    def table(self) -> str:
        rows = [
            [
                str(a.output),
                a.speaker,
                "yes" if a.matches_rig else "NO",
                a.confidence,
                f"{a.margin:.1f}",
                "sub" if a.is_sub else "sat",
                "; ".join(a.notes),
            ]
            for a in self.assignments
        ]
        return format_table(
            ["output", "speaker", "as-rig", "confidence", "margin", "kind", "notes"],
            rows,
            align="<^<<<^<",
        )

    def summary(self) -> str:
        wrong = [a for a in self.assignments if not a.matches_rig]
        if not wrong:
            return f"identification: {len(self.assignments)} outputs agree with the rig file"
        return "identification: rig disagrees for " + ", ".join(
            f"output {a.output}->{a.speaker}" for a in wrong
        )


class IdentificationAssistant:
    """Probe-and-assign workflow."""

    def __init__(
        self,
        rig: Rig,
        backend: AudioBackend | str = "fake",
        *,
        positions: Sequence[str] | None = None,
        channels: Sequence[str] | None = None,
        probe_level_dbfs: float = -18.0,
        probe_duration_s: float = 0.5,
        band_hz: tuple[float, float] = PROBE_BAND_HZ,
        seed: int = 0,
        delay_tolerance_ms: float = 1.5,
        level_tolerance_db: float = 3.0,
        margin_threshold: float = 1.0,
        min_snr_db: float = 12.0,
    ) -> None:
        self.rig = rig
        self.backend = backend_for(backend, rig)
        self.positions = rig.select_positions(positions)
        self.channels = rig.select_channels(channels)
        if len(self.channels) < 2:
            raise MinirewError("identification needs at least two outputs to compare")
        self.probe_level_dbfs = float(probe_level_dbfs)
        self.probe_duration_s = float(probe_duration_s)
        self.band_hz = (float(band_hz[0]), float(band_hz[1]))
        self.seed = int(seed)
        self.delay_tolerance_ms = float(delay_tolerance_ms)
        self.level_tolerance_db = float(level_tolerance_db)
        self.margin_threshold = float(margin_threshold)
        self.min_snr_db = float(min_snr_db)
        #: Filled in by :meth:`solve`: the fixed playback->capture delay the probe
        #: measured (device latency + probe lead-in), in milliseconds.
        self.latency_estimate_ms = 0.0

    # -- probing ------------------------------------------------------------

    def probe_signal(self, samplerate: int, seed_offset: int = 0) -> np.ndarray:
        return make_noise(
            self.probe_duration_s,
            samplerate,
            color="pink",
            rms_level_dbfs=self.probe_level_dbfs - 4.0,
            seed=self.seed + seed_offset,
            band_hz=self.band_hz,
        )

    def probe(self) -> list[ProbeResult]:
        """Play a probe on every output from every position and measure it."""
        sr = self.rig.samplerate
        n_outputs = self.rig.output_channel_count()
        results: list[ProbeResult] = []
        for p_index, position in enumerate(self.positions):
            probe = self.probe_signal(sr, p_index)
            # A short lead lets the device settle before the energy starts.
            lead = seconds_to_samples(0.02, sr)
            padded = np.concatenate([np.zeros(lead), probe, np.zeros(seconds_to_samples(0.05, sr))])
            noise = seconds_to_samples(0.02, sr)
            for _c_index, channel in enumerate(self.channels):
                playback = place_in_channels(padded, n_outputs, channel.output_index)
                capture = self.backend.play_capture(
                    playback,
                    samplerate=sr,
                    output=self.rig.output_device,
                    input=self.rig.input_device,
                    input_channels=self.rig.input_channels,
                    tail_s=0.1,
                    context={"position": position.name, "identify": channel.name},
                )
                mic = capture.capsule(self.rig.mic_capsule)
                delay = estimate_delay(mic, probe, min_lag=0)
                levels = capture.noise_floor_dbfs(samples=noise)
                noise_dbfs = levels[0] if levels else -120.0
                signal_dbfs = float(lin_to_db(max(float(rms(mic[lead:])), 1e-15)))
                spl = float(signal_dbfs + (self._spl_offset_db()))
                hf = _band_rms_dbfs(mic, sr, 2000.0, min(8000.0, sr / 2.0 * 0.95))
                lf = _band_rms_dbfs(mic, sr, max(20.0, self.band_hz[0]), 150.0)
                results.append(
                    ProbeResult(
                        output=channel.output,
                        position=position.name,
                        spl_db=spl,
                        # The probe's own lead-in is not propagation time.
                        delay_ms=1000.0 * (delay.lag_samples - lead) / sr,
                        hf_ratio_db=hf - lf,
                        snr_db=signal_dbfs - noise_dbfs,
                        clipped=check_clipping(mic).clipped,
                    )
                )
        return results

    def _spl_offset_db(self) -> float:
        """Offset turning capture RMS into dB SPL for the active backend."""
        from .calibration import SPLCalibration

        name = str(getattr(self.backend, "name", ""))
        mic = None
        if self.rig.calibration_file:
            from .calibration import load_calibration

            mic = load_calibration(self.rig.calibration_file)
        cal = (
            SPLCalibration.for_backend("fake", mic=mic)
            if name == "fake"
            else SPLCalibration.from_mic_model(self.rig.mic_model, mic=mic)
        )
        return float(cal.spl_from_rms_fs(1.0) - lin_to_db(1.0))

    # -- fingerprints + assignment --------------------------------------------

    def fingerprint(self, results: Sequence[ProbeResult]) -> list[OutputFingerprint]:
        outputs = sorted({r.output for r in results})
        out: list[OutputFingerprint] = []
        for output in outputs:
            items = [r for r in results if r.output == output]
            out.append(
                OutputFingerprint(
                    output=output,
                    spl_db={r.position: r.spl_db for r in items},
                    delay_ms={r.position: r.delay_ms for r in items},
                    hf_ratio_db=float(np.mean([r.hf_ratio_db for r in items])),
                    snr_db=float(np.min([r.snr_db for r in items])),
                    clipped=any(r.clipped for r in items),
                    probed_positions=sorted({r.position for r in items}),
                )
            )
        return out

    @staticmethod
    def classify_subs(fingerprints: Sequence[OutputFingerprint], sub_count: int) -> set[int]:
        """The ``sub_count`` outputs with the least HF energy are the subwoofers."""
        if sub_count <= 0:
            return set()
        ordered = sorted(fingerprints, key=lambda f: f.hf_ratio_db)
        return {f.output for f in ordered[:sub_count]}

    def cost_matrix(
        self, fingerprints: Sequence[OutputFingerprint], subs: set[int], *, use_class: bool = True
    ) -> tuple[np.ndarray, list[int], list[ChannelSpec]]:
        """Rows are probed outputs, columns are candidate speakers (rig entries).

        The device adds the same fixed delay to every probe (USB buffer + ALSA
        latency), which would swamp a naive delay comparison, so the median residual
        over the whole matrix is removed first - the same trick the measurement path
        uses with a timing reference, but self-contained here.
        """
        speakers = self.channels
        outputs = list(fingerprints)
        raw_residuals: list[float] = []
        per_pair: dict[tuple[int, int], list[float]] = {}
        for i, probe in enumerate(outputs):
            for j, speaker in enumerate(speakers):
                position_m = speaker.position_m or (0.0, 0.0, 0.0)
                residuals: list[float] = []
                for position in self.positions:
                    measured = probe.delay_ms.get(position.name)
                    if measured is None:
                        continue
                    residuals.append(
                        measured - delay_ms_for_distance(position.distance_to(position_m))
                    )
                if residuals:
                    per_pair[(i, j)] = residuals
                    raw_residuals.extend(residuals)
        offset = float(np.median(raw_residuals)) if raw_residuals else 0.0
        self.latency_estimate_ms = offset

        cost = np.zeros((len(outputs), len(speakers)))
        for i, probe in enumerate(outputs):
            for j, speaker in enumerate(speakers):
                term = 0.0
                for value in per_pair.get((i, j), []):
                    term += ((value - offset) / self.delay_tolerance_ms) ** 2
                rel_measured = probe.relative_level_db()
                position_m = speaker.position_m or (1.0, 0.0, 0.0)
                predicted_levels = {
                    position.name: -20.0
                    * math.log10(
                        max(position.distance_to(speaker.position_m or (1.0, 0.0, 0.0)), 0.1)
                    )
                    for position in self.positions
                }
                shared = [p for p in rel_measured if p in predicted_levels]
                if shared:
                    scale = float(np.mean([rel_measured[p] - predicted_levels[p] for p in shared]))
                    term += float(
                        np.sum(
                            [
                                (
                                    (rel_measured[p] - predicted_levels[p] - scale)
                                    / self.level_tolerance_db
                                )
                                ** 2
                                for p in shared
                            ]
                        )
                    )
                if use_class and (probe.output in subs) != speaker.is_sub:
                    term += SUB_CLASS_PENALTY
                cost[i, j] = term
        return cost, [f.output for f in outputs], speakers

    def solve(self, results: Sequence[ProbeResult]) -> IdentificationReport:
        """Assign outputs to speakers and explain the result."""
        if not results:
            raise MinirewError("no probe results to identify from")
        fingerprints = self.fingerprint(results)
        sub_count = sum(1 for channel in self.channels if channel.is_sub)
        subs = self.classify_subs(fingerprints, sub_count)
        # Spectral classification only helps if the outputs really do differ in HF
        # content (they do on hardware: a sub cannot play 3 kHz).  If they do not,
        # applying the class prior would be a guess, so it is switched off and said.
        ratios = [f.hf_ratio_db for f in fingerprints]
        self.class_separation_db = float(np.ptp(ratios)) if len(ratios) > 1 else 0.0
        use_class = self.class_separation_db >= 6.0 and sub_count > 0
        cost, outputs, speakers = self.cost_matrix(fingerprints, subs, use_class=use_class)
        rows, cols = linear_sum_assignment(cost)
        chosen = dict(zip(rows, cols, strict=True))
        total_cost = float(sum(cost[r, c] for r, c in chosen.items()))

        rig_by_output = {channel.output: channel for channel in self.channels}
        suggestions: list[str] = []
        ambiguous: list[str] = []
        assignments: list[Assignment] = []
        for i, output in enumerate(outputs):
            j = chosen[i]
            speaker = speakers[j]
            # Margin: how much worse the best *still-free* candidate for this output
            # is, holding the rest of the assignment fixed.
            margin, rival = _margin(cost, chosen, i, j, speakers)
            notes: list[str] = []
            fingerprint = fingerprints[i]
            if fingerprint.snr_db < self.min_snr_db:
                notes.append(f"probe only {fingerprint.snr_db:.1f} dB above the noise floor")
                suggestions.append(
                    f"output {output}: raise the probe level (now {self.probe_level_dbfs:g} dBFS)"
                )
            if not use_class and sub_count:
                notes.append("sub/satellite not separable from the spectrum")
            if fingerprint.clipped:
                notes.append("probe clipped the capture")
                suggestions.append(f"output {output}: lower the probe level")
            if margin < self.margin_threshold:
                notes.append(f"ambiguous with {rival.name} (margin {margin:.2f})")
                ambiguous.append(f"output {output}: {speaker.name} vs {rival.name}")
                suggestions.append(
                    f"output {output}: probe again from a position further from {speaker.name}/{rival.name}"
                )
            rig_channel = rig_by_output.get(output)
            matches = rig_channel is not None and rig_channel.name == speaker.name
            if not matches:
                notes.append(
                    "rig file says "
                    + (f"{rig_channel.name}" if rig_channel else "unknown")
                    + " for this output"
                )
                suggestions.append(
                    f"rig: output {output} actually drives {speaker.name}; update the rig file"
                )
            confidence = (
                "high"
                if margin >= 5 * self.margin_threshold
                else "medium"
                if margin >= self.margin_threshold
                else "low"
            )
            assignments.append(
                Assignment(
                    output=output,
                    speaker=speaker.name,
                    matches_rig=matches,
                    margin=margin,
                    is_sub=output in subs and use_class,
                    confidence=confidence,
                    notes=notes,
                )
            )
        assignments.sort(key=lambda a: a.output)
        if len(self.positions) < 2 and any(a.margin < self.margin_threshold for a in assignments):
            suggestions.append(
                "several outputs are at a similar distance from the microphone: identify from a second, "
                "off-centre position so the delays differ"
            )
        return IdentificationReport(
            assignments=assignments,
            fingerprints=fingerprints,
            positions=[p.name for p in self.positions],
            ambiguous=ambiguous,
            suggestions=_dedupe(suggestions),
            total_cost=total_cost,
        )

    def run(self) -> IdentificationReport:
        return self.solve(self.probe())


def identify_outputs(
    rig: Rig, backend: AudioBackend | str = "fake", **kwargs: Any
) -> IdentificationReport:
    """One-shot helper: probe and identify."""
    return IdentificationAssistant(rig, backend, **kwargs).run()


def nearfield_check(
    probes: Sequence[tuple[str, ProbeResult]],
) -> dict[str, int]:
    """Near-field variant: operator held the mic at each speaker in turn.

    ``probes`` is a list of ``(speaker_name, probe_result)`` where the probe is the
    loudest output heard while the mic was at that speaker.  Returns
    ``{speaker: output}`` - the mapping the operator just demonstrated.
    """
    return {speaker: result.output for speaker, result in probes}


def _band_rms_dbfs(x: np.ndarray, samplerate: int, low: float, high: float) -> float:
    """RMS level in a band (FFT mask), used for the sub/satellite spectral class."""
    arr = np.asarray(x, dtype=float)
    if arr.size < 64 or high <= low:
        return -120.0
    spec = np.fft.rfft(arr)
    freqs = np.fft.rfftfreq(arr.size, 1.0 / samplerate)
    mask = (freqs >= low) & (freqs <= high)
    if not np.any(mask):
        return -120.0
    power = float(np.sum(np.square(np.abs(spec[mask]))) / mask.sum())
    return float(lin_to_db(max(math.sqrt(max(power, 1e-30)) / arr.size * 2.0, 1e-15)))


@dataclass
class ReviewLine:
    """One row of the confirm/reassign review."""

    output: int
    speaker: str
    confirmed: bool
    changed: bool
    confidence: str
    note: str = ""

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "output": self.output,
            "speaker": self.speaker,
            "confirmed": self.confirmed,
            "changed": self.changed,
            "confidence": self.confidence,
            "note": self.note,
        }


class IdentificationReview:
    """The operator's confirm / reassign pass over an :class:`IdentificationReport`.

    The assistant proposes an assignment; everything the operator confirms (or
    reassigns) is remembered here, and :meth:`apply` writes the result back into the
    rig file.  It is deliberately plain data + methods so the same flow can be driven
    from the CLI, a test, or a future TUI.
    """

    def __init__(self, report: IdentificationReport, rig: Rig) -> None:
        self.report = report
        self.rig = rig
        self.speakers = sorted(
            {a.speaker for a in report.assignments} | {c.name for c in rig.channels}
        )
        #: output -> speaker name, seeded with the proposal
        self.mapping: dict[int, str] = {a.output: a.speaker for a in report.assignments}
        #: outputs the operator has explicitly accepted
        self.confirmed: set[int] = set()
        #: outputs the operator moved away from the proposal
        self.reassigned: set[int] = set()
        # One snapshot per decision (a reassignment can move two outputs, so
        # undo restores the whole state rather than a single entry).
        self._history: list[dict[str, Any]] = []

    # -- queries -----------------------------------------------------------

    def assignment(self, output: int) -> Assignment | None:
        return next((a for a in self.report.assignments if a.output == output), None)

    def pending(self) -> list[int]:
        """Outputs still waiting for a decision, most uncertain first."""
        open_items = [a for a in self.report.assignments if a.output not in self.confirmed]
        return sorted(
            (a.output for a in open_items), key=lambda o: (_confidence_rank(self.assignment(o)), o)
        )

    def completion(self) -> float:
        total = len(self.report.assignments)
        return 1.0 if total == 0 else len(self.confirmed) / total

    def lines(self) -> list[ReviewLine]:
        rows: list[ReviewLine] = []
        for assignment in sorted(self.report.assignments, key=lambda a: a.output):
            rows.append(
                ReviewLine(
                    output=assignment.output,
                    speaker=self.mapping[assignment.output],
                    confirmed=assignment.output in self.confirmed,
                    changed=self.mapping[assignment.output] != assignment.speaker,
                    confidence=assignment.confidence,
                    note="; ".join(assignment.notes),
                )
            )
        return rows

    def table(self) -> str:
        rows = [
            [
                str(line.output),
                line.speaker,
                "yes" if line.confirmed else "open",
                "moved" if line.changed else "proposed",
                line.confidence,
                line.note,
            ]
            for line in self.lines()
        ]
        return format_table(
            ["output", "speaker", "status", "source", "confidence", "notes"], rows, "<<^<<<"
        )

    def summary(self) -> str:
        done, total = len(self.confirmed), len(self.report.assignments)
        moved = len(self.reassigned)
        text = f"review: {done}/{total} outputs confirmed"
        if moved:
            text += f", {moved} reassigned"
        if done < total:
            text += f" - still open: {', '.join(str(o) for o in self.pending())}"
        return text

    # -- decisions ---------------------------------------------------------

    def _snapshot(self) -> dict[str, Any]:
        return {
            "mapping": dict(self.mapping),
            "confirmed": set(self.confirmed),
            "reassigned": set(self.reassigned),
        }

    def confirm(self, output: int, speaker: str | None = None) -> ReviewLine:
        """Accept the proposal, or move the output to ``speaker`` and accept that."""
        if output not in self.mapping:
            raise MinirewError(f"output {output} was not probed")
        before = self._snapshot()
        if speaker is not None and speaker not in self.speakers:
            raise MinirewError(f"unknown speaker {speaker!r} (known: {', '.join(self.speakers)})")
        if speaker is not None and speaker != self.mapping[output]:
            owner = next(
                (
                    other
                    for other, name in self.mapping.items()
                    if name == speaker and other != output
                ),
                None,
            )
            if owner is not None:
                # Swapping keeps the assignment one-to-one without the operator
                # having to do the intermediate step.
                self.mapping[output], self.mapping[owner] = speaker, self.mapping[output]
                self.reassigned.update({output, owner})
            else:
                self.mapping[output] = speaker
                self.reassigned.add(output)
        self.confirmed.add(output)
        self._history.append(before)
        assignment = self.assignment(output)
        return ReviewLine(
            output=output,
            speaker=self.mapping[output],
            confirmed=True,
            changed=assignment is not None and self.mapping[output] != assignment.speaker,
            confidence="high" if assignment is None else assignment.confidence,
        )

    def reject(self, output: int) -> None:
        """Mark an output as *not* decided (it stays in :meth:`pending`)."""
        before = self._snapshot()
        self.confirmed.discard(output)
        self._history.append(before)

    def undo(self) -> bool:
        """Undo the last decision.  Returns False when there is nothing to undo."""
        if not self._history:
            return False
        state = self._history.pop()
        self.mapping = dict(state["mapping"])
        self.confirmed = set(state["confirmed"])
        self.reassigned = set(state["reassigned"])
        return True

    def apply(self) -> dict[int, str]:
        """Write the reviewed mapping into the rig's channel output numbers.

        Returns ``{output: speaker}``.  Incomplete reviews raise, so a half-done
        review can never be written to the rig file.
        """
        open_items = self.pending()
        if open_items:
            raise MinirewError(
                "review incomplete: outputs "
                + ", ".join(str(o) for o in open_items)
                + " are not confirmed"
            )
        names = {c.name for c in self.rig.channels}
        unknown = {o: s for o, s in self.mapping.items() if s not in names}
        if unknown:
            raise MinirewError(
                "mapping names channels the rig does not have: " + ", ".join(unknown.values())
            )
        taken: dict[str, int] = {}
        for output, speaker in self.mapping.items():
            taken.setdefault(speaker, output)
        if len(taken) != len(self.mapping):
            raise MinirewError("two outputs claim the same speaker; reassign one of them")
        for channel in self.rig.channels:
            if channel.name in self.mapping.values():
                channel.output = taken[channel.name]
        self.rig.validate()
        return dict(self.mapping)


def _margin(
    cost: np.ndarray, chosen: dict[int, int], row: int, col: int, speakers: Sequence[Any]
) -> tuple[float, Any]:
    """How much worse the best alternative explanation for one output is, in cost units.

    The naive "cost of the cheapest free column" is useless once every column is
    spoken for, so the alternative is a real re-solve: force this output onto each
    other candidate in turn and re-run the assignment for the rest.  A margin near
    zero means two speakers explain the probe about equally well.
    """
    total = float(sum(cost[r, c] for r, c in chosen.items()))
    [r for r in chosen if r != row]
    best: tuple[float, int] | None = None
    for alt in range(cost.shape[1]):
        if alt == col:
            continue
        # Re-solve the whole matrix with this output forced onto `alt`: every other
        # speaker may have to move, which is exactly what a swap means.
        restricted = cost.copy()
        row_cost = restricted[row, alt]
        restricted[row, :] = np.inf
        restricted[row, alt] = row_cost
        sub_rows = [r for r in range(restricted.shape[0]) if r != row]
        free_cols = [c for c in range(restricted.shape[1]) if c != alt]
        sub = restricted[np.ix_(sub_rows, free_cols)]
        if sub.size and np.isfinite(sub).all():
            rr, cc = linear_sum_assignment(sub)
            rest = float(sum(sub[a, b] for a, b in zip(rr, cc, strict=True)))
        else:
            rest = float("inf")
        candidate = row_cost + rest
        if best is None or candidate < best[0]:
            best = (candidate, alt)
    if best is None:
        return float("inf"), speakers[col]
    return float(best[0] - total), speakers[best[1]]


def _confidence_rank(assignment: Assignment | None) -> int:
    if assignment is None:
        return 2
    return {"low": 0, "medium": 1, "high": 2}.get(assignment.confidence, 1)


def _dedupe(items: Sequence[str]) -> list[str]:
    out: list[str] = []
    for item in items:
        if item not in out:
            out.append(item)
    return out


__all__ = [
    "PROBE_BAND_HZ",
    "Assignment",
    "IdentificationAssistant",
    "IdentificationReport",
    "IdentificationReview",
    "OutputFingerprint",
    "ProbeResult",
    "ReviewLine",
    "identify_outputs",
    "nearfield_check",
]
