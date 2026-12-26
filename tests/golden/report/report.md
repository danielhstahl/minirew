# minirew plan — report-fixture / fixture

| | |
| --- | --- |
| plan schema | `minirew-optimizer-plan/1` |
| generated | 2026-12-25T10:00:00+00:00 |
| tool | minirew 0.1.0 |
| session | `/workspace/tests/golden/report/.work/fixture` — 6 measurements at 2 seat(s), backend `fake`, smoothing 1/6 |
| inputs | 28 files, 6.2 MB, sha256 `caa63abb54897d63…` |
| target | `config:harman` fingerprint `adb73cebd782e759…`, crossover 100 Hz |

## The plan

| out | channel | class | trim dB | delay ms | samples | crossover | PEQ | RMS before | RMS after |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | L | satellite | +2.0 | 12.000 | 576 | LRHPF_4/LRLPF_4 at 100 Hz, bass management -10 dB | 3 | 4.32 | 3.90 |
| 6 | SubFront | subwoofer | +2.0 | 14.583 | 700 | LRHPF_4/LRLPF_4 at 100 Hz, bass management -10 dB | 1 | 1.55 | 1.27 |
| 7 | SubBack | subwoofer | +2.0 | 17.290 | 830 | LRHPF_4/LRLPF_4 at 100 Hz, bass management -10 dB | 1 | 1.55 | 1.27 |

3 channels, 5 filters, -18.65 dB of cut and +0.00 dB of boost in total, worst post-EQ RMS 3.90 dB.

**Warnings on the plan as a whole**

- output 6 (SubFront): worst case +2.76 dBFS is -2.76 dB of margin, under the 6.0 dB budget [uncorrelated; in phase +6.23 dBFS; at reference -17.24 dBFS]; first fix: output 6 SubFront: BM_DGain_6, 6.0 dB - the LFE is mixed 10.0 dB low and this plan pays it 10.0 dB back before the summing node; not paying it is the single largest sub-head-room knob on a box like this
- output 7 (SubBack): worst case +2.82 dBFS is -2.82 dB of margin, under the 6.0 dB budget [uncorrelated; in phase +6.29 dBFS; at reference -17.18 dBFS]; first fix: output 7 SubBack: BM_DGain_7, 6.0 dB - the LFE is mixed 10.0 dB low and this plan pays it 10.0 dB back before the summing node; not paying it is the single largest sub-head-room knob on a box like this
- SubFront is the loudest measured sub, so it is the 0 dB / 0 ms reference; every other figure is relative to it
- the sum wanted +0.07 dB of boost on SubBack, which is not free: it is stated as a cut on the others and a +0.07 dB trim on the merged pair
- the next filter did not pay for itself (J 1.778 vs 1.701 dB²)
- joint PEQ: 1 of 3 sections, -2.5 dB of cut against a 6 dB per-section cap

## L — output 1, satellite

![L: before, after, predicted](plots/L.svg)

| # | freq Hz | Q | gain dB | purpose |
| --- | --- | --- | --- | --- |
| 1 | 272.850 | 1.8870 | -5.02 | cut |
| 2 | 1764.850 | 10.0000 | -5.30 | cut |
| 3 | 3725.920 | 10.0000 | -3.27 | cut |

* target `config:harman-satellite` over 100–20000 Hz
* fit: RMS 4.32 → 3.90 dB, cut -13.59 dB, boost +0.00 dB, trim hint -17.96 dB, outside the ±1.5 dB tolerance
* level: 72.86 dB measured against 75.0 dB, trim +2.0 dB, residual +0.14 dB
* delay: 12.000 ms = 576 samples at 48000 Hz
* crossover: LRHPF_4/LRLPF_4 at 100 Hz, bass management -10 dB
* inputs: mlp (`l-mlp`, sha256 `5141cd3d3bcd…`), seat-2 (`l-seat-2`, sha256 `eeec6409e5c2…`)
* note: channel is -18.0 dB off the target level: that is an output trim, not something PEQ can fix
* note: null rule: 2 dip(s) deeper than 12 dB discounted to 0.1x
* note: the next filter did not pay for itself (J 13.077 vs 13.075 dB²)

## SubFront — output 6, subwoofer

![SubFront: before, after, predicted](plots/SubFront.svg)

| # | freq Hz | Q | gain dB | purpose |
| --- | --- | --- | --- | --- |
| 1 | 58.520 | 3.7580 | -2.53 | cut |

* target `config:harman-subwoofer` over 20–100 Hz
* fit: RMS 1.55 → 1.27 dB, cut -2.53 dB, boost +0.00 dB, trim hint -0.06 dB, outside the ±1.5 dB tolerance
* level: 76.21 dB measured against 78.0 dB, trim +2.0 dB, residual -0.21 dB
* delay: 14.583 ms = 700 samples at 48000 Hz
* crossover: LRHPF_4/LRLPF_4 at 100 Hz, bass management -10 dB
* inputs: mlp (`subfront-mlp`, sha256 `00d22bd26940…`), seat-2 (`subfront-seat-2`, sha256 `fc6c72b8838b…`)
* note: trim carries the sub pair's balance as well as the level: -0.03 dB relative to the SPL solve, mean-preserved so the pair's level is unchanged
* note: the joint PEQ of the merged pair (SubBack, SubFront) is written on both legs: filtering each leg is the same as filtering their sum
* note: the next filter did not pay for itself (J 1.778 vs 1.701 dB²)

## SubBack — output 7, subwoofer

![SubBack: before, after, predicted](plots/SubBack.svg)

| # | freq Hz | Q | gain dB | purpose |
| --- | --- | --- | --- | --- |
| 1 | 58.520 | 3.7580 | -2.53 | cut |

* target `config:harman-subwoofer` over 20–100 Hz
* fit: RMS 1.55 → 1.27 dB, cut -2.53 dB, boost +0.00 dB, trim hint -0.06 dB, outside the ±1.5 dB tolerance
* level: 76.09 dB measured against 78.0 dB, trim +2.0 dB, residual -0.09 dB
* delay: 17.290 ms = 830 samples at 48000 Hz
* crossover: LRHPF_4/LRLPF_4 at 100 Hz, bass management -10 dB
* inputs: mlp (`subback-mlp`, sha256 `67ef430ed6ce…`), seat-2 (`subback-seat-2`, sha256 `736797c1ac76…`)
* note: trim carries the sub pair's balance as well as the level: +0.03 dB relative to the SPL solve, mean-preserved so the pair's level is unchanged
* note: the joint PEQ of the merged pair (SubBack, SubFront) is written on both legs: filtering each leg is the same as filtering their sum
* note: the next filter did not pay for itself (J 1.778 vs 1.701 dB²)

## Merged subwoofer pair

Reference `SubFront`; 2 seat(s) over 20–100 Hz.

| sub | gain dB | delay ms | samples | note |
| --- | --- | --- | --- | --- |
| SubBack | +0.00 | +2.7070 | 130 |  |
| SubFront | -0.07 | +0.0000 | 0 |  |

objective 2.50 → 0.38 dB², level error 1.31 → 0.35 dB, spread 0.81 → 0.36 dB
search cost: 1061 candidates, 4 passes

* note: SubFront is the loudest measured sub, so it is the 0 dB / 0 ms reference; every other figure is relative to it
* note: the sum wanted +0.07 dB of boost on SubBack, which is not free: it is stated as a cut on the others and a +0.07 dB trim on the merged pair
* note: the next filter did not pay for itself (J 1.778 vs 1.701 dB²)
* note: joint PEQ: 1 of 3 sections, -2.5 dB of cut against a 6 dB per-section cap

## Bass management

```
bass management: 1 managed + 2 subwoofer output(s), LR4 at 100 Hz, BM gain -10 dB
  out  channel      role       high-pass      low-pass        BM dB
  1    L            satellite  LRHPF_4 100    LRLPF_4 100     -10.0
  6    SubFront     sub        LRHPF_4 100    LRLPF_4 100     -10.0
  7    SubBack      sub        LRHPF_4 100    LRLPF_4 100     -10.0
  bass bus:   chain 2 (first spare output) -> outputs 6, 7  [BM_Mixer_9_2, Out_Mixer_1_5, Out_Mixer_1_6]
  redirect:   L -> bass bus at -10 dB (100 Hz low-pass)
  lfe:       LFE -> outputs 6, 7 at +0 dB
  lfe:      +10 dB owed, paid by the -10 dB bass-management gain (net +0 dB on the sub trim)
  sums:       3 pair(s), worst |sum|-1 = 0.000 dB (worst at 28.7175 Hz; legs -6.02/-6.02 dB at the corner)
              half a wavelength at 100 Hz is 1.72 m: the delays have to keep the sub and the satellite inside that or the room hears a hole the preset cannot see
  bus: 1 redirected feeds at -10 dB sum to -10.0 dB worst case in phase, -10.0 dB if uncorrelated (relative to one full-range channel)
  routing: declared as BM_Mixer_9_2, Out_Mixer_1_5, Out_Mixer_1_6 - mixer cells are preserved, not synthesised (docs/minidsp-xml.md §8), so pass --template to check a preset actually routes them
  checks:     OK
```

## Time alignment

* Relative to `L` (nobody named one, so the first arrival is the zero point), read at seat `mlp`.
* That speaker was given 12 ms of reserve (the shipped default, the reserve the reference rig used; offset mode `headroom`), so the offset actually applied is 12.000 ms and every output stays non-negative, as the device requires.
* Arrival mode `auto`, spread 2.583 ms across the set; nothing was clamped.
* The merged pair is timed as one output: `SubBack` carries 2.707 ms more than `SubFront`.

## Signal-path head-room

Worst-case digital level each output of the preset this plan writes would see, with its feeds summed **uncorrelated** at +0 dBFS per source channel (the clip point is +0 dBFS and the margin asked for is 6 dB).

| output | role | feeds | PEQ boost/cut dB | trim dB | worst dBFS | in phase dBFS | at reference dBFS | margin dB | risk |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| L | satellite | 1 | +0.00/-13.59 | +2.0 | -8.00 | -8.00 | -28.00 | +8.00 | ok |
| SubFront | sub | 3 | +0.00/-2.53 | +2.0 | +2.76 | +6.23 | -17.24 | -2.76 | clipping |
| SubBack | sub | 3 | +0.00/-2.53 | +2.0 | +2.82 | +6.29 | -17.18 | -2.82 | clipping |

* bass bus: 1 redirected feed(s) + the sub's own leg + an LFE paid +10.0 dB of its +10.0 dB offset land on output 6, 7
* worst case is the uncorrelated sum at +0.0 dBFS per source channel; the other model is published with it, and a plan that clears one and not the other is a plan that works for music and not for a test tone
* LFE is mixed 10.0 dB low; +10.0 dB of that is applied before the summing node (the bass-management stage pays it)
* PEQ cuts buy nothing back in a worst case (a -6 dB bell is flat everywhere else): 3 output(s) sum -13.6 dB of cut and spend 0.0 dB of boost

4 adjustment(s) would restore the margin:

- **SubFront** — `BM_DGain_6`, 6.02 dB: the LFE is mixed 10.0 dB low and this plan pays it 10.0 dB back before the summing node; not paying it is the single largest sub-head-room knob on a box like this (_the LFE plays 10.0 dB low: MSO's alternative is to pay it in the trim instead, which costs the same head-room_)
- **SubFront** — `DGain_6_0`, 2.8 dB: DGain_6_0 down by 2.8 dB (+2.0 to -0.8 dB) buys the rest (_2.8 dB less at the seat, and the SPL trim has to be re-run because every other channel kept its level_)
- **SubBack** — `BM_DGain_7`, 6.02 dB: the LFE is mixed 10.0 dB low and this plan pays it 10.0 dB back before the summing node; not paying it is the single largest sub-head-room knob on a box like this (_the LFE plays 10.0 dB low: MSO's alternative is to pay it in the trim instead, which costs the same head-room_)
- **SubBack** — `DGain_7_0`, 2.9 dB: DGain_7_0 down by 2.9 dB (+2.0 to -0.9 dB) buys the rest (_2.9 dB less at the seat, and the SPL trim has to be re-run because every other channel kept its level_)

## Using these files

- `plan.json` — this document as data, schema `minirew-optimizer-plan/1`.
- `peq/<channel>.rew.txt` — REW/`minidsp-rs` PEQ text (`Filter number, Freq Hz, Gain dB, Q`), one file per output that has filters.
- `flex-ht-settings.xml` — the Flex HT preset (`minirew xml validate` it before loading it on the box).
- `plots/<channel>.svg` — the figures above, one file per channel.
