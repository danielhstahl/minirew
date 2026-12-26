# REW / MSO parity, and migrating off them

This page answers two questions in one place:

1. **What does `minirew` do today that REW and MSO also do** - capability by capability,
   with the status of each row (`implemented` / `partial` / `deliberately not` / `open`) and
   a link to the ticket, doc or command that proves it;
2. **How does somebody who has been doing this in REW + MSO switch** - keyed to the folder
   layout of the reference repo, including how to re-create its calibrated preset
   (`preset_2`) from scratch with `minirew` alone.

Every `implemented` row was exercised on this checkout (§7) or is pinned by one of the repo's
own end-to-end scripts, listed at the end of §7. Nothing was marked done by reading a
`--help` output.

**The reference workflow** is the one vendored in [`tests/fixtures/README.md`](../tests/fixtures/README.md):
[`danielhstahl/minidsp_configurations`](https://github.com/danielhstahl/minidsp_configurations)
@ `e5be103` - a 5.2 rig on a miniDSP Flex HT, measured with a UMIK-1 through REW, subs
optimised in MiniDSP MSO. Its recorded numbers live in
[`tests/fixtures/expected.json`](../tests/fixtures/expected.json) and are what
"matches the user's room" means in this repo's tests.

Scope policy: [docs/adr/0003-scope-and-settings-budget.md](adr/0003-scope-and-settings-budget.md)
(the one-sentence scope, the non-goals list, the defaults table and the settings budget).
Reference pages: [docs/cli.md](cli.md) (every command), [docs/api.md](api.md) (the control
API), and the engine contracts [docs/optimizer-peq.md](optimizer-peq.md),
[docs/optimizer-multisub.md](optimizer-multisub.md),
[docs/optimizer-report.md](optimizer-report.md), [docs/delay-alignment.md](delay-alignment.md),
[docs/bass-management.md](bass-management.md), [docs/target-curves.md](target-curves.md),
[docs/minidsp-xml.md](minidsp-xml.md).

---

## 0. How to read a status

| status | it means |
| --- | --- |
| `implemented` | a command does it, on this machine, today; a test or a CI script pins the behaviour |
| `partial` | the capability is there but a knob, a spelling or a display is missing - the row says which, and no row is `partial` without naming the gap |
| `open` | not there yet, and there is a ticket for it (linked) |
| `deliberately not` | outside the scope of "the REW+MSO half of a 5.2 calibration"; the policy that refuses it is [ADR 0003](adr/0003-scope-and-settings-budget.md) (`mini-e39.3`), which gives every refusal a reason, an alternative and a reopening trigger |

Everything was exercised with `--backend fake`, i.e. with no sound card, no UMIK and no
Flex HT in the loop. That is deliberate: a row that only worked with hardware attached would
not be checkable by the next person to read this page.

---

## 1. The parity matrix

### 1.1 Measurement (REW's acquisition half)

| REW capability | status | `minirew` equivalent | covered by |
| --- | --- | --- | --- |
| Log-sweep playback → capture → impulse response → transfer function | `implemented` | `minirew measure` (`spl` / `sweep` / `ir`, default `ir`), per output and per mic position | `mini-7ys.1`, `mini-7ys.4`, `mini-7ys.5`, [docs/cli.md](cli.md) |
| Absolute SPL reading (mic-calibrated) | `implemented` | `minirew measure spl --channel L` → `minirew trims` | `mini-7ys.6`, [docs/cli.md](cli.md) |
| SPL weighting (Z / A / B / C) and time weight (fast / slow) | `implemented` | rig keys `spl_weighting`, `spl_time_weight`; C + slow are the defaults | `mini-7ys.3`, `src/minirew/calibration.py` (`WEIGHTINGS`, `weighting_filter`) |
| Microphone calibration file (UMIK `.txt`, REW `.cal`/`.csv`) | `implemented` | rig key `calibration_file` - or `[mic] calibration_path` in the config, which is the rig `minirew serve` builds when no profile is named ([docs/quickstart.md §4](quickstart.md)); serial, `Sens Factor` and `AGain` are read and recorded in the run manifest | `mini-7ys.3`; verified with the vendored `mic/7103798.txt` and `mic/7103798_90deg.txt` (§7) |
| Fractional-octave smoothing | `implemented` | rig key `smoothing` decides which curves a run stores (`fr_1-12.csv`, …); `--smoothing` picks the band `merge`, `optimize` and `report` fit on. String spellings are `1/1 1/3 1/6 1/12 1/24` (or `none`), and a bare number means any bands/octave you like (`--smoothing 48`). REW's "SP" (smoothing proportional to frequency) has no equivalent | `mini-7ys.5` (`smooth_fractional_octave`, `SMOOTHING_FRACTIONS`) |
| IR windowing to throw away reflections (REW's post-arrival window) | `partial` | rig keys `window_flat_s` / `window_taper_s` (§7: recorded in the run manifest and in every job's `meta.json`). `impulse.window_ir` also implements `linear`/`hann` tapers and a *symmetric* pre-arrival taper for minimum-phase work, which no rig key or flag reaches yet | `mini-7ys.4`; gap: expose `taper`/`symmetric` on the rig (no ticket) |
| Multi-position measurement + averaging (REW's complex averaging of overlays) | `implemented` | `minirew merge --method complex\|energy\|median --align arrival --smoothing 1/6`, with per-channel coherence; `optimize` merges the positions itself before fitting | `mini-7ys.8`, [docs/cli.md](cli.md) |
| Phase and group delay | `partial` | stored per channel: `<run>/<chan>/fr.csv` is `freq_hz,magnitude_db,phase_deg,group_delay_ms`; the library has `TransferFunction.with_minimum_phase`, `minimum_phase_deg`, `group_delay_from_phase`. Nothing *plots* phase, and the optimiser is magnitude-only | [docs/optimizer-peq.md §10](optimizer-peq.md), [docs/target-curves.md §7](target-curves.md); gap: no phase/group-delay figure (no ticket) |
| Per-measurement quality control (REW has none: you eyeball the plot) | `implemented` | every job gets a verdict (`ok` / `clipped` / `low-snr` / `no-signal` / `off-level`, plus `failed` / `skipped`; `QC_VERDICTS`); `minirew quality-checks --run-id ID` exits 1 unless all are `ok`, `measure --fail-on-qc` gates the run itself, `--allow off-level` whitels a deliberate one | `mini-7ys.7`, [docs/api.md §quality checks](api.md) |
| Which output drives which speaker (REW has nothing) | `implemented` | `minirew identify` (probe + level/delay match against the rig geometry, `--confirm`/`--apply`) | `mini-7ys.10`, [docs/cli.md](cli.md) |
| Live RTA | `deliberately not` | - | scope: nothing in a sweep-based calibration needs one → [ADR 0003](adr/0003-scope-and-settings-budget.md) |
| Waterfall, spectrogram, cumulative spectral decay, polar plots | `deliberately not` | the raw IR is on disk (`<run>/<chan>/ir.npz`) for whoever wants to plot one externally | [ADR 0003](adr/0003-scope-and-settings-budget.md) |
| Harmonic-distortion / non-linearity measurement | `deliberately not` | - | [ADR 0003](adr/0003-scope-and-settings-budget.md) |
| Importing a REW measurement (REW's exported curve) as input | `implemented` | `minirew optimize --from-rew DIR` plans from a folder of REW measurement exports (the `* Measurement data measured by REW V5.31.1` text format): names mapped onto rig channels and seats, seats merged on REW's own timing note, then the usual plan - PEQ, because an export carries no SPL reading and no impulse response. `minirew.parsers.importers` is the codec; `merge --rew-out DIR` writes the format back | **`mini-lu3.9`**, [docs/cli.md § importing a REW measurement](cli.md#importing-a-rew-measurement); asserted against the six vendored exports in `tests/fixtures/rew/` (§7). REW's binary `.mdat` project file is not readable and stays out of scope |

### 1.2 Correction (REW's EQ generator + MSO)

| REW / MSO capability | status | `minirew` equivalent | covered by |
| --- | --- | --- | --- |
| Target curve: load a file, shape it, per-channel-class targets | `implemented` | `--target flat\|harman\|<file>` or `[target]` in the config (`kind = "file"` reads the REW/MSO 3-column format; the phase column is read and dropped) | `mini-lu3.1`, [docs/target-curves.md](target-curves.md); the vendored MSO curve is `tests/fixtures/target/harman_target_curve.txt` |
| PEQ generation against the target, inside the device's limits | `implemented` | `minirew optimize` (`--max-filters`, `--cut-only`/`--no-cut-only`, `--min-frequency`, `--max-frequency`); output is `plan.json` + per-channel `peq/<chan>.rew.txt` | `mini-lu3.3`, [docs/optimizer-peq.md](optimizer-peq.md) |
| Head-room discipline (MSO's "maximum boost", and its "floor the PEQ size to leave head-room") | `implemented` | enforced: `cut_only` is the shipped policy, `max_total_gain_db` is a per-output budget and `minirew xml write` *refuses* a plan over it (`--dry-run` is the pre-flight). Calculated: `minidsp/headroom.py` sums the whole path - bass management, the sub merges, the PEQ cascade, the output trim - and answers "what is the worst-case level on this output, how much margin is left, and what buys more back" with a per-knob list and the dB each buys | `mini-lu3.3` / `mini-yyl.4` ([docs/optimizer-peq.md §5](optimizer-peq.md)) + **`mini-lu3.10`** ([docs/optimizer.md § signal-path head-room](optimizer.md#headroom)), `tests/test_minidsp_headroom.py` |
| SPL matching / output gain trims | `implemented` | `minirew trims --run-id ID [--target SubFront=78] [--min-trim/-max-trim/--step]` - the `reference − measured` rule of §3 | `mini-7ys.6`, [docs/delay-alignment.md §6](delay-alignment.md) |
| Time alignment / speaker delays (REW's "Delay Centers") | `implemented` | `minirew delays --reference L --headroom-ms 12` (arrival modes `auto/threshold/max_energy/peak/reference`, `--offset-mode headroom\|tight`, whole-sample device output), and the same convention on the plan: `optimize --delay-reference / --delay-headroom-ms`, `[delays]` in the config, `delay_reference`/`delay_headroom_ms` on `POST /api/optimize` | `mini-lu3.2` (the engine), `mini-lu3` (the plan agrees with the table), [docs/delay-alignment.md](delay-alignment.md) |
| Bass management: crossover pairs, redirected bass, LFE arithmetic | `implemented` | `[bass_management]` → the plan's crossover + `BM_DGain` columns → the preset | `mini-lu3.4`, [docs/bass-management.md](bass-management.md) |
| **Multi-sub optimisation (MSO's whole point)**: a sub group's relative gain, relative delay and joint PEQ | `implemented` (pair, or trio) | on by default in `minirew optimize`; `--no-multisub` fits each sub alone; the pair's figures are in `plan.json`'s `sub_consolidation` block, and `minirew delays --sub-merged-offset / --sub-relative-delay` accepts numbers MSO already chose | `mini-lu3.5`, [docs/optimizer-multisub.md](optimizer-multisub.md) (+/-20 ms, +/-12 dB, the recorded 11.78 ms / 4.21 dB reproduced from the fixture) |
| Re-measure and iterate until the gain stops improving (MSO's loop) | `implemented` | `minirew verify --session DIR` runs the loop on this machine: plan, re-measure (the operator's `--post-session` runs, the fake world, or a real backend once `--preset-loaded` says the preset is in), score plan-against-measurement per output - 1/6-oct RMS, worst octave band, delivered level - and refine on the *measured* residual until it is accepted, plateaus, runs out of slots, or turns out to be a null; `--remote --plan-id --session` still scores a stored plan | verification command: `mini-pep.6`; the loop: **`mini-lu3.8`** |
| FIR filter design (MSO can emit FIR) | `deliberately not` | the Flex HT gives 10 biquad slots per output and the writer writes biquads; a FIR path would be a second signal chain, a second set of limits and a second set of goldens | [ADR 0003](adr/0003-scope-and-settings-budget.md); ADR [0002](adr/0002-the-writer-turns-a-plan-into-a-preset.md) |
| Re-import MSO's *exported biquad* text (`b0=…, b1=…`) | `deliberately not` (the preset is the container) | MSO's filters are already inside the Flex HT preset as `type="adv"` slots: `minirew xml inspect` lists them as `imported (coefficients authoritative)`, `xml write` keeps them unless a plan overwrites one and *warns* when it does. The coefficient text itself has no reader - `parse_rew_peq_text` refuses that shape by design | `mini-yyl.2` (reader), `mini-yyl.4` (writer), [docs/minidsp-xml.md §6.3](minidsp-xml.md); the REW/MSO *filter* text (freq / Q / gain) *is* read - `read_rew_peq_file`, which is what `report --check` re-imports with. A reader for the coefficient text would be a scope change against [ADR 0003](adr/0003-scope-and-settings-budget.md), not an omission |
| Manual filter editing in a GUI (REW's EQ1 / MSO's editor) | `deliberately not` | the interface is a plan document plus a preset; a hand-written write plan (`xml write --plan plan.toml`) is the "I know exactly what I want" path | [ADR 0003](adr/0003-scope-and-settings-budget.md); worked example `tests/golden/minidsp/plan.toml` |

### 1.3 Outputs, the device, and how you drive it

| Capability | status | `minirew` equivalent | covered by |
| --- | --- | --- | --- |
| REW PEQ text export (freq / gain / Q, REW's own header) | `implemented` | `optimize` writes `peq/<channel>.rew.txt`; `report --check` re-imports every one and compares coefficients | `mini-lu3.6`, [docs/optimizer-report.md §3](optimizer-report.md) |
| Flex HT settings XML: write a loadable preset | `implemented` | `optimize --template <current preset>` writes `flex-ht-settings.xml`; `xml write --template … --plan …` is the same call from a plan document | `mini-yyl.4`, [docs/minidsp-xml.md §14](minidsp-xml.md), ADR 0002 |
| Read / diff / validate a preset | `implemented` | `xml inspect`, `xml diff [--strict]`, `xml validate` (19 named checks) | `mini-yyl.5`, [docs/minidsp-xml.md §15](minidsp-xml.md) |
| Measured-curve export (what REW calls "export all filters/curves") | `partial` | a run leaves `fr.csv` + `fr_1-12.csv`/`fr_1-6.csv`/`fr_1-3.csv` per channel (and `plan.json`, `report.md`, `report.html`, `peq/*.rew.txt`, `plots/*.svg`). There is no `--export rew` that writes REW's 3-column *response* text from a stored run, although `TransferFunction.write_rew_txt` does it in the library | gap: a CLI spelling of `write_rew_txt` (no ticket); [docs/optimizer-report.md §0](optimizer-report.md) for the artefact tree |
| Report of what was measured and what the filters do | `implemented` | `report.md` / self-contained `report.html` with before / after / predicted panels per channel (`--no-plots`, `--format`); `report --check DIR` is the machine version | `mini-lu3.6`, [docs/optimizer-report.md](optimizer-report.md) |
| PDF report | `deliberately not` | `report.html` prints from a browser | [docs/optimizer-report.md §7](optimizer-report.md) |
| Preset / plan / artefact **store** (MSO keeps a config per session) | `implemented` | one store under `--data-dir` (default `~/.local/share/minirew`): runs, plans, profiles, mic calibrations, target curves and *versioned* Flex HT presets, each indexed (id, timestamp, inputs hash, note) in `<data>/index.sqlite3`; `minirew history list/show/note/diff/prune/stats`, the same over HTTP, and a History panel that diffs "last month" against today | `mini-pep.4`, [docs/data-store.md](data-store.md) |
| Apply the preset to the box over USB (minidsp-rs / HID) | `open` (XML-only, by decision - and now with a reviewed path to the box) | nothing writes to USB: `optimize`/`xml write` produce a *file* you load in the miniDSP console, and re-reads of every write go through the strict reader. `minirew device probe` classifies what is attached and `device push --dry-run` renders the exact daemon payloads (coefficients identical to the preset's words) plus the upstream `minidsp` commands; `--apply` refuses until ADR 0004's hardware checklist is run | decision: **`mini-yyl.6`**, [ADR 0004](adr/0004-minidsp-transport.md), [docs/cli.md § Talking to the box](cli.md#talking-to-the-box), [docs/minidsp-xml.md §9](minidsp-xml.md) |
| Remote / headless control and a web console (REW and MSO are desktop GUIs) | `implemented` | `minirew serve` (REST + SSE, bearer token) and `--remote URL --token` on the local commands; browser console for profiles, one-click measurement, live QC, plan cards and downloads; `minirew --remote ... optimize --remote-session ID` | `mini-pep.1`, `mini-pep.2`, `mini-pep.3`, `mini-pep.6`, [docs/api.md](api.md), [docs/web-ui.md](web-ui.md) |
| On-device input-source / preset management | `open` | the mixer and input routing is read and preserved, not edited. ADR 0004 splits the two halves: recalling a *preset* has a transport today even on a `Generic` Flex HT (`master_status.preset`), while *input-source* selection does not - a forced `flexhtx` definition reports the source as `NotInstalled`, so the source UI waits on upstream | `mini-pep.7`; [ADR 0004 Decision 4](adr/0004-minidsp-transport.md), [docs/bass-management.md §8](bass-management.md) |


---

## 2. What is *better* than the reference workflow (not parity, but worth listing)

* Every measurement is a directory of files with a manifest and a QC verdict, so a run is
  reviewable and re-runnable (`--resume`), not a GUI state.
* A plan is a document (`plan.json`, schema `minirew-optimizer-plan/1`) whose inputs are
  hashed, so "which measurement produced this preset" is answered by the file, and a stamped
  plan is byte-reproducible.
* The preset writer refuses rather than truncates: an eleventh filter, a negative delay or a
  summed boost over budget is an error that names the output, not a silent clamp
  ([docs/minidsp-xml.md §14](minidsp-xml.md)).
* Everything runs headless over SSH (`--json`, `--backend fake`, `make optimize-check`), which
  a GUI-only toolchain cannot claim.

---

## 3. Migrating, keyed to your repo

The reference repo's layout, folder by folder, and the `minirew` flow that replaces it.
Nothing here needs the repo on disk; its numbers are vendored under `tests/fixtures/`.

| your folder | what it holds today | `minirew` equivalent |
| --- | --- | --- |
| `REW/umik1-calibration/` | `7103798.txt` (on-axis) and `7103798_90deg.txt` (the one upstream actually used, mic at the ceiling) | `calibration_file = "cal/7103798_90deg.txt"` in the rig (or `[mic] calibration_path` in the config). Same file format, serial / `Sens Factor` / `AGain` parsed and recorded in the run manifest - no separate "load calibration" step |
| `REW/gains_by_speaker/` | pink noise at -10 dBFS, Flex HT at -34 dB, no filters: the SPL of each speaker and the trim `68 dB − measured` | `minirew measure spl --rig rig.toml` then `minirew trims --run-id ID`, with each channel's `spl_target_db` set to your reference level. `--level -10` replays at upstream's play level if you want the same acoustic level |
| `REW/delays_by_speaker/` | REW time alignment relative to L, and the `12 ms + offset` rule that turns an offset into a device delay | `minirew delays --run-id ID --reference L --headroom-ms 12` (`--json` adds the whole-sample values the device stores) |
| `REW/MSO/` | the two subs optimised as one entity: relative gain (-4.21 dB extra on the front), relative delay (11.78 ms), 3 PEQ sections per sub, each exactly -6.0 dB, plus the `+10 dB` LFE rule for the device trim | `minirew optimize` (multi-sub is on by default): relative gain, relative delay and a joint PEQ for the merged pair, under a head-room rule of three sections / 6 dB of cut each - i.e. the same budget, derived instead of typed. `minirew delays --sub-merged-offset=… --sub-relative-delay=…` if you want to reuse MSO's own numbers instead |
| `REW/MSO/target_curve.txt` | the house curve MSO aimed at (+6 dB at 20 Hz, flat above ~400 Hz) | `[target] kind = "file"`, `path = "…/harman_target_curve.txt"`, or `minirew optimize --target <file>`; `--target harman` is the shipped parametric curve fitted to that same file |
| `REW/peq_by_speaker/` | `doingpeq.txt`: the decision to leave the satellites alone (head-room over accuracy) | plan the subs only: `minirew optimize --channel SubFront --channel SubBack` (`--max-filters` is global, so it is *not* how you silence one class). The satellites then get trims, delays and crossovers and no PEQ - which is what the recorded preset holds (`satellite_active_sections = 0`). §4 stage 3 is the worked version |
| `preset_2/channel_and_bm.xml` | routing + LR4 crossovers, C still at 80 Hz, no delays, no trims, no PEQ | `[bass_management] crossover_hz = 100.0`, `center_hz = 80.0`, `family = "LR"`, `order = 4`, `gain_db = -10.0`; that stage is a plan with crossovers and nothing else |
| `preset_2/Flex HTx-settings-2.xml` | the calibrated preset: trims, delays, LR4 @100 everywhere, MSO's filters on the subs | `minirew optimize --session <run> --template preset_2/channel_and_bm.xml` (§4), then `xml validate` and `xml diff` against the old file |
| `preset_2/Flex HTx-settings-2-extradbbumpright.xml` | the same preset with +1 dB on the right satellite | `xml diff` names exactly that change, and only it (§7); a one-off nudge like that is a one-line write plan |

### The device arithmetic, in both dialects

Same numbers, two vocabularies. Left column is what the reference repo's READMEs say;
right column is what `minirew` does with them.

| reference rule | `minirew` |
| --- | --- |
| `trim[c] = 68 dB − measured SPL[c]` | `minirew trims` with each channel's `spl_target_db = 68.0` (subs higher if that is the blend you want); `--min-trim/--max-trim/--step` bound the answer, `--no-center` stops it re-centring |
| `delay[c] = 12 ms + REW offset[c]` (unsigned device word, 12 ms reserve on the reference speaker) | `minirew delays --reference L --headroom-ms 12`; `--offset-mode tight` is the alternative policy, every clamp reported |
| sub delays are re-measured *after* the subs were merged: `SubFront = 12 − 10.6613`, `SubBack = SubFront + 11.78` | `SubMerge`: `front = applied_offset + merged_offset`, `rear = front + relative_delay` - either from your numbers (`--sub-merged-offset=-10.6613 --sub-relative-delay=11.78`) or from `optimize`'s own merged measurement. [docs/delay-alignment.md §5](delay-alignment.md) |
| MSO's sub trims `-9.30 / -5.09 dB`, device `DGain = trim + 10 dB` (LFE is mixed 10 dB low), rounded to 0.1 dB → **0.7 / 4.9 dB** | `plan.json`'s `gain_db` per output is the `DGain` the writer puts in the preset; `[bass_management] lfe_offset_db = 10.0`, `lfe_through_bm_gain = true` chooses the other convention (the -10 dB BM gain pays for the LFE, so the sub trim owes nothing extra). [docs/bass-management.md](bass-management.md) |
| LR4 @100 Hz (C was 80 Hz at the earlier stage) | `[bass_management] crossover_hz = 100.0`, `center_hz = 100.0` for the *calibrated* preset - the shipped `center_hz = 80.0` default reproduces the earlier `channel_and_bm.xml` stage, and mixing corners is warned about ("redirected bass from those channels arrives up to 4.7 dB apart in the shared band", §7 row 10); per-channel corners are `crossover_hz_by_channel = { "c" = 90.0 }`. The plan's crossover column *is* the preset's `LRLPF_4`/`LRHPF_4` pair |
| 10 PEQ slots per output, MSO's exports are `adv` slots with the coefficients authoritative | `optimizer.max_filters_per_output = 10`; a template's `adv` slots survive unless a plan overwrites one, and then the writer warns |

---

## 4. Re-creating `preset_2` from scratch

The reference rig's output map, then the four stages upstream documents, then the file.
Run on the fake backend it is about twenty seconds; on real hardware it is however long your
sweeps take.

### 0. The rig file - the map, not the numbers

Output numbering comes from the calibrated preset's own labels:
`L`→1, `R`→2, `C`→4, `SL`→5, `SR`→6, `SubFront`→7, `SubBack`→8, output 3 unused.
Target levels are the reference level of the SPL stage (68 dB on the satellites, and the
subs at the level you want them to sit at).

```toml
name = "preset2-rig"
calibration_file = "cal/7103798_90deg.txt"   # the file upstream actually used
spl_weighting = "c"
spl_time_weight = "slow"
smoothing = ["1/12", "1/6", "1/3"]
alignment = "self"
ir_length_s = 0.4
window_flat_s = 0.090                        # REW-style window: flat, then taper
window_taper_s = 0.010

[[positions]]
name = "mlp"
xyz_m = [0.0, 0.0, 1.1]
# add more [[positions]] entries: they are what `merge` averages (§1.1)

[[channels]]
name = "L"
output = 1
kind = "satellite"
spl_target_db = 68.0
position_m = [-1.5, 2.6, 0.9]
sweep = { fstart = 100.0, fend = 8000.0, duration_s = 8.0 }
# ... one [[channels]] entry per output; subs at fstart = 20, fend = 150
```

Store it once: `minirew profiles save rig.toml --name preset2` and every later command takes
`--profile preset2`.

### 1. Gains (the `gains_by_speaker` stage)

```console
$ minirew measure spl --rig rig.toml --root runs --run-id gains
$ minirew trims --root runs --run-id gains
```

`trims` prints exactly the `reference − measured` table (measured, target, wanted, trim, and
the residual after the step is applied); it needs a level-only run, and it is the same solve
`optimize` performs when it writes a channel's `gain_db`. On the fake rig (§7) it solved 7
trims with a 0.6 dB spread.

### 2. Delays (the `delays_by_speaker` stage)

```console
$ minirew measure --rig rig.toml --root runs --run-id cal        # full IR run, all positions
$ minirew delays --root runs --run-id cal --reference L --headroom-ms 12
```

That reproduces the reference rule; with MSO's pair numbers the same command reproduces
`preset_2`'s sub delays exactly (§7: `1.3387` and `13.1187` ms).

### 3. Subs as one entity (the `MSO` stage)

```console
$ minirew optimize --session runs/cal --out plan-subs \
      --target tests/fixtures/target/harman_target_curve.txt \
      --channel SubFront --channel SubBack
```

`plan.json`'s `sub_consolidation` block then carries `relative_gain_db`, `relative_delay_ms`,
`pair_trim_db` and the joint PEQ (written on both legs, which is the same filter as filtering
the summed pair). Drop `--channel` to equalise the satellites too - that is the default, and
it is a *better* result than the reference rig's "no PEQ on the satellites"; add
`--no-multisub` to fit each sub alone. To match the reference rig's head-room policy, keep
`cut_only = true` and the three-section / 6 dB rule
([docs/optimizer-multisub.md §4](optimizer-multisub.md)).

### 4. Bass management, and the preset

```console
$ minirew optimize --session runs/cal --out plan \
      --template preset_2/channel_and_bm.xml \
      --target tests/fixtures/target/harman_target_curve.txt
$ minirew report --check plan
$ minirew xml validate plan/flex-ht-settings.xml
$ minirew xml diff preset_2/Flex HTx-settings-2.xml plan/flex-ht-settings.xml
```

Set the corners in the config first (`crossover_hz = 100.0`, `center_hz = 100.0` for the
calibrated preset's all-100 Hz shape); mixed corners are warned about, not hidden.

One honest wrinkle. `minirew optimize` plans the whole rig in one go, so by default it puts
PEQ on the satellites too, and a channel-restricted plan (`--channel SubFront --channel
SubBack`) writes *only* the channels it planned - the template's bytes carry the rest. To land
on the reference rig's exact shape (satellite trims and delays, LR4 pairs everywhere, PEQ on
the subs only) write the two halves into one write plan: the satellites' `gain_db`/`delay_ms`
from `trims` and `delays`, the subs' block from `optimize`, and one `crossover_hz` per output.
`tests/golden/minidsp/plan.toml` is that document, filled in with the recorded numbers of
`preset_2` - its satellites' trims and delays, LR4 pairs (100 Hz everywhere but the centre's
80 Hz, the corner its template still carried), and three designed sub sections standing in for
MSO's three imported ones. Read it as the worked example of the shape, not as a byte-copy of
their preset (§7 row 17 renders it).

The four artefacts are `plan.json`, `report.md`/`report.html`, `peq/*.rew.txt` (REW's format,
for whoever still wants to look in REW) and `flex-ht-settings.xml`. Load that file in the
miniDSP console (`mini-yyl.6` is the open decision about whether `minirew` ever writes to
USB directly), then re-measure and:

```console
$ minirew --remote http://measurement-box:8033 verify --plan-id <id> --session <post-preset session>
```

`verify` says whether the room came out as the plan predicted, per output - and locally it *is*
the loop: `minirew verify --session DIR` re-measures, scores, and refines until the gains stop
([docs/cli.md § `verify`](cli.md#verify-the-closed-loop)).

### The short version, if you already have MSO's numbers

`tests/golden/minidsp/plan.toml` is a hand-written write plan carrying the reference rig's
recorded trims and delays, its LR4 pairs and three designed sub sections (plus preset B's +1 dB
right-satellite experiment on output 2, which is why it is not a byte-copy of `preset_2`). It
is the fastest way from "I have the numbers" to "I have a preset":

```console
$ minirew xml write --template tests/fixtures/minidsp/channel_and_bm.xml \
                    --plan tests/golden/minidsp/plan.toml --dry-run
```

It renders against the *bass-management* stage preset, which is exactly where the reference
workflow was when MSO was done with it.

---

## 5. Gaps, plainly

| gap | today | ticket |
| --- | --- | --- |
| REW measurements cannot be fed in | closed by **`mini-lu3.9`**: `optimize --from-rew DIR` plans from REW's text exports (see [docs/cli.md](cli.md#importing-a-rew-measurement)) | none |
| no head-room *calculator*, only head-room enforcement | closed by **`mini-lu3.10`**: `minidsp/headroom.py` budgets the whole signal path, `plan.json` publishes the block and `xml write` warns with the number, the adjustment and the level to aim at | none |
| nothing writes to the Flex HT over USB | XML file out, load it in the console | **`mini-yyl.6`** (decision) |
| no measurement history / artefact browser in the UI | closed by **`mini-pep.4`**: the store is indexed and the console's History panel lists, annotates, compares and prunes it ([docs/data-store.md](data-store.md)) | none |
| no on-device preset / input-source management | read and preserved, not edited | **`mini-pep.7`** |
| no `minirew measure`-less path for SPL (an imported curve has no level reference, so no trims) | `optimize --from-rew` says so in the plan; `metrics.trim_hint_db` is the number | no ticket; an SPL reading needs the mic |
| no phase or group-delay plot; the optimiser is magnitude-only | phase and group delay are stored per channel in `fr.csv`, and an imported REW export keeps its phase | [ADR 0003](adr/0003-scope-and-settings-budget.md) (scope), [docs/optimizer-peq.md](optimizer-peq.md) |
| IR window shape (taper type, symmetric pre-arrival taper) is library-only | `window_flat_s` / `window_taper_s` on the rig | no ticket; `src/minirew/impulse.py::window_ir` |
| waterfall / spectrogram / CSD / RTA / distortion | raw IR is on disk for external tools | [ADR 0003](adr/0003-scope-and-settings-budget.md) (non-goal, with a reopening trigger) |
| FIR filters, per-seat EQ windows, GUI filter editing | biquads only, plan-only interface | [ADR 0003](adr/0003-scope-and-settings-budget.md) (non-goal, with a reopening trigger) |

[ADR 0003](adr/0003-scope-and-settings-budget.md) is where the "deliberately not" column became a policy instead of a list of
opinions: it states v1's one-sentence scope, refuses each of those capabilities by name (with the
alternative and the evidence that would reopen it), fixes the shipped defaults and says how far
from the reference rig they deliberately sit, and budgets the settings surface so this page cannot
slowly turn into REW. `tests/test_settings_budget.py` checks all of it against the code.

---

## 6. What this page deliberately is not

* **Not a manual.** Each row links to the page that spells the command out;
  [docs/cli.md](cli.md) is the reference and `minirew <cmd> --help` is authoritative.
* **Not a promise.** Statuses are as of this commit. A row that gains a command should get a
  link, not a longer sentence.
* **Not a recommendation about the reference rig.** The vendored numbers are one room's
  answer (their 12 ms reserve, their 68 dB reference, their decision to skip satellite PEQ).
  They are the regression target because they are real and self-consistent
  ([tests/fixtures/README.md](../tests/fixtures/README.md)).
* **Not a REW feature checklist.** Only the parts of REW the reference workflow actually used
  are graded as gaps; the rest is the `deliberately not` column.

---

## 7. Verified by running it

Every row above traces to one of these. All on `--backend fake`, on this checkout, with the
vendored fixtures; `minirew` was invoked as `.venv/bin/python -m minirew.cli`.

| # | command (abridged) | what came back |
| --- | --- | --- |
| 1 | `measure --rig rig52.toml --root runs --run-id cal` (7 outputs x 2 positions, vendored UMIK file, `window_flat_s=0.09`) | `run cal: done=14`; table of SPL / error / peak / arrival / SNR; `quality: ok (ok=14)`; per channel `fr.csv`, `fr_1-12.csv`, `fr_1-6.csv`, `fr_1-3.csv`, `ir.npz`, `meta.json` |
| 2 | `grep` the manifest and a job's `meta.json` | calibration applied: `serial 7103798`, `sensitivity_factor_db -0.421`, `analog_gain_db 18.0`; window recorded: `{"flat_s": 0.09, "taper_s": 0.01, "taper": "raised_cosine"}`; `weighting: c`, `time_weight: slow` |
| 3 | `measure spl --channel L` (level-only run) | 2 jobs (both positions), `quality: ok (ok=2)`; the same run with `--level -10` (upstream's pink-noise play level) comes back `FAILED (off-level=2)` with "trim this channel at the Flex HT (-7.5 dB) and re-measure" - the play level is a knob, and the QC gate says when it is wrong for the reference level |
| 4 | `trims --root runs --run-id cal` | 7 trims, spread 0.6 dB, all reachable, per-channel residual ≤ 0.1 dB |
| 5 | `delays --root runs --run-id cal --reference L --headroom-ms 12 --sub-merged-offset=-10.6613 --sub-relative-delay=11.78` | L `12.000`, C `11.125`, SL/SR `12.396` **and `SubFront 1.3387`, `SubBack 13.1187` ms** - the reference preset's recorded sub delays, from MSO's own two numbers |
| 6 | `delays` with only `--sub-relative-delay` | refusal: `a merged sub pair needs merged_offset_ms or the merged measurement to time` - the pair is timed as one or not at all |
| 7 | `merge --root runs --run-id cal --method complex --align arrival --smoothing 1/6` | per channel: `2 positions merged complex/arrival (coherence 0.724, spread 0.3 dB)` |
| 8 | `quality-checks --root runs --run-id cal` | 14 verdicts, all `ok`, exit `0` |
| 9 | `identify --rig rig52.toml` | `identification: 7 outputs agree with the rig file`, plus three re-probe suggestions naming the ambiguous pairs (`output 1: ambiguous with SL (margin 0.34)`, …) |
| 10 | `optimize --session runs/cal --out artifacts --target tests/fixtures/target/harman_target_curve.txt --template tests/fixtures/minidsp/channel_and_bm.xml --stamp …` | 7 channels, 25 filters, `-99.46 dB` of cut and `+0.00 dB` of boost, worst post-EQ RMS 4.25 dB, 1.5 s; artefacts `plan.json`, `report.md`, `report.html`, `flex-ht-settings.xml`, 7 `peq/*.rew.txt`, 7 `plots/*.svg`; plan's target block records `source: tests/fixtures/target/harman_target_curve.txt` |
| 11 | same with `--channel SubFront --channel SubBack` | 2 channels, 2 filters; `sub_consolidation`: `reference SubFront`, `relative_gain_db -0.168`, `relative_delay_ms -2.332`, `pair_trim_db -2.196`, `mean_coherence 0.981`, warning `joint PEQ: 1 of 3 sections, -2.1 dB of cut against a 6 dB per-section cap` |
| 12 | `report --check artifacts` | `artifacts: PASS` - 9 checks (`plan.json`, channels, curves, report.md, report.html, plots, rew, write_plan, flex-ht XML), exit `0` |
| 13 | `xml write --template channel_and_bm.xml --plan write-plan.json --out preset-minirew.xml` (the `write_plan` block lifted out of `plan.json`) | `wrote 96616 bytes`, every touched word listed (`DGain_7_0`, `Delay_7_0`, `PEQ_7_1`, `BM_BPF_7_1/5`, …) |
| 14 | `xml validate preset-minirew.xml` | `PASS - clean (19 checks)`, 690 elements / 1656 words |
| 15 | `xml diff tests/fixtures/minidsp/Flex HTx-settings-2.xml preset-minirew.xml` | verdict line: `139 value changes; 12 text-only differences …; 2 differences ignored (timestamp)` - every one of them a value this plan actually asked for (the rooms differ), which is the writer's "no silent change" rule visible in a diff |
| 16 | `xml inspect tests/fixtures/minidsp/Flex HTx-settings-2.xml` | the reference preset read back: `SubFront 0.7 dB / 1.33 ms / 3/10 PEQ`, `SubBack 4.9 dB / 13.12 ms`, LR4 pairs at 100 Hz, MSO's slots listed as `imported (coefficients authoritative)` |
| 17 | `xml write --template channel_and_bm.xml --plan tests/golden/minidsp/plan.toml --dry-run` | `95026 bytes rendered, no file written` - the "I already have the numbers" path |
| 18 | `audio probe`, `rig --rig rig52.toml`, `sessions`, `profiles save … --name preset2` + `profiles show preset2` + `profiles list`, `config -c configs/minirew.example.toml`, `summary` | all fine: probe `PASS` with the measured round trip (`input_latency_correction_s = 0.010666`), `rig` prints `5 satellite(s) + 2 sub(s) @ 48000 Hz, 2 mic position(s)`, `profiles save` writes `runs/profiles/preset2.json` and `measure --profile preset2` reads it back |
| 19 | `serve --root remote --bind 127.0.0.1 --port 8391 --token …`, then `ping --remote …` and `--remote … measure spl --profile default --channel L` | `ok minirew 0.1.0 at http://127.0.0.1:8391 (api minirew-api/1, backend fake, auth required)`, then a normal SPL table over the API |
| 20 | `verify --session cal --out plan-out` (local), then `verify --plan-id p1 --session <post> --remote ...` | the local loop: plan, re-measure, score, refine, and a `verification.json` beside `plan.json` saying why it stopped; over the API, the same verdict about a stored plan |
| 21 | `optimize --from-rew tests/fixtures/rew --out artifacts-rew` (six REW exports: the reference rig's two subs at three seats, measured by a human with REW) | `2 channels, 2 filters, -12.00 dB of cut and +0.00 dB of boost in total, worst post-EQ RMS 3.39 dB` from `3.83 dB` before the EQ; `sub_consolidation` with `relative_delay_ms -9.832` against the **11.78 ms** MSO recorded for the same pair; session block `backend rew-import`, 6 input hashes; then `report --check artifacts-rew` → `PASS` (7 checks) |
| 22 | `merge --root runs --run-id cal --smoothing 1/6 --rew-out for-mso/` | one `* Measurement data measured by REW`-shaped text file per channel, which `minirew.parsers.importers` reads back byte-identically (the interop direction, out of the tool as well as into it) |

The repo's own end-to-end versions of these, if you want one command each:

```console
$ make optimize-check     # measure -> optimize -> report --check, installed console script
$ make headless-check     # serve + every --remote command, real socket
$ make web-check          # the console: SSE smoke + jsdom render
$ make smoke              # hardware smoke self-test on the fake backend
$ make fixtures           # the vendored reference data against its manifest
$ make test
```

---

## 8. Where each claim is pinned

| claim | where |
| --- | --- |
| the epic sentence as a whole: one plan, five decisions per output, the Flex HT's own limits on the plan at large | `tests/test_optimizer_epic_acceptance.py` |
| the plan's delays are the ones `minirew delays` reports for the same reference speaker and reserve | `tests/test_optimizer_epic_acceptance.py::TestThePlanTimesToWhatTheOperatorNamed` |
| the recorded SPL trims, delays, crossovers, MSO sub figures and their rounding | `tests/test_fixtures.py`, `tests/fixtures/expected.json` |
| the seven recorded delays to 0.1 ms, whole-sample delays to ±1 sample, the 12 ms reserve, the merged-pair rule | `tests/test_delay.py::TestRecordedTimeAlignment`, `TestSubPair` ([docs/delay-alignment.md §9](delay-alignment.md)) |
| the relative sub gain (-4.21 dB) and delay (11.78 ms) come out of the search, not out of a constant | `tests/test_optimizer_multisub.py` ([docs/optimizer-multisub.md](optimizer-multisub.md)) |
| REW text is REW's format and round-trips through the biquad codec | `tests/test_report.py::TestRewTextCodec` |
| all four artefacts, `report --check`, `--stamp` byte-reproducibility | `tests/test_report.py`, `tests/test_report_cli.py` ([docs/optimizer-report.md §6](optimizer-report.md)) |
| preset writer: only the legal families move, `adv` slots survive, refuse-vs-clamp policy | `tests/test_minidsp_config_write.py`, ADR [0002](adr/0002-the-writer-turns-a-plan-into-a-preset.md) |
| UMIK/`.cal` parsing, weightings, absolute SPL | `tests/test_calibration.py`, `tests/test_spl.py` ([docs/cli.md](cli.md)) |
| multi-position merge and coherence | `tests/test_transfer_merge.py::TestMerge`, `tests/test_session.py` (the per-position run store) |
| every `--remote` row of §1.3 | `tests/test_cli_remote.py` + `scripts/ci/headless_check.sh` |
