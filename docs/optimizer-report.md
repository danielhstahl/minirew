# The plan and its artefacts: what the optimiser hands over

**Scope.** [`src/minirew/report.py`](../src/minirew/report.py) is the end of the pipeline
(ticket `mini-lu3.6`). Everything upstream - trims, delays, bass management, the PEQ fitter,
the multi-sub search - decides *numbers*; this module turns a measured session into the things
a human reviews and a machine applies: **`plan.json`**, a **markdown** and an **HTML** report,
the **REW PEQ text**, per-channel **plots**, and - given a template preset - the **Flex HT
XML**. It runs headless, from a session directory on disk to a directory of artefacts, with no
terminal and no sound card in the loop.

It does not fit anything. Every number in a plan came from
[`spl.py`](../src/minirew/spl.py), [`delay.py`](../src/minirew/delay.py),
[`merge.py`](../src/minirew/merge.py), [`bassmgmt.py`](../src/minirew/bassmgmt.py),
[`optimizer/peq.py`](../src/minirew/optimizer/peq.py) ([`docs/optimizer-peq.md`](optimizer-peq.md))
and [`optimizer/multisub.py`](../src/minirew/optimizer/multisub.py)
([`docs/optimizer-multisub.md`](optimizer-multisub.md)); this module assembles, renders,
hashes, and refuses. The XML it writes is produced by
[`minidsp/config_write.py`](../src/minirew/minidsp/config_write.py), under the same policy
`minirew xml write` enforces ([`docs/minidsp-xml.md`](minidsp-xml.md) §14 and
[ADR 0002](adr/0002-the-writer-turns-a-plan-into-a-preset.md)).

---

## 0. One command, one directory

```console
$ minirew measure --rig room.json --root runs --run-id living-room      # someone else's job
$ minirew optimize --session runs/living-room \
      --template "Flex HTx-settings-2.xml" --out plan-living-room
```

```text
plan-living-room/
├── plan.json                 # the plan as data, schema `minirew-optimizer-plan/1`
├── report.md                 # the same content, prose and tables, plots by reference
├── report.html               # self-contained (inline CSS + inline SVG), printable, script-free
├── flex-ht-settings.xml      # only with --template: the plan written onto your current preset
├── peq/<channel>.rew.txt     # REW's PEQ import format, one file per channel with filters
└── plots/<channel>.svg       # before / after / predicted EQ, one figure per plotted channel
```

```python
from minirew.report import plan_from_session, write_artifacts, validate_artifacts

plan = plan_from_session("runs/living-room", stamp="2026-12-25T10:00:00+00:00")
arts = write_artifacts(plan, "plan-living-room", template="Flex HTx-settings-2.xml")
assert validate_artifacts("plan-living-room").ok
```

The whole ticket in one line: *session in, four artefacts out, and a check that says so.*

### Options that matter

| flag | effect |
| --- | --- |
| `--session DIR` | the run directory to plan from (`--root`/`--run-id` also work; that is how every other run command names a run) |
| `--out DIR` | where the artefacts go; default `plan-<run>` in the working directory - **not** inside the session, because the plan hashes every file in the session it came from and an artefact living there would change the fingerprint of its own inputs on the next run |
| `--template FILE` | write `flex-ht-settings.xml` too, by writing the plan onto a preset export from the device |
| `--target NAME\|FILE` | override `[target]`: a preset name (`flat`, `harman`) or a curve file |
| `--max-filters N` | override `optimizer.max_filters_per_output` |
| `--channel NAME` (repeatable), `--position SEAT`, `--smoothing 1/6\|1/12` | narrow what is planned; `--position` names the seat the delays are aligned against, `--smoothing` must be a band the session actually measured |
| `--delay-reference CHANNEL`, `--delay-headroom-ms MS` | the two knobs `minirew delays` has always had (`--reference`, `--headroom-ms`), so a plan and a delay table can be given the same convention: which output the delays are measured from, and the reserve put on it so they all stay non-negative. Default: `[delays] reference`/`[delays] headroom_ms`, then "the first output to arrive" and 12 ms. Whatever was used is published in the plan's `timing` block (§2) |
| `--no-multisub`, `--no-plots` | turn off the pair consolidation, turn off matplotlib |
| `--stamp ISO-8601` | fix `generated_at`, which makes the artefacts byte-reproducible (§5) |
| `--dry-run`, `--json`, global `-c config.toml` | print and write nothing; machine output; the config the limits come from |

A refusal is a `PlanningError` (or a `ConfigError`): one line on stderr, exit `2`, no
traceback and no half-written directory. That includes a plan whose preset would clip - the
writer gets the last word, so `optimize` cannot produce an XML that `xml validate` would
reject.

---

## 1. What the plan is built from

`plan_from_session` reads one run directory (`manifest.json`, `state.json`, and the per-job
`<channel>@<position>/` folders `minirew measure` wrote) and runs the engines in the order
that makes each one's input somebody else's output:

| step | engine | what it decides |
| --- | --- | --- |
| 1 | [`session.MeasurementStore`](../src/minirew/session.py) | the rig, the completed jobs, and the SHA-256 of every input file |
| 2 | [`spl.solve_gain_trims`](../src/minirew/spl.py) | the output trims that hit each channel's SPL target, inside the operator's limits |
| 3 | [`bassmgmt.plan_from_rig`](../src/minirew/bassmgmt.py) | crossover corners and slope, which outputs are sub outputs, the bass-management gain (-10 dB at 100 Hz by default), and the crossover list the preset will carry |
| 4 | [`merge.merge_measurements`](../src/minirew/merge.py) | one response per channel out of the seats it was measured at, at the chosen smoothing |
| 5 | [`optimizer.multisub.consolidate_subs`](../src/minirew/optimizer/multisub.py) | the sub pair's relative gain and delay, and one joint PEQ for the merged pair |
| 6 | [`delay.extract_delays`](../src/minirew/delay.py) | per-channel delay at one reference seat (the merged pair is timed as one, through the `SubMerge` step 5 hands over), against the reference speaker the plan was given - `--delay-reference`, else `[delays] reference`, else the first output to arrive |
| 7 | [`optimizer.fit_plan`](../src/minirew/optimizer/peq.py) | the biquads per channel, each under a `HeadroomRule` |
| 8 | this module | curves for the plots, the write-plan mapping, the documents, the hashes |

Two consequences worth stating, because they are the questions a reviewer asks first:

* **The sub pair shares one filter list.** `consolidate_subs` designs the PEQ of *the sum*,
  and a filter on a summed pair is identical to the same filter on each leg
  (`H₁·F + H₂·F = (H₁+H₂)·F`). So `SubFront.peq == SubBack.peq` in the document, and each
  leg carries a note saying why. The relative gain the search wanted is mean-preserving, so it
  lands on the trims, not inside the EQ.
* **The frequencies are separate.** A sub's measurement sweep ends where the crossover begins
  (20-100 Hz in the fixture), and the satellite's starts there. Nothing is fitted over a band
  its own channel does not reproduce, and each channel's `[target]` assignment - band,
  fingerprint, whether it carries LFE - is published next to the filters it produced.

### The other source: a folder of REW exports (`mini-lu3.9`)

`plan_from_rew_dir` is the same assembly with step 1 replaced: the inputs are REW's own text
exports, read by [`parsers.importers`](../src/minirew/parsers/importers.py) and grouped into
channels and seats by their `Measurement:` names instead of by the run journal. Steps 3, 4, 5
and 7 run unchanged - the seats are merged with the same
[`merge.merge_measurements`](../src/minirew/merge.py), aligned on REW's timing note - and two
steps cannot run at all, because an exported response is a curve and nothing else:

| step | with a session | with a REW import |
| --- | --- | --- |
| 2 - trims | solved from SPL readings | skipped: `gain_db` is `null`; `metrics.trim_hint_db` carries the level offset instead |
| 6 - delays | arrivals from the impulse responses | skipped: `delay_ms` is `null`; each file's `Note: ; Delay` is published in the channel's `measurements` rows |

The plan says so itself, in `session.kind = "rew-import"`, in `session.backend`, and in a note
on every channel, so a plan built offline from somebody's REW files cannot be mistaken for one
built from a minirew run. What it is good for is the thing the ticket asked for: retuning PEQ
on measurements you already have - including CI grading the optimizer against the six real
exports in [`../tests/fixtures/rew/`](../tests/fixtures/README.md) instead of only against
simulated rooms.

---

## 2. `plan.json`, block by block

Schema tag `minirew-optimizer-plan/1`. `OptimizerPlan.load()` refuses anything else rather
than half-reading it.

| block | contents |
| --- | --- |
| `schema`, `generated_at`, `tool` | what wrote this and when (`generated_at` is the only field that makes two runs of the same session differ, which is what `--stamp` pins) |
| `session` | `run_id`, `root`/`dir`, `backend`, the seats, the seat the delays used, the smoothing band, and - the point of the block - `inputs` (every file, its size and its SHA-256) with `inputs_sha256` over all of them |
| `rig` | the channel list as measured: name, output, kind, group, SPL target, position, whether it is enabled |
| `target` | the target set every channel was fitted against, plus its fingerprint and the crossover that cut it (`docs/target-curves.md`) |
| `limits` | the `[optimizer]` section the fit respected, verbatim (`docs/optimizer-peq.md` §5) |
| `bass_management` | the policy, the corners per output, the BM gain, the sub outputs and the crossover checks (`docs/bass-management.md`) |
| `timing` | the `minirew-timing/1` block: which output the delays are measured from (`reference`), whether an operator named it or the plan fell back to the first arrival (`reference_source`), the seat, the reserve and the offset actually applied, the arrival mode, the spread, what was clamped, and the merged pair's applied relative delay (`docs/delay-alignment.md` §9) |
| `sub_consolidation` | the `minirew-multisub/1` document, when a pair was consolidated: per-sub relative gain/delay, the head-room rule that was used, the merged fit, the search cost |
| `channels[]` | one per output: `output`, `class`, `group`, `gain_db`, `delay_ms`, `delay_samples`, `peq[]`, `crossover`, `target`, `metrics`, `spl`, `measurements[]` (per-seat file hashes), `warnings`, `notes`, `curves` |
| `write_plan` | the exact `minirew xml write` mapping this plan produced, so a preset can be re-derived from the document alone |
| `headroom` | the `minirew-headroom/1` budget: every output's worst-case level at the DAC input, the margin on it, and what would buy the configured margin back ([`docs/optimizer.md`](optimizer.md#headroom)) |
| `totals` | channels, filters, total cut and boost, worst post-EQ RMS - always re-derived from the channels, never trusted from a file |
| `warnings`, `notes` | every caveat the engines raised, de-duplicated, in the order they were noticed |

`curves` holds decimated (~200 log-spaced points) `freqs`, `measured_db`, `target_db`,
`eq_db`, `corrected_db` - the same numbers the plot draws, so a figure is never a picture of
something the document does not contain.

### Nothing in the document is a wall-clock measurement

`totals.time_ms`, the per-channel fit times and the multi-sub search's `cost.time_ms` are
`WALL_CLOCK_KEYS`: `minirew optimize` prints them for the operator and then drops them
(`without_wall_clock`) before publishing. A plan is a claim about a room, and a claim that
moved on every re-record could not be the golden anyone diffs.

### Nothing in the document is a secret about your filesystem

`session.root` and `session.dir` are the run's real paths, and they are the only absolute
paths in the file. Everything else - including the per-channel input paths - is relative to
the session, which is what makes a plan and its goldens portable between machines (the same
rule `make snapshots` follows for the XML tables).

---

## 3. The REW PEQ text

One file per channel that has filters, named `<channel>.rew.txt`, in the format REW writes
and reads:

```text
REW Filter Settings File
Format version: 1.0
Created: 2026-12-25T10:00:00+00:00
Source: minirew-optimizer-plan/1
Channel: SubFront
Output: 6
Number of Filters: 1

Filter number, Freq Hz, Gain dB, Q
1, 58.520000, -2.530000, 3.758000
```

The column order is REW's, not ours: **gain comes before Q**, which is the opposite of the
order every other tool in this repo (and `PeqFilter`) uses. `rew_peq_text` writes it,
`parse_rew_peq_text` reads it back, and the pair is exact - the same filters re-imported
through [`minidsp/biquads.py`](../src/minirew/minidsp/biquads.py) design bit-identical
coefficients (the check reports `0.0` of difference). The reader is tolerant of the things
files in the wild contain - `|` separators, a bandwidth column after Q, thousands separators,
a missing header - and refuses what is not REW text at all, naming the file and the line.

`validate_artifacts` re-imports every file it finds and compares against the plan, so a REW
file that was edited after the fact fails the check. That is the whole point of keeping the
text next to the plan: an operator can import it into REW to look at the curve, and the check
knows if what they imported is no longer what was planned.

---

## 4. Reports, and the preset

`report.md` and `report.html` are the same document in two shapes: a header block (session,
inputs hash, target fingerprint), the one-line verdict, per-channel sections (filters, fit
metrics, SPL, delay, crossover, measurements behind them), the multi-sub block, then "Using
these files". The HTML inlines its CSS and its SVGs - no script, no external image - because
the file gets emailed and printed, not served.

The `headroom` block is `headroom.budget_from_plan_document(...)`, built from the plan document
this function just assembled - the trims, the PEQ lists, the crossover pairs and the bass-management
gain exactly as `write_plan` will carry them, under the config's `[headroom]` policy - so the
plan's worst-case levels and the writer's are the same arithmetic on the same numbers, never a
report's guess at what the writer will think. It is a block and not only a warning because "warn,
do not refuse" makes a level gate a policy: the document carries the budget, so a plan published
under a strict policy is distinguishable from one that was waved through. Its warnings also go
into the plan's own `warnings` list, because `minirew optimize` prints that list and does not
always reach the writer that would otherwise have said it out loud. `report.md` prints the table
under `## Signal-path head-room`, and `report --check` does not require the
block (§6): a plan whose policy is `off`, or one written before `mini-lu3.10`, publishes no budget
and is not the less verifiable for it.

The `timing` block gets the same treatment one section earlier, under `## Time alignment`: the
reference speaker and who named it, the reserve and the offset that was applied, the arrival mode,
the spread, and the merged pair's relative delay. It is there because a delay column on its own is
a set of differences with no stated zero point: two plans of one room that pick different reference
speakers differ by a constant on every output, and a reader who cannot see which speaker was the
zero has no way to tell that apart from a re-measurement. Like the head-room section it is
markdown-side (the HTML inlines figures, not budgets), and `report --check` does not require it - a
REW-import plan has no impulse responses, so it publishes no `timing` block at all.

Given `--template`, `flex-ht-settings.xml` is produced from `plan.write_plan` through
`config_write.write_plan`, which is where the device's own rules bite: ten PEQ slots per
output, the bass-management slots left alone, the summed positive PEQ gain checked against
`optimizer.max_total_gain_db`, a non-numeric preset refused instead of guessed. `make
optimize-check` (and CI) re-validates the file with `minidsp.inspection.validate_file`, so the
artefact set always contains a preset that the Flex HT tooling itself accepts.

---

## 5. Reproducibility, and what the goldens actually pin

Two runs of `minirew optimize --stamp <same instant>` over the same session produce
**byte-identical** `plan.json`, `report.md`, `report.html`, `flex-ht-settings.xml`, every
`peq/*.rew.txt` and every `plots/*.svg`: the plan is a function of its inputs and of the
stamp, and nothing else. The preset's `<lastsaved>` is the plan's own instant for exactly
this reason (`tests/test_report_cli.py::test_a_stamped_run_is_the_previous_one_byte_for_byte`).
That is what makes the committed goldens under
[`tests/golden/report/`](../tests/golden/report/) worth reviewing - re-record them with
`make report-goldens` and read the diff.

`tests/test_report.py` compares the goldens with a **numeric tolerance** rather than
byte-for-byte, and that is deliberate:

* JSON and tables are compared field by field, with numbers inside
  `max(0.02, 1e-3 · |value|)` - the plan publishes Hz to 3 dp and dB to 2 dp, and a refit
  under a different numpy can move the digit *below* the one that is published;
* prose is compared line by line against a skeleton (every number replaced), so a changed
  sentence fails loudly;
* sha256 digests and ISO instants are placeholders: they belong to the measurement run that
  produced the golden, and a fresh session of the same synthetic world cannot and should not
  repeat them (that the hashes are *correct* is pinned by a test that re-reads the files).

So a plan that changed shape - a channel, a decision, a filter count, a word of prose - fails.
A coefficient that moved in the fourth decimal does not wake anyone at 3am. The REW text is
the exception: it is compared **byte for byte**, because it is a file format.

---

## 6. `minirew report --check DIR`: the CI contract

`validate_artifacts` is one function so a shell script, a test and a human get the same
verdict. Its exit code is the CI step's exit code (`0` all pass, `1` something failed), and
`--json` prints the same checks as data.

| check | fails when |
| --- | --- |
| `plan.json` | the file is missing, is not JSON, or is not `minirew-optimizer-plan/1` |
| `channels` | a channel has no output, or states no decision (no gain, no delay, no filters, no crossover) |
| `curves` | a channel that was fitted has no curves to plot |
| `report.md`, `report.html` | a report is missing, empty, or does not name every channel |
| `plots` | a plotted channel has no SVG (and an SVG exists that no channel plotted) |
| `rew` | a channel with filters has no file, the file does not parse, or its coefficients are not the plan's |
| `write_plan` | the plan's own write mapping has problems (a gain over the device's range, a filter outside the limits) |
| `flex-ht XML` | a preset was written and `minirew xml validate` finds errors in it |

CI runs the real thing end to end:
[`scripts/ci/optimize_check.sh`](../scripts/ci/optimize_check.sh) measures a synthetic room on
the fake backend, runs `minirew optimize` with a template, and finishes with
`minirew report --check` - the installed console script, not the library, so a packaging
mistake cannot hide. Locally: `make optimize-check`. `tests/test_ci_contract.py` fails if
that step is ever removed from the workflow.

---

## 7. What this deliberately is not

* **Not a measurement tool.** No sweeping, no windowing, no averaging: it reads the run
  directory `minirew measure` left behind, and says so if the directory is not one.
* **Not a device writer.** It writes files. Nothing here touches USB, ALSA or a miniDSP;
  flashing the preset stays a human decision (and `config_write` refreshes the preset's
  `lastSaved`, which is what makes the device re-read it - see `docs/minidsp-xml.md` §10).
* **Not MSO.** No re-measure-and-iterate loop, no per-seat EQ windows, no filter-count search
  beyond the head-room rule the engines already apply.
* **Not a PDF generator.** `report.html` is self-contained and prints from a browser; a second
  layout would be a second thing to keep honest.
* **Not an interactive tool.** No editing of a curve by hand, no "apply to device", no server
  (`minirew serve` is still a stub).

## 8. Where these claims are pinned

| claim | test |
| --- | --- |
| the document's shape, its schema refusal, its hashes, write-then-read round trip | `tests/test_report.py::TestPlanDocument` |
| the goldens, with the tolerance policy of §5 | `TestGoldens` (and `scripts/dev/report_goldens.py`) |
| the REW text is REW's format, round-trips through the biquad codec, and refuses junk by line | `TestRewTextCodec` |
| all four artefacts, `--no-plots`, `--format`, self-contained HTML, the preset validates | `TestArtifacts` |
| every check in §6 fails when it should, and says which channel | `TestValidation`, plus `tests/test_report_cli.py::TestCheck` |
| how the plan is assembled (missing session, unknown seat, one channel, `--no-multisub`, the crossover it states is the one bass management derived) | `TestPlanAssembly` |
| `minirew optimize` end to end, exit codes, `--json`, `--dry-run`, `--stamp` byte-reproducibility | `tests/test_report_cli.py::TestOptimize` |
| `minirew report --check`, including the tampered-file cases | `tests/test_report_cli.py::TestCheck` |
| the CI step exists and runs measure → optimize → `report --check` | `tests/test_ci_contract.py::test_ci_workflow_checks_the_optimiser_end_to_end` |

Run: `.venv/bin/python -m pytest tests/test_report.py tests/test_report_cli.py -q` (85 tests).
