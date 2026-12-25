# Optimiser validation suite (`tests/validation`)

The question the rest of the test suite cannot answer is not "does the optimiser
run" or "does it respect its limits" - both are covered elsewhere. It is:

> **on rooms that look like rooms, does the plan actually make the response
> better, and is the plan's own prediction of "better" honest?**

This suite answers that with a synthetic-room corpus: deterministic rooms with
modal low ends, speaker rolloff, minimum-phase wiggles and non-minimum-phase
reflection nulls, measured through the fake rig, fitted with the shipped
reference config, and graded against floors the optimiser cannot hit by
accident.

Part of `mini-lu3.7`. Run it with everything else (`pytest tests`); it needs no
hardware, no device, and no network. On its own:

```bash
.venv/bin/python -m pytest tests/validation -q          # ~90 s (fixture build ~60 s)
.venv/bin/python -m pytest tests/validation -k not pipeline -q   # skip the end-to-end case
```

## Files

| File | What it is |
| --- | --- |
| `rooms.py` | The room model. Each channel of each room is one multiplicative chain: 2nd-order speaker rolloff, a modal ladder (log-spaced 2nd-order bumps), minimum-phase peaking wiggles, and one reflection comb (a nonzero impulse delay pair) whose notch is *not* minimum-phase - the thing a PEQ can cut but not fix. `path_taps()` renders a room into IR taps the fake rig convolves; `room_transfer_function()` renders it straight to a curve for the fitter. |
| `corpus.py` | The five rooms (`treated-square`, `concrete-boom`, `long-low-ceiling`, `nearfield-desk`, `open-lounge`), the reference rig (the subs + satellites of `configs/minirew.example.toml` against the shipped Flex HTx reference preset), the measurement path (room + mic noise + per-seat jitter), the honesty machinery (`apply_plan_to_rooms` re-filters the *world*, not the plan), and the floors: `IMPROVEMENT_FLOOR_DB`, `HONESTY_TOLERANCE_DB`, `room_plan_budget_s`. Everything is seeded from the room name + channel, so the corpus is a constant, not an input. |
| `conftest.py` | Two module-scope fixtures: `corpus_bundles` (all five rooms measured + planned, built once - the ~60 s) and `pipeline_bundle` (one room end-to-end through the real CLI planning path). |
| `test_optimizer_corpus.py` | The acceptance floors, per room: improvement ≥ floor, zero constraint violations, prediction honesty within tolerance, planning inside the wall-clock budget, the corpus is non-vacuous (the rooms actually have meat to correct), and the plans actually *filter* (applying them moves the world's response). |
| `test_pipeline_flex_xml.py` | The full artefact chain for one corpus room: plan → `plan.json` / report / REW text / **Flex HT XML preset** written from the real reference preset; then `validate_artifacts` must pass and the written XML must agree with the plan, the reference config's bass management, and its own decimal quantization (gains land on the 0.1 dB grid the file can carry). |
| `test_rooms_model.py` | The corpus's *own* acceptance: rolloff really is 2nd-order, wiggles are minimum-phase, the null's comb zero sits outside the unit circle and its notches fall at odd multiples with reflection falloff, seats jitter but stay close, and `path_taps` round-trips exactly to the analytic response. If a floor stops being met, this file says whether the optimiser or the *room* changed. |

## What the floors mean, and how to move one

- `IMPROVEMENT_FLOOR_DB` - RMS error against the room's own target assignment
  must fall by at least this much. It is deliberately modest (0.3 dB): its job
  is to catch a fitter that stopped working, not to restate the benchmark.
- `HONESTY_TOLERANCE_DB` - the fitted plan predicts its own post-EQ response;
  the *actual* re-filtered response (mic and room noise included, sub pairs
  re-summed acoustically) must land within this of the prediction. This is the
  floor that a fitter games its own smoothing to fake - if you have to raise
  it, you have found something, not tuned something.
- `room_plan_budget_s()` - planning one room must stay inside the wall-clock
  budget (per ticket: a plan must not take minutes). The 7-channel rig budgets
  23.5 s/room and a corpus room plans in a small fraction of that; the slack is
  for slow CI, not for slow code.

If a floor genuinely has to move (the corpus grew a nastier room and honest
predictions are now ±0.2 dB worse), move the constant in `corpus.py` - never
an assertion in a test file - and say why in the commit.

## Ground rules

- **Determinism.** Every seed is a pure function of `(room, channel, seat)`
  via `channel_seed()` / `seat_seed()`. Adding a room never re-seeds an
  existing one; changing `rooms.py`'s *drawing order* does, so treat that
  order as API and stamp a corpus change by bumping `CORPUS_STAMP`.
- **The device is never real.** The XML case writes and re-reads files; it
  never opens a transport (the fake backend covers device I/O elsewhere).
- **Shared with the benchmark.** `corpus.benchmark_work()` feeds the
  `optimiser_validation_corpus` case in `scripts/benchmark/run_benchmarks.py`
  - the acceptance suite and the benchmark fit the identical rooms, so a
  speed-up that costs quality fails here and shows there.
- **This package is a Python package** (`__init__.py`) on purpose: two
  `conftest.py` files in one rootdir would otherwise collide under the module
  name `conftest` and shadow the suite-wide fixtures. Sibling imports
  (`corpus`, `rooms`) work because `conftest.py` appends this directory to
  `sys.path` - append, never insert, or it shadows the root `tests/conftest.py`.
