# The optimiser's goldens (`mini-lu3.6`)

Recorded by [`../../../scripts/dev/report_goldens.py`](../../dev/report_goldens.py)
(`make report-goldens`, then read the diff), from the fixture session in
[`../../conftest.py`](../../conftest.py): one satellite and a sub pair at two seats, measured
on the fake backend, so every engine in the plan ran - SPL trims, delay alignment, bass
management, the multi-sub search, the PEQ fitter - without anyone touching a sound card.

| file | what it is |
| --- | --- |
| `plan.json` | the plan document, `minirew-optimizer-plan/1`, stamped `2026-12-25T10:00:00+00:00` |
| `report.md` | the markdown report, same content plotted by reference (`plots/` is not committed) |
| `plan-table.txt` | the table `minirew optimize` prints for a human |
| `rew/<channel>.txt` | the REW PEQ text, byte for byte |

## How they are compared

[`../../../test_report.py`](../../test_report.py) does not diff these files as text.

* **JSON and tables**: compared field by field, numbers inside `max(0.02, 1e-3 · |value|)`.
  A fitted filter is the output of a bounded least-squares solve; the shape of the answer is
  the contract, and the digit below the one the plan publishes (Hz to 3 dp, dB to 2 dp) is
  not. A plan that changed *structure* - a channel, a decision, a filter count, a warning -
  fails on the first differing key, with the path to it in the message.
* **Prose**: line by line against a skeleton with every number replaced, so a changed sentence
  is a failure and a reflowed number is not.
* **`rew/*.txt`**: byte for byte. That is a file format other tools read; there is nothing to
  be tolerant about.
* **Normalised in both copies before comparing**: the session's two absolute paths (each
  pytest run measures its own temp directory), sha256 digests, and ISO instants. Those belong
  to *a* measurement run, not to *this* one. That the hashes are correct is pinned elsewhere -
  `test_an_input_hash_is_the_file_it_claims_to_be` re-reads the files.

What is *not* in here on purpose: wall-clock timings. `minirew optimize` prints them and then
removes them from the published plan (`WALL_CLOCK_KEYS`), so a stamped run of the same session
is byte-identical and a re-record moves only what really changed.

## Re-recording

```console
$ make report-goldens
$ git diff --stat tests/golden/report && git diff tests/golden/report | head
```

Deliberately, in the same commit as the change that moved them, with a reason. A golden that
gets refreshed whenever the suite is red tells you nothing.
