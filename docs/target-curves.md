# Target curves

Everything the optimiser aims at lives in [`src/minirew/target.py`](../src/minirew/target.py).
A *target* is a magnitude curve in dB that a measured response is asked to follow; this
document is the whole contract: how a curve file is read, what the parametric knobs do, how
one curve becomes a different target for a satellite and for a subwoofer, how a measured
level is reduced to a trim, and how all of it is stored in a run directory.

The reference for every number here is real vendored user data, not a curve invented in a
test: [`tests/fixtures/target/harman_target_curve.txt`](../tests/fixtures/target/harman_target_curve.txt),
the MSO target curve from the pinned 5.2 rig.  Its own upstream note (quoted in
`tests/fixtures/README.md`) is *"I use the Harman curve (which boosts bass by 6db)"*, and
that sentence is the house default: **a Harman-shaped curve with +6 dB of bass lift**.

```
# Freq(Hz) Magnitude(dB) Phase(degrees)
20 5.99147 -5.55119
20.1503 5.99121 -5.59574
...
400 0.0306274 -7.86997
```

+5.99 dB at 20 Hz, back to ~0 dB by 400 Hz, 401 log-spaced rows, phase column ignored.

---

## 1. Reading a curve file

```python
from minirew.target import load_target_curve

curve = load_target_curve("tests/fixtures/target/harman_target_curve.txt")
curve.band_hz            # (20.0, 400.0) - what the file actually defines
curve.gain_at(20.0)      # 5.99147
curve.gain_at(20_000.0)  # 0.0306 - held flat above the top of the file
curve.evaluate(grid)     # the curve on your measurement grid, in dB
```

The file format is the one REW and MSO write:

| rule | detail |
| --- | --- |
| columns | `Freq(Hz)`, `Magnitude(dB)`, and an optional third `Phase(degrees)` column |
| separator | whitespace or commas, either is fine |
| comments | a line starting with `#`, `%`, `;` or `//` is a comment |
| header | a comment with exactly one word per column **and** at least one documented column name is the column header, and it has to name the documented columns; every other comment is a title and is ignored |
| order | frequency first, ascending (an unsorted file is sorted for you); no duplicate frequencies |
| size | at least two rows, frequencies in hertz (> 0 and < 100 kHz) |

Anything else is refused with `TargetCurveError`, and the message quotes the contract
rather than guessing:

```
target.txt:1: column 1 is 'Time(s)', which is not a documented column name; a target curve
file holds "# Freq(Hz) Magnitude(dB) [Phase(degrees)]" - one frequency and one magnitude
per line, an optional third phase column, and a '#' header naming them
```

The same shape of message comes back for swapped columns, a fourth column, a row of text, a
repeated frequency, or a frequency column that is actually radians per second.  Guessing
here would mean optimising a room against a time axis.

**The phase column is dropped.** This is a magnitude-only optimiser: a phase column that
was never measured at the listening position would only invite the fitter to chase it.  It
is still recorded (`meta["phase_column"] == "ignored"`), and a caller who genuinely wants
it passes `keep_phase=True` and gets it on `curve.phase_deg`.

**A curve shorter than the measurement band is held flat, not zero.** The vendored file
ends at 400 Hz, and "flat above 400 Hz" is what the user meant; `evaluate` therefore holds
the end value outside the band.  Where you want that to be explicit in the object (so a
satellite target really extends to 20 kHz) say so at load time:

```python
curve = load_target_curve(path, extend_to_hz=(20.0, 20_000.0))
```

Two more load-time knobs: `shaping=Shaping(...)` adds the parametric terms on top of the
file, and `smoothing="1/6"` smooths the result the way a report shows it.

---

## 2. Shaping: the parametric variants

`Shaping` is three additive terms, all in dB, all neutral at `0.0`, so `Shaping()` composes
nothing and a loaded file stays exactly as written:

| knob | default | what it does |
| --- | --- | --- |
| `bass_gain_db` | `0.0` | low-shelf level, dB (positive = bass lift) |
| `bass_corner_hz` | `105.0` | where that shelf is down **half** its level |
| `bass_slope_db_per_octave` | `24.0` | the shelf's asymptotic skirt slope |
| `presence_gain_db` | `0.0` | presence bump level, dB |
| `presence_hz` | `3000.0` | bump centre |
| `presence_width_oct` | `2.0` | bump half-gain width, octaves |
| `tilt_db_per_octave` | `0.0` | wideband tilt, dB/octave |
| `tilt_reference_hz` | `1000.0` | the frequency the tilt pivots on |

The shapes themselves are plain functions, exported and tested on their own:

* **bass shelf** - `gain / (1 + (f/fc)^(s/6.02))`, i.e. a logistic in log-frequency.  Flat
  at `gain` deep in the bass, exactly `gain/2` at the corner, and `s` dB/octave on the skirt
  (12 looks first-order, 24 is the steeper skirt a 4th-order - or MSO's fitted - shelf has).
* **presence bump** - a Gaussian in log-frequency with half-gain width `presence_width_oct`;
  the shape a wide peaking filter makes.  A target is not a filter, so it has no Q.
* **wideband tilt** - a straight line, `db_per_octave * log2(f / reference_hz)`, zero at the
  reference so a tilt never moves the level the channel was trimmed at.

Each knob is monotone in its own gain (a test walks every one of them and checks the curve
only moves the way its name says), which is what makes "try +9 dB of bass instead" a
comparison rather than a coin flip.  Out-of-range knobs (`tilt_db_per_octave=40`,
`bass_slope_db_per_octave=1`, `bass_gain_db=nan`) are refused at construction.

### The house default

`HARMAN_BASS_LIFT` is `Shaping(bass_gain_db=6.0)` - the +6 dB bass lift of the user's notes,
everything else neutral, with the corner and skirt that fit their file.  `harman_target()`
builds the curve from it:

```python
from minirew.target import harman_target, curve_preset

harman_target().gain_at(20.0)                 # +6.0 dB
harman_target().gain_at(2_000.0)              # ~0.0
curve_preset("flat", grid=grid, shaping=Shaping(tilt_db_per_octave=-2.0))
```

Over the 20-400 Hz band the vendored file covers, `harman_target()` and
`harman_target_curve.txt` differ by less than **0.05 dB** - a test pins it.  That is the
only reason the corner is 105 Hz and the skirt 24 dB/oct: those two numbers are a fit to the
curve the user actually optimised with, not a taste.  A variant is a number change
(`harman_target(shaping=HARMAN_BASS_LIFT.with_(bass_gain_db=9.0))`), not a new file.

---

## 3. Per channel class: what each speaker is asked to play

Bass management is the whole idea.  A satellite crossed at 100 Hz cannot play 40 Hz, so
asking it to hit the curve's bass lift is a request for a filter that will clip instead of
helping; a sub crossed at 100 Hz has nothing above 100 Hz to equalise.  `TargetSet` cuts one
curve at the crossover:

```python
from minirew.target import TargetSet, load_target_curve

targets = TargetSet(curve=load_target_curve(path, extend_to_hz=(20.0, 20_000.0)))
targets.band_for("subwoofer")          # (20.0, 100.0)
targets.band_for("satellite")          # (100.0, 20000.0)
targets.curve_for("satellite")         # the flat part: the lift is not its job
targets.curve_for("subwoofer")         # the shelf: the lift is exactly its job

assignment = targets.assignment("SubFront", "sub")   # what one channel aims at
assignment.error_db(measured_db, freqs)              # zero outside the channel's band
```

| class | band | why |
| --- | --- | --- |
| satellite | crossover .. top of the curve | its bass is the sub's, LR4 in the vendored rig at 100 Hz |
| subwoofer | bottom of the curve .. crossover | that is where the +6 dB lift lives |
| LFE-carrying | same band, plus `lfe_offset_db` available | the decoder re-embeds LFE 10 dB above bass-managed content |

`assignment(...)` accepts a name, a dict, a `config.Speaker` (which carries `role`) or a
`rig.ChannelSpec` (which carries `kind`), so a layout or a rig can be resolved in one call:

```python
for assignment in targets.assignments_for(config.layout.speakers):
    print(assignment.summary())
```

**LFE is a level, not a shape.** A sub that carries LFE has to be able to play the curve's
*shape* 10 dB hotter when the decoder sends LFE instead of bass-managed bass.  Folding
+10 dB into the magnitude target would have the PEQ fitter equalise a slope that is not
there, so the offset lives in `assignment.lfe_level_db(freqs)` (the curve + 10 dB inside
the 20-120 Hz LFE band, the plain curve outside it) and is refused for a channel that does
not carry LFE.  Which channels do is `lfe_channels`: `None` (default) means "every
subwoofer", which is right for any 5.x layout; pass a list to say exactly which ones
(a 2.0 rig run "Large" would name its mains), or `()` for none.

Every accessor takes the caller's frequency grid and interpolates in log frequency, and
`curve.on_grid(freqs)` / `targets.gridded(freqs)` return curves whose grid *is* the
measurement grid - so a target is never silently compared against a curve on another grid.

---

## 4. Offset by reference level

Before any filter is designed, the level difference between a measurement and the target is
one number - REW's "offset by reference level":

```python
offset = target.offset_by_reference_level(measured_spl_db, freqs, band_hz=(100.0, 8_000.0))
offset.offset_db      # measured dB SPL minus target dB SPL, averaged over the band
offset.curve_db       # the measurement after that trim: measured - offset_db
offset.residual_db    # what is left for the PEQ fitter (zero outside the band)
offset.summary()      # "+2.04 dB (mean over 100-8000 Hz) vs harman; residual mean 1.31 dB"
```

`method="mean"` is the arithmetic average of the difference; `method="median"` is the same
thing robust to a couple of huge room modes that the PEQ - not the trim - should be fixing.
A band is usually the channel's own band: a satellite's 30 dB bass-mode reading below its
crossover must not drag its trim down, and `band_hz` is what excludes it.

`minirew.spl.solve_gain_trims` decides the trim from SPL readings at a reference frequency;
this is the same arithmetic expressed against the *curve*, which is what the optimiser's
cost function minimises.

---

## 5. Storage: a run records the exact target it used

Curves, sets, assignments and offsets all serialize to the same tagged payload
(`schema = "minirew.target.v1"`), with a `fingerprint()` that is a hash of the grid and the
levels:

```python
path = targets.write_json("runs/2026-12-25--kitchen/target.json")   # or .to_json_dict()
TargetSet.read_json(path).fingerprint == targets.fingerprint        # True
assignment.write_json("runs/.../target-SubFront.json")
```

`TargetAssignment.to_json_dict()` is self-contained - channel, class, band, LFE role, the
full curve and the curve's fingerprint - so one JSON file per channel in the run directory
answers "which curve produced these filters" forever.  Reading one back re-checks the
stored fingerprint against the stored numbers: an edited file fails with

```
stored curve for SubFront does not match its fingerprint (a4b3... != 9f12...):
the file was edited after it was written
```

Payloads are plain JSON arrays of floats, so a report can diff two runs' targets without
this library loaded.

---

## 6. From the config file

`[target]` in `minirew.toml` is the operator-facing surface
([`configs/minirew.example.toml`](../configs/minirew.example.toml)): `kind` of
`flat` / `harman` / `points` / `file`, plus `shelf_db`/`shelf_hz`, `tilt_db_per_octave`,
`smoothing` and `max_frequency_hz`.  Two methods hand it to this library:

```python
from minirew.config import AppConfig

config = AppConfig()
curve = config.target.resolve()                 # a minirew.target.TargetCurve
targets = config.target.target_set(config.layout)
```

`resolve()` is exactly `evaluate()` - the same curve the config section describes, sampled
at its own breakpoints (and the shelf's corners, so a hard corner is a node), widened to
`max_frequency_hz` and smoothed to `smoothing`.  `target_set()` additionally cuts it per
class, taking the crossover from the layout's satellite bands (the shipped layout says
100 Hz) and marking the layout's subs as the LFE carriers.

One naming note: `config.TargetCurve` is the *TOML section* (a pydantic model) and
`target.TargetCurve` is the *curve* (a grid and its levels).  `resolve()` is the bridge
from one to the other.

---

## 7. What this module deliberately does not do

* **No absolute SPL.** A curve is relative dB; the channel trim from `minirew.spl` supplies
  the level, and section 4 is where the two meet.
* **No phase, no minimum-phase reconstruction.** `phase_deg` is stored when asked for and
  used by nothing here.
* **No filters.** A target is an aim, not a biquad; the constrained PEQ fitter
  (mini-lu3.3) is the consumer of `error_db` and `residual_db`.
* **No invented "Harman" tables.** The curves here are the vendored user file, and the one
  parametric curve shipped as a default is fitted to it and tested against it.
