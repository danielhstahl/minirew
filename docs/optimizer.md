# The optimizer: index

Two engines live in [`src/minirew/optimizer/`](../src/minirew/optimizer), each with its own
contract document. This page is the index and the short answer; the detail - and the
tests each number is pinned by - is in the engine's own file.

| engine | what it decides | contract |
| --- | --- | --- |
| `peq.py` (`mini-lu3.3`) | the peaking biquads that turn one measured curve into a target, inside the device's and this project's limits | [`docs/optimizer-peq.md`](optimizer-peq.md) |
| `multisub.py` (`mini-lu3.5`) | a sub pair's relative gain and relative delay, then the PEQ of the merged pair | [`docs/optimizer-multisub.md`](optimizer-multisub.md) |
| `report.py` (`mini-lu3.6`) | nothing - it assembles: the session's plan as `plan.json`, the markdown/HTML report, the REW text, the plots and the Flex HT preset, plus the check CI runs | [`docs/optimizer-report.md`](optimizer-report.md) |
| `parsers/importers.py` (`mini-lu3.9`) | nothing - it reads: REW's exported measurement text as a `TransferFunction`, and a folder of them as a session the two engines above can plan | [`docs/cli.md § importing a REW measurement`](cli.md#importing-a-rew-measurement) |
| `minidsp/headroom.py` (`mini-lu3.10`) | what a plan does to the *level* on every output - bass management, the sub merges, the PEQ cascade, the output trim - and what would buy the configured margin back. It is the writer's arithmetic, not a fitting stage, and it is here because the plan's numbers are what it budgets | § [signal-path head-room](#headroom) below |
| `delay.py` (`mini-lu3.2`, closed by `mini-lu3`) | what the plan's delays are *relative to*: the reference speaker, the reserve on it that keeps every delay word non-negative, and the merged pair timed as one output. Shared with `minirew delays`, so both surfaces now take the same convention - a flag, `[delays]`, or an API field - and the plan publishes which one it used | [`docs/delay-alignment.md` §4, §7](delay-alignment.md) |

They meet in the middle: `consolidate_subs` decides the sub pair's timing and balance, then
hands the merged curve to `fit_peq` under a `HeadroomRule`. What comes out of all of them is
a plan - [`docs/optimizer-report.md`](optimizer-report.md) is what a plan contains, how it is
made reproducible, and what `minirew optimize` and `minirew report --check` do with it.

A separate suite grades whether the plans are any *good*, on rooms that look like rooms:
the validation corpus in [`../tests/validation/`](../tests/validation/README.md)
(`mini-lu3.7`) - improvement floors, prediction honesty, wall-clock budgets and the written
Flex preset, all pinned per room, with the same corpus feeding the
`optimiser_validation_corpus` benchmark case.

Those rooms are modelled. Since `mini-lu3.9` the optimizer can also be run on a room that
exists: `minirew optimize --from-rew DIR` reads a folder of REW measurement exports
([`../src/minirew/parsers/importers.py`](../src/minirew/parsers/importers.py)) and plans the
same plan, PEQ only - an exported response carries no SPL reading and no impulse response, so
trims and delays stay with the measurement. The six exports in
[`../tests/fixtures/rew/`](../tests/fixtures/README.md) are MSO's own inputs for the vendored
reference rig, so `make optimize-check` grades the pair solve against a real pair of real
subwoofers rather than a simulated one.


---

## Multi-sub {#multi-sub}

The short form, for whoever is looking for the numbers and not the derivation
(everything here is spelled out in
[`docs/optimizer-multisub.md`](optimizer-multisub.md), with the section numbers below):

* **Objective** (§2). Over the seat x frequency grid inside `band_hz`, three terms:
  the squared deficit against a *reachable* ceiling - what each seat would receive from one
  virtual sub carrying the group's own RMS level, each curve's in-band mean level removed
  first, so the pair's level stays an output trim; plus `variance_weight` times the
  seat-to-seat variance; plus `balance_weight` times the variance across the subwoofers' own
  contribution levels, which is what stops one subwoofer doing all the work.
  Defaults: both weights 1.0, band 20-150 Hz, readings 50 dB below the loudest one floored.
* **Bounds** (§3.1). Relative delay **+/- 20 ms**, relative gain **+/- 12 dB**, from the
  ticket. An answer that lands on the edge of that box is announced in `notes`, because the
  box is then what decided it.
* **Search and runtime** (§3.2-§3.3). A coarse grid over the whole box (25 x 41 candidates at
  1 ms / 1 dB), then four shrinking refinements, ending at 0.0039 ms and 0.0039 dB. Two
  subwoofers, five seats and 70 band points is **1061 candidate settings in about 10 ms**;
  `SearchCost` reports evaluations, passes, grid shape and milliseconds, and no RNG is used
  anywhere, so the answer and the cost are both reproducible. The test
  `test_the_cost_is_reported_and_bounded` fails above 500 ms for that fixture, which is the
  benchmark-budget guard.
* **Head-room rule** (§4). `HeadroomRule.recorded()` is the vendored rig's rule: 3 sections
  for the merged pair, each capped at the recorded **6.0 dB** of cut, cut-only, Q limited to
  6.0 in the sub band. The recorded export's own sections - three per sub output, every one
  of them exactly 6.0 dB deep - are where those numbers come from.
* **Where the results go** (§5). `SubConsolidation.to_json_dict()` (schema
  `minirew-multisub/1`) for the plan JSON, `gains_as_cuts_db()` for the output trims,
  `to_sub_merge()` for the delay plan and `peq.to_write_plan()` for the preset writer.
---

## Signal-path head-room {#headroom}

[`src/minirew/minidsp/headroom.py`](../src/minirew/minidsp/headroom.py) (`mini-lu3.10`) answers
the question the other three engines leave open: **what does this plan do to the level on each
output?** Every engine above decides a shape - a trim, a bell, a corner, a sub pair's timing -
and none of them adds the result up. A +4 dB bell at 24 Hz is a good correction and 4 dB less of
digital head-room in the same sentence, and the two subwoofers' bass arrive at one summing node
that has to survive both.

It is not a fitting stage. It is arithmetic on a plan, run at two moments: by
`minirew xml write` before it writes a preset (warn below the configured margin, refuse below
the refusal margin: [`docs/minidsp-xml.md`](minidsp-xml.md) §14), and by
`minirew optimize` when it publishes `plan.json`, where the whole budget is a first-class block
(`minirew-headroom/1`, [`docs/optimizer-report.md`](optimizer-report.md) §2) so the console can
show the same numbers the writer used.

* **Feeds, not outputs.** Every output has the leg of its own source channel; a sub output
  also receives a bass leg from every channel that hands its sub-corner bass away, plus the
  LFE's leg. A plan is refused for the sum it produces, not for the size of one piece of it.
* **Two sums, always both.** A real multichannel mix is nearer to uncorrelated (powers add:
  `10·log10(Σ 10^(L/10))`); a low-frequency test tone is nearer to in phase (voltages add:
  `20·log10(Σ 10^(L/20))`). The two answers for five feeds at −10 dB are **−3.01 dBFS** and
  **+3.98 dBFS** - the numbers [`docs/bass-management.md`](bass-management.md) §6 publishes -
  and 7 dB is too much to guess. The policy grades against `correlation` and publishes the
  other one beside every warning.
* **A cut buys nothing back.** A −6 dB bell is a hole at one frequency and flat everywhere
  else, so the worst case of a cascade of cuts is 0 dB of gain, not −18. MSO's
  "floor the PEQ size to leave head-room" is the same rule seen from the other side.
* **The order things are fixed in is a decision, so it is written down.** Spend the PEQ boosts
  first (a boost is head-room bought with nothing but clipping risk), then the LFE's +10 dB,
  then one bass-bus leg back (a channel crossed full-range stops feeding the sum), and the
  output trim last, because the trim is the only knob that also moves the level at the seat.
  What the local knobs cannot buy is named as an upstream level problem: no preset fixes a
  pre-amp.

### The worked example

The rig in [`../tests/fixtures/expected.json`](../tests/fixtures/expected.json), at a full-scale
source (`reference_dbfs = 0`): five satellites behind a `−10 dB` bass-management stage
(`BM_DGain`), MSO's sub trims of `−9.30`/`−5.09` and the device gains those become once the LFE
is paid its `+10 dB` - `DGain_7_0 = +0.70`, `DGain_8_0 = +4.90`. Every figure below is that
fixture plus arithmetic, and `tests/test_minidsp_headroom.py::TestTheWorkedExample` asserts all
of it.

An output's own leg is `source + BM_DGain + (the PEQ's largest applied boost)`:

| output | its own leg | the legs it also receives | sum at the node | trim | worst case | margin |
| --- | --- | --- | --- | --- | --- | --- |
| `L` | 0 − 10 + 0 = −10.00 | - | −10.00 | +0.40 | −9.60 dBFS | +9.60 dB |
| `SubFront` | 0 − 10 + 0 = −10.00 | five satellites' bass at −10.00, LFE at 0.00 | +2.04 uncorrelated, +9.24 in phase | +0.70 | **+2.74 dBFS** | **−2.74 dB** |
| `SubBack` | −10.00 | same | +2.04, +9.24 | +4.90 | **+6.94 dBFS** | **−6.94 dB** |
| `SubFront`, same plan at `reference_dbfs = −20` | −30.00 | bass at −30.00, LFE at −20.00 | −17.96, −10.76 | +0.70 | −17.26 dBFS | +17.26 dB |

The sub's node, spelled out: six legs at −10.00 (five satellites plus the sub's own crossed
leg) and the LFE at 0.00, because the LFE is mixed 10 dB low and the bass-management stage
pays it straight back (`-10 + 10 = 0`, which is why `expected.json`'s device gains are MSO's
trims *plus* ten). Uncorrelated that is `10·log10(6 × 0.1 + 1) = +2.04` dBFS; in phase
`20·log10(6 × 10^−0.5 + 1) = +9.24` dBFS. Add `+0.70` of trim and the front sub's worst case
is `+2.74` dBFS, which is 2.74 dB **past** clip, and the rear sub's is `+6.94`.

That is an honest result, not a bug: a 5.2 with every channel flat out and two subwoofers
summing seven legs has no head-room, and the recorded rig was trimmed for music. So the block
publishes the same sum at the level a seat is calibrated to (`program_dbfs`, −20 dBFS by
convention) next to the worst case, and the warning line carries both. Under the default policy
that rig **warns** about three outputs and **refuses** nothing - a preset that ships in the
reference repo has to stay writable - and `mode = "refuse"` turns the same arithmetic into a
refusal at the margin it names.

The adjustments it offers for `SubFront` are the same table's arithmetic inverted: `PEQ_7_1`
(the +4 dB bell at 24 Hz, worth 4.0 dB), `BM_DGain_7` (stop paying the LFE before the summing
node, worth 3.1 dB, costing 10 dB of LFE level), `BM_DGain_6` (cross `Sat SR` full-range, worth
0.3 dB), then `DGain_7_0` for the rest, in 0.1 dB steps and never below the writer's −40 dB
trim floor. Each one states the dB it buys and what it costs, and applying the trim it offers
really does clear the margin - `test_an_adjustment_buys_the_dbs_it_claims` holds it to that.

### The five settings, and why there are not nine

`[headroom]` is `mode`, `margin_db`, `refuse_margin_db`, `correlation`, `reference_dbfs`. What
the bass-management stage costs and what the LFE is owed are **already** keys of
`[bass_management]`, so the budget reads them from there rather than holding a second copy that
could disagree with the crossover plan spending them; the clip point (0 dBFS), the reference
level (−20 dBFS), the device's 0.1 dB step and its −40 dB trim floor are properties of the box
and of one convention, so they are constants. ADR 0003 Decision 3 carries the amendment, and
`tests/test_settings_budget.py` keeps both the count and this paragraph honest.
