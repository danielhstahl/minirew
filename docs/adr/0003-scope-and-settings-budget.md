# ADR 0003 — scope boundaries and the per-feature settings budget

Date: 2026-12-25
Deciders: mini-e39.3 (decision), over the candidate list `mini-e39.2` left in
[`docs/parity.md`](../parity.md)'s `deliberately not` column
Evidence: `configs/minirew.example.toml`, `src/minirew/config.py`, `src/minirew/signals.py`,
`src/minirew/rig.py`, `rigs/ht52.toml`, `src/minirew/server/static/index.html`,
[`tests/fixtures/expected.json`](../../tests/fixtures/expected.json) (the recorded rig's own
choices), [`tests/fixtures/README.md`](../../tests/fixtures/README.md),
[`docs/parity.md`](../parity.md)
Relates to: `mini-e39` (epic: "the project has an explicit non-goals list so *much simpler than
REW* stays true as it grows"), `mini-e39.2` (the parity matrix this ADR turns into a policy),
ADR [0001](0001-flex-ht-settings-xml-schema.md) (what the device format is *known* to be),
ADR [0002](0002-the-writer-turns-a-plan-into-a-preset.md) (what a plan may be asked to do),
`mini-yyl.6` (control path), `mini-lu3.10` (open work that is *not* out of scope),
`mini-lu3.9` (REW-measurement import, which landed as `optimize --from-rew`)

> Naming note: the ticket asked for `0001-scope-and-settings-budget.md`. 0001 and 0002 were
> taken by the Flex HT XML spike and the writer before this ticket ran, so the scope decision
> is 0003. Everything else in the ticket is here under the same headings.

---

## Context

REW is being replaced because it has too many settings. That is not a joke about REW, it is the
stated reason in the epic: a tool whose every measurement has twelve checkboxes and three
dropdowns before it can run is a tool whose output depends on settings nobody remembers setting.
`minirew` earns its existence by having *fewer* decisions, each one made once, in the open, with
a default that is right for the rig this repo is built around.

The cost of a knob is not the line of code that reads it. It is:

* **a second path through the code** - every boolean doubles the states a later ticket has to
  reason about, and the interesting bugs live in the combination nobody tested;
* **a second path through the tests** - a setting with no test is a setting that silently stops
  working, and this repo's coverage floor is the only reason that has not happened yet;
* **a second meaning for a plan** - two ways to express the same intent means two ways for a plan
  and a preset to disagree, which is the failure mode ADR 0002 exists to prevent;
* **a worse first run** - each added knob is a question a newcomer has to answer before the tool
  does anything, which is exactly the thing we are replacing.

So "much simpler" is not a feeling this project protects by temperament; it has to be a rule with
a number attached, or the parity matrix quietly turns into REW with a nicer font. As of this
commit the user-facing surface is:

| surface | count | measured by |
| --- | --- | --- |
| config-file keys (`AppConfig`, leaf keys incl. the per-speaker fields) | **85** | same (see the `mini-lu3.8`, `mini-lu3.9`, `mini-yyl.6`, `mini-pep.4`, `mini-lu3.10` and `mini-lu3` amendments under Decision 3) |
| server settings (`ServerSettings`, the `serve` surface; the retained `config`/`config_path` and the global `--backend` are not counted) | **9** | same |
| rig-document keys (`Rig`'s own fields; `[[positions]]`/`[[channels]]` count once each) | **29** | same |
| `minirew` subcommands | **25** | same (`build_parser()`; see the `mini-yyl.6` and `mini-hv3.2` amendments under Decision 3) |
| long CLI flags, summed over subcommands | **269** | same (see the `mini-lu3.8`, `mini-lu3.9`, `mini-yyl.6`, `mini-pep.4`, `mini-lu3` and `mini-hv3.2` amendments under Decision 3; `mini-pep.7` added none, because its subcommands are one level below what this counts) |
| `MINIREW_*` environment variables | **12** | same (grep of `src/`) |
| controls in the web console's static shell (`<input>` + `<select>`) | **47** | same (see the `mini-pep.7` amendment under Decision 3) |

Those numbers are a ratchet, not a quota: being under them is not a reason to spend them.

Two other facts shape the decision. First, the parity matrix already grades a pile of REW
capabilities as `deliberately not` - live RTA, waterfall/spectrogram/CSD, distortion sweeps, FIR
filters, GUI filter editing - but a column of opinions is not a policy, and every one of those
rows is one well-meaning ticket away from "why don't we just add a checkbox?". Second, the
defaults themselves need a home: the epic's definition of done is *reproducing a specific
recorded calibration*, and `tests/fixtures/expected.json` already carries that rig's own choices
(100 Hz LR4 everywhere, a Harman +6 dB shelf, cuts only, a 12 ms reserve). Where the shipped
default differs from the recorded rig - and in five places it does - that has to be written down
rather than discovered by somebody whose regression test fails.

---

## Decision 1 — v1's scope is one sentence, and everything else is out

**v1 reproduces the REW + MSO half of one loudspeaker calibration on one device family:**

> Measure every output of a 5.2 miniDSP Flex HT rig with a UMIK on a Linux sound card, at one or
> more listening positions; level-match the outputs; time-align them; merge the positions; design
> LR4 bass management and biquad correction against a target curve inside the device's own limits
> - with the subwoofer pair consolidated the way MSO does it; write the Flex HT preset; and
> verify the result by re-measuring.

Everything that is a step in that sentence is in scope, has a command, and is graded in
[docs/parity.md](../parity.md). Everything that is not is out until a ticket makes it in
through Decision 6. The sentence is deliberately narrow in each of its qualifiers, and each
qualifier is a non-goal in disguise:

| qualifier | what it excludes |
| --- | --- |
| "the REW + MSO half" | REW's other halves: room-mode tools, distortion measurement, polar/beam plotting, the EQ editor |
| "one calibration" | continuous monitoring, live RTA, auto-EQ, per-program/per-source presets |
| "5.2 ... one device family" | every other speaker layout shape as a *supported target* (the models allow more; the evidence covers this), and every device that is not a Flex HT |
| "with a UMIK" | microphones whose calibration we cannot read and check |
| "biquad correction" | FIR, and any filter the device has no slot family for |

## Decision 2 — the explicit non-goals, each with a reason and a reopening trigger

A non-goal is not a refusal, it is a documented deferral with a named cost. The "reopen when"
column is the honest part: it says what evidence would change the answer, so the argument does
not have to be had from scratch in six months.

| out of scope for v1 | why not | what to use instead | reopen when |
| --- | --- | --- | --- |
| **Live RTA / real-time analyser** | Nothing in a sweep-based calibration needs a live display. REW's RTA is used to read a level; ours reads an absolute, mic-calibrated SPL and attaches a QC verdict (`ok`/`clipped`/`low-snr`/`no-signal`/`off-level`) to every job, which is more than a needle tells you | `minirew measure spl --channel L`, `minirew quality-checks --run-id ID`; any external RTA against the same card | A ticket that cannot gate a measurement without a continuous spectrum - i.e. a QC rule that needs a *stream*, not a run |
| **Waterfall, spectrogram, cumulative spectral decay, polar/beam plots** | Interpretation aids, not inputs: every one of them is a transform of an IR we already store, plus a plotting stack, a viewer and a set of figures nobody in the pipeline reads. They are also the single biggest surface in REW | the IR is on disk at `<run>/<chan>/ir.npz`; plot it with any external tool (`numpy.load` + `scipy.signal.spectrogram`) | A correction decision that is provably wrong without one (e.g. a fixture where a plan fixes a mode only a waterfall would have revealed) |
| **Phase / group-delay plots, minimum-phase EQ** | The optimiser is magnitude-only by contract, and the biquad budget is spent on magnitude. Phase is *stored* per channel, so nothing is lost - only not drawn | `<run>/<chan>/fr.csv` carries `phase_deg,group_delay_ms`; `TransferFunction.with_minimum_phase` exists in the library | A target curve that cannot be met in magnitude alone, demonstrated on a fixture |
| **Harmonic-distortion / non-linearity measurement** | A second signal chain: separate level discipline, harmonic extraction, its own QC verdicts and goldens, and no consumer in a room-correction plan | measure with an external generator + analyser | A head-room decision that needs distortion (not level) as its bound - plausibly with `mini-lu3.10` |
| **Free-form filter GUI** (REW's EQ editor, MSO's editor) | A GUI editor is a second source of truth for a plan, and a second validator. ADR 0002's whole point is that exactly one thing decides what a preset holds | the plan document is the editor: hand-write `plan.toml` and `minirew xml write --plan plan.toml`; worked example `tests/golden/minidsp/plan.toml` | An edit that cannot be expressed in a plan at all (not "awkward in a plan" - impossible) |
| **FIR filter design** | The Flex HT gives 10 biquad slots per output; FIR would be a second chain, second limits, second goldens, and would invalidate the slot-accounting in ADR 0002 | biquads within `optimizer.*`; the device's own FIR (if a future target has it) would need its own map + ADR | A vendored preset that *uses* FIR slots, so their encoding stops being speculation |
| **Arbitrary sample rates / sample formats** | Delay words in a preset are whole samples **at 48 kHz** (ADR 0001 D3), which is the only rate the vendored evidence supports; a second rate means re-deriving the codec, the sweeps and the QC thresholds | 48 kHz float, `audio.samplerate` exists but anything else is unsupported and unproven | A real preset at another rate, with its delay words explained (the same way the 48 kHz ones were) |
| **Surround phase tuning, per-seat EQ windows, output-matrix authoring** (`Out_Mixer_*`, `BM_Mixer_*`, `*_pol`) | The encodings are *undetermined* - every mixer cell is `00000000` in all three vendored presets and the status words beside them are not a function of the cells (ADR 0001 D8, ADR 0002 D6). Writing them is guessing with a room attached | the LR4 crossover pair + `BM_DGain` is how the recorded rig does bass management, and it is reproduced exactly | A vendored preset with a non-default matrix, delay-per-seat or polarity arrangement - at which point it becomes a ticket, not a guess |
| **Binaural / headphone EQ, other mic families, multi-capsule arrays** | The calibration reader handles the UMIK `.txt`/`.cal`/`.csv` shape and records serial, `Sens Factor` and `AGain` in the run manifest; a second mic family is a second parser plus a second trust story, and a wrong sensitivity is a wrong SPL everywhere | `mic.calibration_path` with a UMIK-family file (the vendored `mic/7103798*.txt` are the fixtures); a manually measured sensitivity as a flat correction | A user with a different interface/calibration format who cannot express it as a flat offset |
| **Non-miniDSP targets** (Dirac, Audyssey, miniSHARC, DDRC-24, a second miniDSP model) | The word map, the inverted `bypass` polarity, the 10-slot budget, the `-10 dB` `BM_DGain` arithmetic and the LR4 pair convention are all *device-specific evidence*, not portable design | the plan format is device-agnostic on purpose (`[[channel]]` intents), so the engine's output survives a port | A second device, a vendored preset set for it, and an ADR of its own - the Flex HT's took three tickets of spike work to pin down |
| **Competing with the device driver** (USB control, input-source switching on the box) | The daemon already owns that path; duplicating it means owning a moving target (see `mini-yyl.6`) | XML in, XML out; load it in the vendor console (today) or through the daemon once `mini-yyl.6` lands | `mini-yyl.6` decides that direct control is the right call - that ticket owns the answer, not this one |
| **PDF report generation** | `report.html` is print-styled and prints to PDF from the browser; a renderer of our own is a font, a layout engine and a second definition of what a report contains | `minirew report --format html` (or the `/plots` endpoints) and "Print → Save as PDF" | A deliverable that must be a PDF *byte-for-byte* on a machine with no browser |
| **Reading MSO's exported biquad *coefficient* text** (`b0=…, b1=…`) | The preset is the container: MSO's filters are already inside it as `type="adv"` slots, reproduced bit-for-bit, and `xml inspect` shows them as *imported (coefficients authoritative)* while `xml write` keeps one and warns when it overwrites one. The *freq/Q/gain* text is read (`read_rew_peq_file`, which is what `report --check` re-imports); a second reader for raw coefficients would be a second, weaker path into the same slots | load the preset and let `xml inspect` / `xml diff` read the slots, or set the slot with `xml write --plan` | A vendored preset whose filters demonstrably did not come from the device, so the text is the only copy |

**Not in that table, on purpose:** the head-room *calculator* (`mini-lu3.10`), on-device preset
management (`mini-pep.7`), the control path (`mini-yyl.6`). Measurement history in the UI
(`mini-pep.4`) was in that sentence until it landed as the store - the index, the presets, the
diff and the retention policy in [docs/data-store.md](../data-store.md).
Those are open work with tickets, not non-goals; the distinction is the one
[docs/parity.md §5](../parity.md) already draws between `open` and `deliberately not`.  REW-
measurement import was in that sentence until `mini-lu3.9` landed it as
`minirew optimize --from-rew`: reading somebody's measurements is scope, and now it is built.

## Decision 3 — the settings budget: a new knob must replace or default an old one

**Rule.** A user-facing setting may be added only if it does one of these three things:

1. **replaces** an existing setting (the count goes down, or stays level and the retirement is
   named in the same commit);
2. **defaults** an existing one - i.e. it is a *value* of a key that already exists, or the
   behaviour is folded into a default so no new key is needed (the common case: "make the
   derived answer good enough that nobody needs to override it");
3. **is justified by an amendment to this ADR** that states, in writing, what it costs (which
   second code path, which new test), which knob or behaviour it makes unnecessary, and which
   step of Decision 1's sentence it is needed for.

**Placement order.** A setting is introduced at the *lowest* surface that can carry it, never the
most visible one:

```
better default  →  derived from data already measured  →  rig key  →  config key
                 →  CLI flag  →  API field  →  web-UI control
```

A UI control is the most expensive place for a setting (it is the one users remember) and the UI
therefore exposes what the model already has and grows none of its own. Every step down the list
costs roughly an order of magnitude more in docs, tests and future confusion, which is the
reason it is ordered that way.

**Hygiene for anything that survives.** Every setting must: have a default that is right for the
reference rig (Decision 4); be documented once, in the file that owns its family
(`configs/minirew.example.toml` for config keys, `rigs/ht52.toml` for rig keys,
`docs/cli.md` for flags, `docs/api.md` for API fields); be refused if unknown - an unrecognised
key is an error, not a typo nobody notices; and have an assertion somewhere (test, golden or CI
check). A knob with no assertion is a knob that rots.

**The ratchet.** `tests/test_settings_budget.py` measures the seven counts above from the code and
fails when one grows, printing this ADR's path and the three options - so "we did not really add a
setting" is not available: the number moves or the rule is followed. The same file checks that the
ADR states the counts it is enforcing, that its defaults table is the live defaults, and that every
`deliberately not` row in [docs/parity.md](../parity.md) is argued for here. Being under the number is
fine and expected - most features should add **zero**, and a feature that nets *minus* one is the
kind this project wants.

### Amendment (`mini-lu3.8`) - ten flags for the last clause of Decision 1's sentence

`minirew verify` was a remote stub. It is now the closed loop the scope sentence asks for in its
last clause - *"and verify the result by re-measuring"* - which means: apply the plan, measure the
room again, score plan against measurement, decide accept/refine/stop, and refine until the gains
plateau. The local half needed ten flags:

| flag | why no lower surface could carry it |
| --- | --- |
| `--post-session` | the re-measurement *is* the input; nothing measured earlier can derive it |
| `--preset-loaded` | the honesty gate: no code can see that a preset went into the box, so the operator says so and a real backend may be re-measured |
| `--plan` | verify a plan the operator already has, instead of fitting a new one |
| `--max-passes` | a loop needs a bound the operator can lower on the day (default 3) |
| `--budget-seconds` | the same for wall clock, because a pass is a sweep set (default 120 s) |
| `--min-gain-db` | where the plateau is: a room question, not a code question (default 0.25) |
| `--band-max-db` | the per-octave-band bound, which defaults to 4x the RMS tolerance and only needs saying for a room with one bad band |
| `--out`, `--template`, `--no-plots` | artefact parity with `optimize`: the same three names carrying the same three meanings, on the command that produces the same four artefacts |

**What it costs.** A second path in `cmd_verify` (local loop vs `--remote`), `src/minirew/verify.py`
as a module, `tests/test_verify.py` for the parts, `tests/validation/test_closed_loop.py` for the
loop on corpus rooms, and a section of [docs/cli.md](../cli.md).

**What it defaults or replaces.** No new config keys and no new rig keys: every acceptance number
comes from `[optimizer]` already (`target_tolerance_db`, `null_max_hz`, `null_max_depth_db`,
`cut_only`), and the loop's own bounds have defaults that need no configuration. The first draft of
the command also had `--root` and `--stamp`; both were dropped before merge because a better
default made them noise - re-measurements land next to the run they verify, and a plan stamps
itself with now. This is the ratchet working: ten flags, not twelve.

**Which step of Decision 1's sentence needs it.** The last one. Without a re-measurement the tool
stops at "here is a plan", which is the half of REW + MSO that everyone can already do.

### Amendment (`mini-lu3.9`) - four flags for a measurement somebody else already made

Decision 1's sentence starts at *measure*, and every path into the optimizer assumed the
measurement was ours. A room that already has REW exports - which is every room that has ever
used REW - had to re-measure to get a plan. Four flags:

| flag | why no lower surface could carry it |
| --- | --- |
| `optimize --from-rew DIR` | the source itself. No config key can mean "this folder of text files is the session", and deriving it - "any directory argument is a folder of exports if it has no `manifest.json`" - would turn a typo in `--session` into a silently different plan |
| `optimize --rig` | whose channel and mic-position names the file names map onto. `--rig` already means this on every other command that needs a rig; `optimize` did not have it because a session carries its own. A `--channel-map`/`--seat-map` pair was the first draft and is now a sidecar file (below), which is not a flag at all |
| `optimize --rew-align arrival\|none` | REW's timing note is only comparable between files measured against the same acoustic reference, and only the operator knows whether they were. Measured on the vendored exports: mean seat coherence 0.93 aligned, 0.87 unaligned, 0.71 with the note applied with the wrong sign - so the choice is real, and the default (`arrival`) is the one the fixtures support |
| `merge --rew-out DIR` | the way back out. A merged curve handed to REW or MSO as a measurement, not a CSV: `--export` writes minirew's own shapes, which REW cannot open as a measurement |

**What it costs.** `src/minirew/parsers/importers.py` (codec, name mapping, folder import,
writer), a REW-import path beside `plan_from_session` in `src/minirew/report.py`, four branches
in `cmd_optimize`/`cmd_merge`, `tests/test_parsers_rew.py` and `tests/test_optimizer_from_rew.py`,
a REW step in `scripts/ci/optimize_check.sh`, and sections of
[docs/cli.md](../cli.md) and [docs/optimizer-report.md](../optimizer-report.md).

**What it defaults or replaces.** No config keys and no rig keys: smoothing, the fit bounds, the
crossover and the sub-pair search all come from `[optimizer]` and the rig as already written, and
the seat merge is the same `merge_measurements` a session uses. Two flags that were in the first
draft are not in this one: `--rew-map FILE`, replaced by the `rew-map.json` sidecar the folder
carries itself (a mapping is a property of the measurements, not of the invocation), and
`--rew-pattern GLOB`, defaulted to `*.txt` because REW writes `*.txt` and anything else in the
folder is skipped with a stated reason. That is the ratchet working: four flags, not six.

**Which step of Decision 1's sentence needs it.** The first one, plus the fact that the customer
already has the measurement. What an import cannot do is the last step - *verify by
re-measuring* - because an exported response has no SPL reading and no impulse response, which is
why the plan it produces says so in its own notes instead of leaving the gap to be discovered.

### Amendment (`mini-yyl.6`) - one command for the control path, and one variable to point it

[ADR 0004](0004-minidsp-transport.md) answered the transport question. Its answer - the preset file
stays the contract, the minidsp-rs daemon is the transport, live writes stay behind a gate - needs
exactly two things in the user-facing surface, and the ticket's own acceptance criterion names one
of them:

| new surface | why no lower surface could carry it |
| --- | --- |
| `minirew device probe` / `minirew device push` (one command, `device`) | "what is attached, and what can it be driven as" is not derivable from anything minirew already knows - the answer lives in the daemon - and the answer decides whether a session is finishable at all. A rig key or config key could not carry it because it is a *question*, not a setting; a web-UI control is the last place a hardware diagnostic belongs. The alternative was "document the upstream CLI and write nothing", which is the fallback the ADR keeps alive by printing those very commands from `push --dry-run` |
| `$MINIREW_MINIDSP_URL` (one environment variable) | where the daemon lives is a property of the machine, not of the invocation or the rig: the packaged daemon owns `/tmp/minidsp.sock`, a container or a second box does not. Lower surfaces fail on the evidence: a rig key would put a host in a rig document that is otherwise all acoustics, and a config key would be one more key in a file that is copied between machines. A default carries the common case - the socket if it exists, otherwise loopback - so most operators set nothing |

**What it costs.** `src/minirew/device.py` (client, identity classification, payload builder, the
write gate), two error types, two subcommands in `cli.py`, a fake daemon and three test modules
(`tests/test_device_transport.py`, `tests/test_device_payload.py`,
`tests/test_minidsp_transport_evidence.py`), a vendored upstream map in `data/upstream/`, and a
section here and in [docs/cli.md](../cli.md).

**What it defaults or replaces.** Zero config keys, zero rig keys and zero web controls. The counted
flag total moves **249 → 254** and every one of those five is an inherited global
(`--json`, `--remote`, `--token`, `--timeout`, `--help`) that the ratchet charges each top-level
command for; the command's own flags (`--url`, `--device-index`, `--dry-run`, `--apply`, `--out`,
`--template`, `--plan`) live on `device probe`/`device push`, where `xml write`'s `--template` and
`--plan` have always lived - so the counting level does not see them and neither does a user who
types `minirew device --help`. `--dry-run` is not a new idea either: `xml write --dry-run` already
means "check and report, write nothing", and `device push` keeps that meaning.

**What it deliberately did not buy.** A verb that touches the box. `--apply` exists in the parser and
refuses with exit 2, because a flag that is honest about being gated is a decision and a hidden
switch that works is not. Writing to the device is therefore *open* work with a decision
(`docs/parity.md`'s row for it stays `open`), not a new non-goal - and Decision 2's rows are
unchanged, including the one that refuses a second device model: `device probe` says
`not_a_flex_htx` and stops rather than planning for hardware this repo has no evidence for.
(The identity behind that row was corrected after the amendment to
[ADR 0004](0004-minidsp-transport.md): the rig is a Flex **HTx** at `hw_id 32 / dsp_version 115`,
so the second model this repo has presets for and no transport evidence for is the Flex **HT**,
`31 / 113`.)

**Which step of Decision 1's sentence needs it.** The last one, *"and verify it by
re-measuring"* - the clause `minirew verify` currently covers by asking the operator to promise the
preset went in (`--preset-loaded`). Until a push is enabled that promise is still the only
mechanism, which is exactly what the amendment is spending one command on: the path that will make
it unnecessary.


### Amendment (`mini-pep.4`) - one setting for the store, and the commands that read it

Decision 1's sentence ends at *verify the result by re-measuring*, and the ticket after it is
the one that asks what the result was **last month**. A preset with nowhere to live and a stack
of run directories with no notes, no diff and no retention policy are the same gap seen from two
sides: the rig's history was a directory listing.

One server setting joins the budget, and it is the lowest surface that can carry the store:

| setting | why no lower surface could carry it |
| --- | --- |
| `api.data_dir` | the index, the preset versions, the mic calibrations and the target curves are *shared by every rig and every run*, so no rig key and no config leaf can own them; derived from `root` it would be swept by `rm -rf runs`, and derived from nothing it would be a path in six places. Its default (`$XDG_DATA_HOME/minirew`, else `~/.local/share/minirew`, else `/var/lib/minirew`) means the key is normally unset, and an unwritable default falls back to `<root>/.history` with a warning rather than refusing to measure |

`history` is one new command (`list`, `show`, `note`, `diff`, `prune`, `stats`) and two net
flags on the flag count: the shared pair `--kind`/`--data-dir`, plus the per-subcommand ones
that carry a decision nothing else can (`--since`, `--until`, `--search`, `--limit`, `--note`,
`--table`, `--tolerance`, `--fail-on-change`, `--keep-days`, `--keep-last`, `--apply`, `--force`).
All of it is also HTTP, because the console panel is the same calls; none of it is a *tuning*
knob, and the rig-document count is unchanged.

The console gains **eight** controls, and every one of them is a question rather than a setting:
kind, since, search (which rows to show), left and right (which two to compare), the note field
(what to say about a row), and the two retention numbers the store already defaults to. The
first draft also had an "only what changed" checkbox on the diff; it is gone, because the diff
already labels every row `same` / `drift` / `changed` and a filter for a labelled column is a
second way to lie. That is the ratchet working: eight controls, not nine.

**What it costs.** `src/minirew/history.py` (store, index, migrations, scanners, retention),
`src/minirew/compare.py`, `src/minirew/server/history.py` (and the preset, calibration and
target stores in `src/minirew/history.py`),
`tests/test_history_store.py`, `tests/test_compare.py`, `tests/test_server_history.py`,
`tests/test_cli_history.py` and [docs/data-store.md](../data-store.md).

**What it defaults or replaces.** No new rig keys and no new config-file keys. The retention
defaults (keep the newest 10 per kind, protect noted / referenced / unfinished) are defaults, not
settings; `--root` keeps its old meaning and gains `<data>/runs` only when it was not given;
`POST /api/optimize`'s new `template_preset` field *replaces* a template somebody had to copy
onto the server's disk by hand.

### Amendment (`mini-lu3.10`) - five settings for the arithmetic the user kept doing by hand

The user's notes re-derived the same sum over and over: satellites 10 dB down for bass
management, the LFE mixed 10 dB low, MSO's sub trims of -9.30/-5.09 *plus* that +10 dB, PEQ
cuts buying head-room and boosts spending it, the device's own output gain on top. Every one of
those numbers is already in `tests/fixtures/expected.json`; what was missing was the addition,
and a plan with no addition behind it is a preset whose level nobody predicted.

Decision 1's sentence ends at *write the Flex HT preset*, and ADR 0002's whole argument is that
the writer refuses rather than guesses. A writer that cannot say what a plan does to the level on
each output is guessing about the one thing a clip is: so the budget joins that step, and these
are the five settings it needs.

| setting | why no lower surface could carry it |
| --- | --- |
| `headroom.mode` | the ticket is "warn/refuse below margin", and which of the two a given operator wants is a policy, not a derivation: the vendored rig's own preset *warns* (its rear sub is +6.9 dBFS at full scale, which is what a 5.2 gain structure does when every channel is flat out) and must still be writable |
| `headroom.margin_db` | the configured margin the ticket asks a plan to restore. No recorded rig number for it - `expected.json` records trims, corners and delays, and stops short of "how much room do you want" - so it is asked for, defaulted to 6 dB (the reserve a digital chain likes, and the same order as the 12 ms delay reserve already in Decision 4) |
| `headroom.refuse_margin_db` | a refusal needs a second, stricter number than a warning or every warning is a refusal; defaulting it to 0 dBFS means "refuse what would actually clip", which is the only refusal this project is willing to make on the operator's behalf |
| `headroom.correlation` | the honest answer to "will it clip" is two answers: five bass feeds in phase is +4.0 dB, the same five uncorrelated is -3.0 dB (`docs/bass-management.md` §6 publishes both). Which one a room should be graded against is a room question, and the only other choice - publishing one number and letting the reader guess which - is how a tool gets distrusted |
| `headroom.reference_dbfs` | what one input channel can present. 0 dBFS is the worst case the ticket names; an operator with a hot pre-amp needs to say so, and deriving it from anything measured is impossible because no measurement in a session goes through the Flex HT's input |

**What it costs.** `src/minirew/minidsp/headroom.py` (the budget engine, the three readers -
plan, `plan.json`, preset - and the adjustment list), its wiring in
`config_write.signal_path_budget` and `WriteReport.headroom`, the `headroom` block of
`plan.json`, three flags on `xml write`, `tests/test_minidsp_headroom.py`, and
[docs/optimizer.md](../optimizer.md)'s worked example.

**What it defaults or replaces.** It *defaults* two numbers that already exist rather than
giving them a second home: what the bass-management stage costs and what the LFE is owed are read
from `[bass_management] gain_db`/`lfe_offset_db`/`lfe_through_bm_gain`, because a budget that
carried its own copy of the LFE rule could disagree with the crossover plan that spends it. The
clip point (0 dBFS), the reference level a seat is calibrated to (-20 dBFS), the device's 0.1 dB
step and its trim floor are constants in the module, not keys: they are properties of the box and
of one convention, not opinions. No rig keys, no serve settings, no UI controls, and no new
command - the budget is a block in an artefact that already exists and three flags on a command
that does.

**What it makes unnecessary.** The hand arithmetic. `docs/optimizer.md` now carries the worked
example once, the calculator reproduces it in `tests/test_minidsp_headroom.py`, and every place
that used to say "remember that the sub trim owes the LFE +10 dB" can point at a number in
`plan.json` instead.

### Amendment (`mini-lu3`) - two keys and two flags so the plan and the delay table agree

The epic's deliverable is one plan per room - PEQ, delays, trims, bass management, a predicted
post-EQ curve - and its regression bar is the numbers recorded in the reference rig's notes,
including a time alignment done *relative to the left channel*. `minirew delays` could be told
that (`--reference L`); `minirew optimize` could not. It called the same `extract_delays`, with
the library default: the first output to arrive becomes the zero point. On the reference rig's
geometry that is the centre channel, so the plan every ticket after `mini-lu3.2` graded itself
against was built on a convention nobody had chosen, and `docs/quickstart.md` §7 - "you do not
have to feed these numbers anywhere: `optimize` runs both steps itself" - was true about the
arithmetic and false about the convention. The difference is a constant on every output, which is
exactly the kind of difference a plan should state rather than embody silently.

The placement order was walked before spending it. A better default fails: "the earliest arrival"
is already the derived default and cannot be made to mean "L" on a rig where L is not first, and
shipping `reference = "L"" would hard-wire one room's choice into every other room's plan. A rig
key fails on the evidence: the rig file is geometry and sweeps, and the reference speaker is a
convention about the *answer*, not a property of the speaker. So it lands at config, with the
override flags the operator who is comparing a delay table and a plan in one sitting needs:

| new surface | why no lower surface could carry it |
| --- | --- |
| `delays.reference` | which output is the zero point is an operator's convention - the recorded rig's notes name `L`, REW makes you click one, and nothing measured derives it. Default `none` keeps the derived answer (earliest arrival) and the plan now *says* it used the fallback (`timing.reference_source`) |
| `delays.headroom_ms` | the reserve on that output, needed because Flex HT delay words are unsigned. It already existed as `delay.DEFAULT_HEADROOM_MS` (12 ms, the recorded rig's own reserve, Decision 4); this gives the rig that needs 20 ms a place to say so instead of a flag on every invocation |
| `optimize --delay-reference CHANNEL` | the flag `minirew delays --reference` already has. Without its twin on `optimize` the two commands could be given different conventions, which is how a plan and a delay table for one room disagree by 0.9 ms on every output |
| `optimize --delay-headroom-ms MS` | the twin of `delays --headroom-ms`, for the same reason: one comparison, one shell |

**What it costs.** A `[delays]` section in `src/minirew/config.py`, two arguments on
`plan_from_session` (with the config as their fallback, so `report`, `verify` and the API inherit
the committed convention without growing flags of their own), a `timing` block in `plan.json`
(`minirew-timing/1`: reference, seat, reserve, who named what, the merged pair's applied delay),
a `## Time alignment` section in `report.md`, two fields on `POST /api/optimize`, two branches in
`cmd_optimize`, `tests/test_optimizer_epic_acceptance.py`, and sections of
[docs/delay-alignment.md](../delay-alignment.md), [docs/optimizer-report.md](../optimizer-report.md),
[docs/cli.md](../cli.md) and [docs/api.md](../api.md).

**What it defaults or replaces.** The reserve *defaults* the existing constant
`delay.DEFAULT_HEADROOM_MS`, so `AppConfig().delays.headroom_ms` is the recorded 12 ms and
`tests/test_settings_budget.py`'s existing reserve assertion still passes unchanged. Zero serve
settings, zero rig keys, zero web controls, zero new commands. Two flags that were in the first
draft are not in this one: `--delay-mode`/`--delay-threshold-db`, because the arrival picker is a
diagnostic an operator tunes while looking at one run's impulse responses - which is precisely the
moment `minirew delays` exists for - and not a house convention to commit to a file.

**What it makes unnecessary.** Re-running `minirew delays` to check what a plan's delay column
means, and the sentence in every doc that had to say "the plan times to the first arrival" next to
the quickstart step that said "name `L`". It also makes the epic's regression bar reachable from
the plan itself: `optimize --delay-reference L` on a session synthesised from the recorded offsets
reproduces the recorded delay table, which is what
`tests/test_optimizer_epic_acceptance.py` now pins.

**Which step of Decision 1's sentence needs it.** *"per-channel delays and gains"* - the clause
whose numbers are meaningless until something says what they are relative to.

### Amendment (`mini-pep.7`) - four controls for the box itself

`mini-pep.7` spends **four web-console controls** (43 -> **47**), and nothing else: the two
numbers that could have moved and did not - CLI flags and environment variables - are explained
below, because "the count did not move" is itself a fact worth recording.

The ticket is the on-device control surface: master gain and mute, preset recall, the active
preset's name, the input source, and the preset's input/output labels. [ADR
0004](0004-minidsp-transport.md) Decision 6 already required the API endpoints and asked that
every mutating one be mirrored in the CLI; this spends the *last* rung of the placement order on
the same five things, and only on five things.

| new surface | why no lower surface could carry it |
| --- | --- |
| `#device-gain` (number, -127..0) | the live master gain is not a house convention and has no default to improve: it is the value the box reports right now, and the only way to hold it at a lower rung would be a config key that silently fights the remote. `minirew device master --gain=` is its twin, as the flag row above has argued for every pair before |
| `#device-preset` (select) | the slot list comes from the box, so it cannot be typed into a file; the select *is* the evidence - on a Flex HT it holds the slots `GET /devices/{i}` reports and nothing else |
| `#device-preset-name` (text) | the box has no names, only numbers, so the name is minirew's own book (`data/device.json`'s slot map). Nothing lower can carry it: it is not a default, it is a label for one slot of one box |
| `#device-source` (select) | the selectable list is upstream's `Source::mapping` row, which is empty for a Flex HT - and the disabled select with the reason beside it is the point of the control, not an absence of one |

**What it costs.** One fieldset in `index.html` and a section of `ui.js` that makes three GETs
(`/api/device`, `/api/device/presets`, `/api/device/labels`) and four PATCHes (`master`,
`presets`, `sources`, `labels`) and no decisions of its own; one method on the API client
(`api.patch`, which the browser needed and `minirew.remote` did not); the rule that a refusal is
shown as the server's own sentence plus the command it would have sent, which is what the 403
carries. No second code path: the panel calls the same endpoints `tests/test_server_device.py`
already pins against the fake daemon.

**What it defaults or replaces.** Nothing, and it does not need to: a live device read is not a
setting, and none of the four holds a value between page loads. Zero config keys, zero serve
settings, zero rig keys, zero commands, zero environment variables. **The CLI flag count does not
move**, because `cli_flags()` counts long flags per top-level subcommand and `minirew device`
grew sub-*sub*commands (`device status`, `device preset`, `device source`, `device master`,
`device label`) under a command that already existed - which is also why five new subcommands left
the command count at 24. The 258 is honest at its own level of measurement, and this paragraph is
the record that the device surface lives one level below it.

**Which step of Decision 1's sentence needs it.** The last clause - *"...and the box it lands
on"*. Every other panel in the console is about files minirew made; this is the only one about
what the hardware says back, and ADR 0004's whole argument is that minirew must say that plainly
(including "I cannot change your input") rather than offer a control that writes a silent zero.

Decision 6's rule that the UI "grows no knobs of its own" is kept in the strict sense: every
control writes a field the daemon's own JSON already names - `master_status.volume`, `.mute`,
`.preset`, `.source` - or a field of the stored preset file (its labels), which is minirew's own
data and the one rename that needs no box, no gate and no permission.

### Amendment (`mini-hv3.2`) - one command that asks a question instead of setting a value

This one spends **one command** (24 -> **25**) and **eleven counted flags** (258 -> **269**), and
spends them on the opposite of a setting: a command that writes nothing, stores nothing and
changes no default, whose entire output is the state of the machine it was run on.

Until now the answer to "is this box ready to measure?" was a document plus a failure. The
quickstart's troubleshooting table listed the same dozen symptoms this command now checks -
`libportaudio2` missing, a device name that matches nothing, a calibration file on the other
machine, the udev rule not installed, the wrong token - and every one of them was discoverable
only by running a measurement and reading what came back wrong. That is the cost the budget is
supposed to prevent: not a knob, but a first run that fails in a way the tool already knows how
to explain.

| new surface | why no lower surface could carry it |
| --- | --- |
| `minirew doctor` (one command) | it is a *question*, not a setting, and the placement order has no rung for questions - the same reasoning `mini-yyl.6` used for `device probe`. The alternative it replaces is documented already and did not work: read [docs/quickstart.md §13](../quickstart.md) and guess which of its rows applies |
| `--strict`, `--only CHECK`, `--list-checks` (2 of them are new words) | `--strict` already means "a warning is a failure" on `xml diff`, and `--only`/`--list-checks` select which rows print. None of them can live lower: they decide *how the answer is graded and printed*, which is a property of the invocation, not of the machine, the room or the rig - a config key would make `doctor` disagree with itself depending on whose checkout it was run in, which is the one thing a diagnostic must not do |
| `--rig`, `--profile`, `--root` (existing spellings, reused) | the question has to be asked about the rig and the store a real run would use, so the command takes the same three flags every rig-reading command already takes. Nothing new is named |
| `--json`, `--remote`, `--token`, `--timeout`, `--help` (inherited globals) | the ratchet charges each top-level command for the globals it inherits; `doctor` uses `--json` (the row shapes are a machine contract) and reads `--remote`/`$MINIREW_REMOTE` as *one of its checks* without becoming a client of it |

**What it costs.** `src/minirew/setup_checks.py` (eleven checks, each a function of one
context object that carries its own `/sys`, `/dev`, `/etc/udev/rules.d` and environment - which
is what makes a missing udev rule or a full disk testable on a machine that has neither),
`cmd_doctor` in `cli.py`, a step in `scripts/ci/test.sh` that runs the command on a runner with
nothing attached, sections in [docs/cli.md](../cli.md),
[docs/quickstart.md](../quickstart.md) and [docs/deployment.md](../deployment.md), and
`tests/test_setup_checks.py`.

**What it defaults or replaces.** Zero config keys, zero serve settings, zero rig keys, zero
environment variables and zero web controls: it reads the config, the rig, the store and the
token exactly as the commands that use them do, and resolves the same four-way rig precedence
rather than inventing a fifth. Two of its flags replace existing behaviour in the sense the rule
asks for: `--only` replaces "run all of it and grep", and `--strict` replaces the CI idiom of
parsing `--json` in a shell to decide whether a warning is allowed. The eight remaining counted
flags are the inherited globals and the three borrowed rig spellings.

**Which step of Decision 1's sentence needs it.** Its first words - *"Measure every output of a
5.2 miniDSP Flex HT rig with a UMIK on a Linux sound card"*. Every clause after that assumes the
sound card, the microphone, the calibration file and the DSP are all present and permitted to
speak; nothing in the pipeline can report on the room until they are, and until now the only
instrument for that assumption was a failed sweep.

## Decision 4 — the shipped defaults, and where each one comes from

These are the defaults a fresh `minirew` ships with, i.e. what `AppConfig()` /
`DEFAULT_SWEEPS` / `rigs/ht52.toml` produce with no config file at all. The provenance column
names the recorded rig's choice from
[`tests/fixtures/expected.json`](../../tests/fixtures/expected.json) where the rig made one; the
five rows where our default deliberately differs are in Decision 5's table, not hidden here.

| setting | default | lives in | why this number |
| --- | --- | --- | --- |
| satellite sweep | log sweep **100 Hz – 20 kHz, 6.0 s**, 50 ms lead, 300 ms tail, 5 ms fade | `signals.DEFAULT_SWEEPS["satellite"]` | the band starts at the crossover corner, so a satellite is never asked to reproduce bass it does not have; 6 s puts the tail comfortably past the 0.4 s analysis window |
| subwoofer sweep | **10 – 150 Hz, 8.0 s**, 500 ms tail | `DEFAULT_SWEEPS["sub"]` | straddles the crossover region on both sides - the band the multi-sub fit works in |
| full-range sweep | **20 Hz – 20 kHz, 8.0 s** | `DEFAULT_SWEEPS["full"]` | for a rig whose mains are full-range |
| sweep level | **−20 dBFS peak** | `SweepSpec.level_dbfs` | headroom for a cascade of ten outputs and a hot sub; QC flags `clipped` and the rig backs off `clip_retry_step_db = 6.0`, up to `max_clip_retries = 2` |
| sample rate / block | **48 kHz / 256** | `audio.*` | the only rate the preset word map is proven against (ADR 0001 D3) |
| smoothing (fit band) | **1/6 octave** (`--smoothing`, `[target] smoothing`) | `AppConfig.target.smoothing`, `PeqLimits.smoothing` | fine enough to see the ±3 dB room features the null rule protects, coarse enough that a 10-slot plan is not asked to chase a 1/12-oct wiggle it cannot fix |
| smoothing (stored curves) | **1/12, 1/6, 1/3** | `[mic] smoothing`, rig `smoothing` | a report should not force one resolution after the fact; the fit still happens at 1/6 |
| SPL weighting / weight | **C, slow** | `[mic] weighting`, `time_weight` | matches how the recorded levels were read (an absolute SPL with a mic calibration file) |
| SPL target | **75.0 dB per speaker** | `Speaker.spl_target_db` | see Decision 5 (the recorded rig used 68 dB) |
| target curve | **`kind = "harman"`** - a Harman shelf with **+6 dB bass lift** | `target.kind`, `target.harman_target()` | the recorded rig's own words: *"I use the Harman curve (which boosts bass by 6db)"*; `harman_target()` matches the vendored `target/harman_target_curve.txt` to <0.05 dB, pinned by a test |
| EQ policy | **`cut_only = true`** | `[optimizer] cut_only` | the rig's MSO export is all cuts, each exactly −6.0 dB, and its satellites carry *no* PEQ for head-room; boosts are available (`--no-cut-only`) but are not the default |
| filters per output | **10** | `optimizer.max_filters_per_output` | the Flex HT's slot count, minus nothing - the device's own ceiling binds an override (ADR 0002) |
| head-room budget | **18.0 dB summed boost per output** (`max_total_gain_db`), 36.0 dB summed cut | `[optimizer]` | one number, one place; `xml write` *refuses* a plan over it rather than letting a limiter eat the correction |
| filter ranges | 20 Hz – 8 kHz, **−12 to +12 dB**, Q 0.1–20 (fitter ceiling 10), 0.5 dB step | `[optimizer]` | the device's vocabulary; `min_useful_q = 2.0` and the null rule (`≤300 Hz`, `≤12 dB`) stop the fitter buying a deep narrow notch that is a measurement artefact |
| fit tolerance / give-up | 1.5 dB tolerance, give up past 18.0 dB, **1.5 s per channel** | `[optimizer]` | a plan must be produced interactively, and a room that needs more than 18 dB of correction has a placement problem, not an EQ problem |
| multi-sub bounds | **±20 ms, ±12 dB** relative | `optimizer.multisub.DEFAULT_DELAY_BOUND_MS`, `DEFAULT_GAIN_BOUND_DB` | MSO's working range; reproduces the recorded pair's 11.78 ms / 4.21 dB |
| delay head-room | **12.0 ms** on the reference speaker, `offset-mode = headroom`, whole samples | `[delays] headroom_ms`, defaulting to `delay.DEFAULT_HEADROOM_MS` | the recorded rig's reserve, forced by unsigned device delays; the reference *speaker* is Decision 5's fifth row |
| crossover | **100 Hz, Linkwitz-Riley 4th order (LR4)**, per-channel overrides available | `[bass_management] crossover_hz`, `family`, `order` | the calibrated preset's `LRLPF_4`/`LRHPF_4` pair at 100 Hz on every satellite and both subs |
| centre corner | **80 Hz** | `bass_management.center_hz` | see Decision 5 (the calibrated preset moved C to 100 Hz too) |
| bass-management gain | **−10.0 dB** on managed outputs, LFE offset **+10.0 dB**, `lfe_through_bm_gain = true` | `[bass_management]` | the rig's own arithmetic: `BM_DGain = -10` per managed output, so the LFE's −10 dB cancels and the sub trim owes nothing extra |
| signal-path budget | mode `warn`, margin **6.0 dB**, sums `uncorrelated`, source **0 dBFS** | `[headroom]` | the rig's own gain structure, budgeted: five bass feeds at −10 dB, an LFE mixed 10 dB low and MSO's sub trims are all in `expected.json`; the margin is the one number in that arithmetic nobody recorded, so it is asked for rather than assumed (see `docs/optimizer.md`) |
| IR window | 0.4 s length, 2 ms pre-roll, 20 dB arrival threshold | rig keys | the deconvolution contract in `docs/delay-alignment.md` |
| QC thresholds | `min_snr_db = 20.0` | rig | below that a curve is a floor, not a response |
| runs / artefacts | `runs_root = "runs"`, `plan.json` + report + REW text + XML | `runs_root` | a run directory is the audit trail; `report --check` re-imports the REW text so an artefact cannot lie |
| logging | `WARNING`, text | `[logging]` | stderr only, so `--json` stays parseable |
| API | `127.0.0.1:8080`, bearer token required off-loopback | `[api]` | a LAN control surface, not a public endpoint |

## Decision 5 — the five places our default is *not* the recorded rig's choice

`tests/fixtures/expected.json` is the regression target, so a difference between it and a shipped
default must be stated, reasoned and reversible. There are five, and each is reversible with data
rather than a new flag.

| key | recorded rig | shipped default | why we ship what we ship | reproduce the rig exactly |
| --- | --- | --- | --- | --- |
| `bass_management.center_hz` | 100 Hz in the calibrated preset (80 Hz survives in the earlier `channel_and_bm.xml`) | **80 Hz** | a 80 Hz centre corner is the more common arrangement, a mixed corner is *warned about* rather than hidden, and the shipped value reproduces a documented stage of the rig instead of inventing a third | `center_hz = 100.0` |
| `layout.speakers[].spl_target_db` | **68 dB SPL** reference (`68 − measured SPL` is their trim rule), subs measured 73.3/73.8 dB | **75.0 dB** for every speaker | an absolute SPL is a property of the monitor gain and the room, not of the tool; 75 dB is a safe reference for the UMIK-2 + Flex HT pairing this repo is built around, and the *rule* - `reference − measured` - is what is reproduced, not the number | `spl_target_db = 68.0` per channel (`--target SubFront=78` style overrides exist for the subs) |
| sweep play level | **−10 dBFS pink**, Flex HT at −34 dB, for the gain stage | **−20 dBFS peak** log sweep | one notch of peak headroom keeps the sub cascade out of the clip verdict at the SPL the reference rig ran at, and clip-retry exists precisely because a level can be wrong | `--level -10` (and the Flex HT at −34 dB), as [docs/parity.md §3/§4](../parity.md) spell out |
| no PEQ on the satellites | their `doingpeq.txt` is a decision to leave the satellites alone - head-room over accuracy | cut-only PEQ designed on **every** class, within the budget | designing cuts *is* the product, and a bounded cut is a better result than no correction; the difference is one flag, not a rebuild | `minirew optimize --channel SubFront --channel SubBack` - plan the subs only, so the satellites get trims, delays and crossovers and no PEQ (this is the worked version in [docs/parity.md §4](../parity.md); `--max-filters` is global and is *not* how you silence one class) |
| the delay reference speaker | **L** - `REW/delays_by_speaker/README.md` aligns every speaker to the left channel, and the recorded table is `12 ms + offset-from-L` | **the first output to arrive** (`delays.reference = none`) | "which speaker is the zero point" is a convention, not a measurement, and the rig geometry does not vote: on the recorded layout the first arrival is not L, and a shipped default naming `L` would be one room's habit wearing every other room's rig. The fallback is now stated in the plan (`timing.reference_source = earliest_arrival`) instead of sitting inside the numbers | `minirew optimize --delay-reference L`, or `[delays] reference = "L"` in the config - which is what [docs/quickstart.md §7/§8](../quickstart.md) tells a reader who is reproducing this rig to do |

The same table is the answer to "does the default match what the user did?" - yes for
the crossover topology and corner, the target curve, the cut-only policy, the delay reserve, the
bass-management arithmetic and the multi-sub figures; and for these five rows the difference is
deliberate, priced, and one key away from identical.

## Decision 6 — the escape hatch is a document, not a knob

When the defaults are wrong for somebody's rig, the answer is **data they can write**, at the
lowest surface that works (Decision 3's order). Four documents, one validator each, no new
settings:

1. **the profile JSON** - the web console's rig store (`POST /api/profiles`, `minirew profiles`)
   takes a whole rig *document*: every `Rig` key, per-channel `sweep = { ... }` overrides
   (band, duration, level, tail), positions, groups, roles, per-channel SPL targets, notes. The
   UI's rig form is a form over that document - it is not a second settings system, and the
   validation is the same model the CLI's `--rig` uses, so a profile and a rig file cannot
   disagree. This is where "my sweep needs to be 12 s" and "my centre is a coax with its own
   corner" live.
2. **the write plan TOML** - `[[channel]]` intents: trim, delay, PEQ list, crossover, parked
   slots (`xml write --plan plan.toml`, worked example `tests/golden/minidsp/plan.toml`). This is
   the replacement for a filter editor: "I know exactly what I want" is expressible as text,
   diffable, and goes through the same clamps and refusals as a generated plan.
3. **the config file** - TOML, YAML or JSON, unknown keys refused; `minirew config` prints the
   resolved result, so "what am I actually running?" needs no UI page.
4. **the API** - every command has a remote spelling (`--remote`, `docs/api.md`), so remote use
   adds no settings of its own; precedence is flag → `$MINIREW_*` → config file.

What the escape hatch does **not** buy is an exception to a refusal. A hand-written plan is
clamped, budget-checked and read back exactly like a generated one (ADR 0002): freedom is in what
you may ask for, not in whether the tool checks it. A profile may ask for an unreasonable sweep;
it may not smuggle a preset past the head-room budget.

**And the corollary this ADR exists for:** if a power user needs something none of those four
documents can say, the fix is a new key in one of them - under Decision 3 - and *not* a checkbox
in the browser. "The web UI has no knobs of its own" is a testable claim (the control count in
`index.html` is pinned), and it is the one that keeps the parity matrix from turning into REW.

## Decision 7 — how a non-goal gets reopened, and where this ADR is checked

* A proposal to reopen a Decision 2 row is a ticket, and its description must answer the row's
  own four columns: which step of Decision 1 fails without it, what default makes it invisible in
  the common case, what it costs, and what it replaces or defaults.
* If it lands, this ADR is amended in the same commit: the row moves from Decision 2 to Decision 1
  (or to "open with a ticket"), the defaults table changes if a default did, and
  `docs/parity.md`'s row is re-graded with a link.
* If the settings ratchet fires on a legitimate addition, the amendment is the sentence in
  Decision 3's terms plus the new number in `tests/test_settings_budget.py`. That is the whole
  ceremony, and it is short on purpose: the goal is a written cost, not a bureaucracy.

---

## Consequences

* **Answerable from a file.** "Are we going to add X?" and "why is the default 75 dB and not 68?"
  are now lookups, not arguments. The parity matrix's `deliberately not` column resolves here.
* **The counts are tests, not prose.** `tests/test_settings_budget.py` pins the seven surface
  counts, checks this ADR is linked from the README and from `docs/parity.md`, and - the part the
  acceptance criterion asked for - re-derives every row of Decision 4's table from the code and
  the ones the rig recorded from `tests/fixtures/expected.json`. A default that moves without the
  table moving fails CI, which is the difference between a decision and a screenshot.
* **Cost of the ratchet.** A future ticket that genuinely needs a knob now has to spend a sentence
  saying why, and sometimes retire a knob. That is the intended tax; it is much cheaper than the
  version of this project where every feature adds one and nobody retires any.
* **Cost of the non-goals.** Somebody will want a waterfall plot. The answer is now "the IR is on
  disk, here is the four-line script, and here is the trigger that would make it in-scope", which
  is a better answer than a slow roadmap.
* **Known soft spots.** `audio.samplerate` accepts values other than 48 kHz that this ADR calls
  unsupported (a refusal, not a doc fix, is the right closure - no ticket yet, because no user
  has hit it); and Decision 2's device-family row will be tested the day a second target shows
  up, at which point the plan format is expected to survive and the word map is not.
