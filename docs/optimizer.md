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
