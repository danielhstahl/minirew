# ADR 0005: minimal scope — chirp + sweep, PEQ, delays, trims

## Status

Accepted. Supersedes the scope sections of ADR 0003 wherever they are wider than this.

## Context

The tree grew to ~50.6k lines of `src`, 41.8k of tests and 11.2k of docs, and most of it serves
workflows this tool no longer wants: a Flex HT settings-XML codec and preset writer, a REST/SSE
control server with a browser console, a run-history store with diffing, bass management and
crossover design, a verification framework, and a REW-import parity layer.

The job that actually matters is four lines long:

> measure with a chirp and a sweep; produce output PEQs, per-output delays and level trim
> recommendations; apply them to the miniDSP by hand.

Everything else is either in the way or actively harmful (two sources of truth for the same
speaker, a device write path nobody uses, a preset model to keep in sync).

Two further constraints came out of the same conversation:

* **The device is a generic 8-channel USB DAC.** minirew does not open it, configure it, read it
  back, or own its crossovers, sources, presets, gains or delay words. It computes numbers and
  coefficient words; a human enters them.
* **REW is not part of the workflow.** Nothing is imported from or exported for REW, and no result
  is A/B'd against it. Recorded fixture *numbers* stay as regression inputs; the REW *parser*
  goes.

## Decision

### 1. The pipeline

```text
measure   per speaker, per position: chirp (from L) -> sweep -> chirp
delays    satellites: arrival(speaker) - arrival(L) + headroom, in whole samples
subs      per-sub arrival -> joint gain+delay solve on the LF sum -> merged offset + pair delay
peq       satellites: fit per channel;  subs: fit the merged response after the delay decision
trims     SPL trims, cross-checked against IR levels
emit      delay numbers + PEQ coefficient words + trim table
check     after the operator applies them: re-measure, report predicted vs measured residual
```

### 2. Timing comes from an acoustic chirp played from the left speaker

Each measurement plays a short broadband chirp out of the reference speaker (**L** by default),
then the sweep, then a second chirp. The chirps give the per-sweep anchor; the sweep gives the
response.

This replaces three mechanisms that existed to work around not having one:

| removed | why it existed |
| --- | --- |
| `alignment='self'` (anchor on the nominal lead-in) | a guess that assumed the playback->capture offset is identical for every `play_capture` call in a run |
| `alignment='reference'` + `reference_output`/`reference_input_channel` (electrical loopback) | a per-sweep anchor for narrow-band sub sweeps, at the cost of physical wiring |
| `input_latency_correction_s`, `measure_round_trip_latency`, the smoke click check | a one-time guess at the card's round trip |

The trailing chirp also does the job REW's post-sweep click does: it makes `played + tail ==
captured` a real check. `Capture.xruns` is counted today and read by nothing that gates a
measurement, which is the failure mode the second chirp exists to catch.

Sub arrivals, quoted at ±3.6 ms when they come from a narrow-band envelope, come from the chirp
instead and are accurate to about a sample.

### 3. Sub time alignment and sub PEQ are solved together (MSO-style search stays)

A chirp cannot decide sub-to-sub delay. Half a period is 8.6 ms at 20 Hz and 1.1 ms at 150 Hz, so
any relative delay differing by a half period is a *flip*, not an error, and the low-frequency sum
cannot distinguish them locally. On the vendored rig the two sub impulse responses put the rear
sub at -4.69 ms from the front while the accepted solution is +11.78 ms - about a half period in
band, not a measurement error.

So the chirp supplies the electrical-and-geometric arrival (the zero point and a sanity check: an
answer that differs from the chirp arrival by a clean half period in band is reported as a flip
to check, not accepted silently), and the relative delay stays a decision of
`consolidate_subs`: joint search over relative gain and delay that maximises in-room LF energy,
minimises seat-to-seat variance and keeps the pair balanced - then PEQ fitted to the **merged**
response, after the delay is chosen. Fitting PEQ to individual sub responses, or fitting PEQ
before the delay is decided, spends cut depth on a cancellation null that a delay or a polarity
flip fixes for free.

Multi-position measurement is therefore mandatory infrastructure, not a luxury: the seat-variance
term is what the sub objective is made of.

### 4. One configuration file

`rigs/*.toml` and `configs/minirew.example.toml` and the profile machinery collapse into one file
that names the sound card, the timing reference and the speaker map:

```toml
[audio]
output_device = "Flex HT"          # any 8ch USB DAC
input_device  = "UMIK-2"
samplerate    = 48000
calibration   = "cal/7103798.txt"

[timing]
reference    = "L"                 # the chirp plays out of this speaker
headroom_ms  = 12.0

[peq]
target = "harman"                  # satellite and sub targets, slots, headroom rule

[[speaker]]
name = "L";         output = 1;  kind = "satellite"
[[speaker]]
name = "SubFront"; output = 7;  kind = "sub"; group = "subs"
```

No profiles, no daemon URL, no `[api]` section, no remote/local distinction.

### 5. Output is numbers and words; nothing is written to a device

* **Delays** - ms and whole samples per output, with the headroom convention stated, and every
  clamp visible. Report only.
* **PEQ** - the coefficient words in the device's own convention, `[b0, b1, b2, -a1, -a2]` with
  `a0 = 1`, big-endian float32 hex, which is what `minidsp/biquads.py` already produces
  bit-exactly. No settings XML, no preset, no import path.
* **Trims** - the `reference - measured` recommendation, with the IR-level cross-check that says
  out loud when the SPL reading and the impulse responses disagree about a channel.

`check` is the closing loop that manual application otherwise loses: re-measure after the operator
enters the numbers and report the residual against the prediction. It is small on purpose - it is
not the 2799-line `verify.py` it replaces.

### 6. What is deleted

Delete, in dependency order (each step keeps the suite green):

1. `server/` (12 modules), `remote.py`, `serve`/`ping`/`fetch`, every `--remote` flag;
   `server/quality.py` moves to `minirew/quality.py` because `quality-checks` needs the rules.
2. `history.py`, `compare.py`, `identify.py` and their commands (`history`, `history diff`,
   `identify`).
3. `report.py` shrinks to the small planner that emits the three artefacts above; that removes
   `bassmgmt.py` (crossovers are the operator's), `verify.py`, `minidsp/config_io.py`,
   `minidsp/config_write.py`, `minidsp/inspection.py`, `minidsp/headroom.py`, `device.py` and
   `device_control.py`.
4. `parsers/importers.py` and the REW parity surface (`docs/parity.md`, `tests/golden/report/rew`):
   the vendored REW measurements are converted once into the native run store, and the recorded
   numbers in `tests/fixtures/expected.json` remain as hand-transcribed regression inputs.
5. `setup_checks.py`/`doctor`, `merge.py` (its three helpers fold into `multisub.py`), and the
   `alignment`/`SubMerge`-from-MSO machinery that the chirp makes redundant.

Kept: `signals.py`, `audio_io.py`, `impulse.py`, `transfer.py`, `delay.py`, `spl.py`,
`calibration.py`, `target.py`, `optimizer/peq.py`, `optimizer/multisub.py`, `minidsp/biquads.py`,
a trimmed `config.py`, `session.py`, plus the new `timing.py` (chirp detection and anchor) and the
small planner/`check`.

CLI becomes: `devices | measure | delays | peq | trims | emit | check | audio probe | quality-checks`.

### 7. Invariants that survive the cut

* The recorded rig numbers - L 12.0, R 12.3, C 11.3525, SL 9.6032, SR 10.0665, SubFront 1.3387,
  SubBack 13.1187 ms - and the recorded sub solution (-9.30 / -5.09 dB, 11.78 ms, three 6.0 dB
  cuts) stay asserted. They become transcribed fixtures rather than REW parses, and the chirp path
  has to reproduce them without a loopback.
* Determinism: the sub search stays a bounded grid search with no wall-clock cutoff, so the same
  inputs give the same numbers on every machine.
* `minirew emit` output is a pure function of a run plus the config file - the same golden-test
  shape the write plans had, minus the device.

## Consequences

* Roughly 15k of 50.6k `src` lines and a similar share of tests go away; `docs/cli.md`,
  `docs/quickstart.md` and `README.md` are rewritten as commands disappear, because
  `tests/test_cli_docs.py` makes undocumented commands a failure in both directions.
* `benchmarks/baseline.json` is re-seeded after step 3: the measured path gets shorter, so the old
  baseline would fail the 20% gate for the wrong reason. `docs/parity.md` is deleted, and the
  project's name (`minirew`) stops describing an upstream tool it no longer interoperates with - a
  rename is deferred as its own change, not smuggled into this one.
* The chirp is new acoustic risk: a click is broadband and reflects, so its detection needs the same
  matched-filter treatment as the sweep, and the pre-sweep chirp eats into the lead-in the noise
  floor is currently measured from. `FakeBackend` gains a timing-signal path so CI covers it
  without hardware.
* Manual application means a mistyped biquad is possible, which is exactly what `check` is for.
* Nothing writes to the device any more, so the safety argument in ADR 0004 about presets and
  backup no longer applies to this tool: it cannot make the room worse on its own.
