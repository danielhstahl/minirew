# ADR 0002 — how the writer turns a plan into a preset

Date: 2026-12-25
Deciders: mini-yyl.4 (writer)
Evidence: `tests/fixtures/minidsp/` (three real presets), `tests/golden/minidsp/` (a plan and the
preset it produces), [`docs/minidsp-xml.md`](../minidsp-xml.md) §8–§9 and §14,
`data/minidsp_addr_map.json`
Relates to: ADR 0001, `mini-yyl.2` (reader), `mini-yyl.3` (biquad codec), `mini-yyl.4` (writer),
`mini-yyl.5` (inspect/diff/validate)

## Context

The optimiser's answer is a per-output list of peaking filters, a delay, a trim and a crossover plan;
the device's input is one 690-element XML preset. Something has to sit between them, and that
something has to decide, for every input it can dislike, whether to adjust it, warn, or stop.

The stakes are asymmetric. A preset that will not load is annoying and recoverable — the app says so.
A preset that loads and does something other than what the operator asked for is neither: it is a
room that sounds wrong for a month, with nobody's fingerprint on it. And a file that overwrites some‑
body's saved configuration is the one irreversible act in the pipeline.

## Decision 1 — a plan is a TOML file of intents, not a diff of elements

`[[channel]]` tables say "output 1 gets this trim, this delay, these PEQ filters, this crossover";
a `[bass_management]` block expands into the LR4 pair per managed output because that is how the
reference presets hold bass management (a `_1` low-pass and a `_5` high-pass at the same corner on
every managed output, `-10 dB` on each). The writer maps intent onto the dozen element names that
intent touches.

*Alternative considered:* a plan that names elements — `set DGain_1_0 = 0.4`, `set PEQ_1_4.<hex> =
…`. Rejected: it makes every caller re-derive the word map (slot indices, `BM_` prefixes, the `_1`/`_5`
convention), which is precisely the knowledge this repo went to a lot of trouble to encode once. It
also cannot express "this output needs no correction" without naming ten slots.
*Consequence:* the plan format is ours and needs a schema number (`schema = 1`), and a plan cannot say
anything the map does not have a family for. If a future device needs that, the plan grows a key; the
caller does not grow a copy of the address map.

## Decision 2 — adjust what has a sensible nearby value, refuse everything else

Gains (output trims, bass-management gains, PEQ boosts) have a range and a clamped value that still
means "a gain here", so they are clamped and the warning names the old and new number. Frequencies,
Q values, an eleventh PEQ slot, a negative delay and a crossover corner have no nearby value that
means the same thing, so they are refused — every problem in the plan at once, each with the config
key that owns the bound.

*Alternative considered:* clamp everything and warn, including truncating a PEQ list to ten slots.
Rejected as a default: dropping the eleventh filter silently is the exact failure the ticket names.
Truncation is available (`--truncate-peq`) and then it warns with the name of every filter it dropped,
keeping the strongest by absolute gain.
*Alternative considered:* refuse everything out of range, gains included. Rejected: `OptimizerLimits`
snaps gains to a 0.1 dB grid as a matter of course, and refusing a ±12.4 dB filter when the range is
±12 would push the cost of a rounding decision onto the operator.
*Consequence:* `resolve_plan` returns three separate things — the clamped plan, the warnings, the
problems — so a caller can report the difference between "I changed your number" and "I will not
write your file". `validate_plan` is the refusal half alone, which is what `--dry-run` (and, later,
`minirew xml validate`) prints.

## Decision 3 — summed boost is a budget, and the budget is the config's

The positive PEQ gains of one output have to stay under `optimizer.max_total_gain_db` (18 dB by
default) or the plan is refused with `HeadroomExceededError`, naming the summed boost, the budget,
and how many dB to give back. Cuts and parked slots do not count: they add no boost.

*Alternative considered:* write the plan and let the app's limiter or the amplifier cope. Rejected:
the point of the PEQ is the response curve, and a boost the downstream stage clips destroys exactly
the thing the plan was computed to fix — silently, at high volume.
*Consequence:* a plan that used to pass can fail after an unrelated config edit. That is the intent:
the budget is one number in one file (`optimizer.max_total_gain_db`), it is printed in the message,
and the `WriteLimits.from_config` mapping is the only place the two meet.

### Amendment (`mini-lu3.10`) - the budget is the whole path, not the boost sum

Decision 3 budgets one output's summed PEQ boost, which is the half a fitting stage is
responsible for and no further: it cannot see that the bass of five satellites lands on a
subwoofer that already carries a +4 dB bell and 4.9 dB of trim.

The second half is now budgeted too, by
[`minidsp/headroom.py`](../../src/minirew/minidsp/headroom.py): every output's worst-case
digital level, fed from the source level through bass management, the sub merges, the PEQ
cascade and the output trim, against `headroom.margin_db`. Two numbers, two consequences, and
they are deliberately not the same gate:

| the budget | what it is about | what the writer does |
| --- | --- | --- |
| Decision 3 (`optimizer.max_total_gain_db`) | what a plan's filters add, on their own | refuse, always |
| this (`[headroom]`) | what the written preset will present at the DAC input, worst case | `warn` (the default) below `margin_db`, `refuse` below `refuse_margin_db` |

*Alternative considered:* fold the two into one budget on the summed level. Rejected twice over.
A boost sum is a property of the plan and always wrong when it is high; a predicted level is a
property of the whole gain structure, and the reference rig's own preset - two subwoofers summing
seven legs, each channel flat out - is over 0 dBFS on two outputs and is still the correct answer
for a room listening to music. Refusing to write that preset would be a tool refusing to describe
the world. So a warning names the level, both summing models and the adjustment to make, and a
refusal is something the operator opts into per plan, per room.
*Consequence:* `WriteReport` gained `headroom` (the whole budget, the same mapping `plan.json`
publishes) and `WriteLimits` gained a `HeadroomPolicy` that arrives from the config's
`[headroom]` section plus `[bass_management]`, so there is still exactly one place where a
number enters a policy - `WriteLimits.from_config`. The 0.1 dB gain step and the −40 dB trim floor
an adjustment may ask for are the writer's own, so an adjustment that says "trim 3.2 dB" is a
trim `apply_plan` can actually perform.


## Decision 4 — the rendered bytes are read back before anything is written

`write_plan` serialises, feeds the bytes through the strict reader (`loads`: address map, 690
elements, the 1 656-word tiling, the type vocabulary, the prologue and the labels), and only then
touches the target path. A file that does not read back raises instead of landing on disk.

*Alternative considered:* write the file, then validate the file on disk. Rejected: that leaves a
broken preset where a good one was, which is the one thing this pipeline must not do.
*Consequence:* writing costs one extra parse (~10 ms on a 3 353-line file). Irrelevant next to the
disk write it protects.

## Decision 5 — `lastsaved` is restamped, `timestamp` is not (unless asked)

Any change restamps `<lastsaved>` (epoch ms, UTC); `<timestamp>` is the device's own counter and stays
untouched unless the plan sets `refresh_timestamp = true`, in which case it is bumped by one so
"newer is bigger" (mod 2³²) still holds.

*Alternative considered:* restamp both always, or neither. Rejected: §1 shows no epoch that fits the
three files' `timestamp` values, so inventing one is worse than leaving the device's value, and the
ticket's "refresh lastsaved/timestamp" is satisfied honestly by making the second one explicit.
*Consequence:* a golden file is only reproducible if the clock is pinned, which is why `xml write`
takes `--stamp` and `tests/golden/` records it.

## Decision 6 — bass management means the crossover pair and the gain, never the mixer cells

Every `BM_Mixer_*` and `Out_Mixer_*` cell is `00000000` in every reference preset (§10), and the
`*_status` words beside them are not a function of the cells. The writer therefore expresses "the
subs take the bass" as: the LR4 pair applied on each managed output, `BM_DGain = -10` on each, and
the parked slot of the pair where a plan wants only one half.

*Alternative considered:* write a mixer matrix, since "sub routing" sounds like a matrix. Rejected:
136 cells of undetermined encoding, and the only evidence for any of them is zeros. Filling them
would produce a preset that loads and does something nobody has observed.
*Consequence:* a plan cannot yet express a non-default output matrix; when a preset with one is
vendored, §10 closes and the writer grows a real routing key.

## Decision 7 — a write keeps the typed model in step with the bytes

`RawEntry.set_child` (added here to `config_io`) rewrites `<freq>`/`<q>`/`<boost>`/`<type>`/`<bypass>`
in the documented child order, and every slot the writer designs has its `FilterSlot` refreshed with
the quantised words — the same values reading the file back would produce.

*Alternative considered:* leave the typed half as the template had it and tell callers to re-parse the
output. Rejected: `DeviceConfig` already promises that `set_*` keeps raw text and decoded fields
together (that is how `set_gain_db` behaves); a model whose `.peq` describes a filter it no longer
holds would be a trap for `mini-yyl.5`, which wants to inspect exactly this config.
*Consequence:* two small additions to the reader's module, both covered by tests, and the writer's own
test compares the in-memory slots against a fresh parse of the bytes it rendered.
