# Golden files: what this repo's own code is expected to produce

Everything in `tests/fixtures/` is **vendored** - somebody else's real file, pinned to an
upstream commit and hash-checked by `tests/fixtures/expected.json` (`make fixtures`).
Nothing that this repo *generates* belongs there, because the manifest would then claim to
have fetched it from upstream.

A golden is different: it is the committed output of one of our own writers, and a test
regenerates it and compares bytes.  It can only drift if the code changed on purpose, which
is the point - the same property the vendored fixtures give for inputs, applied to outputs.

| file | produced by | asserted in |
| --- | --- | --- |
| `minidsp/plan.toml` | hand: a write plan for the reference 5.2 room, every number taken from `tests/fixtures/expected.json` (except the one deliberate `+1 dB` the second preset is named for) | read as the fixture plan by every golden test |
| `minidsp/flex-htx-from-plan.xml` | `minirew xml write --template tests/fixtures/minidsp/Flex\ HTx-settings-2.xml --plan tests/golden/minidsp/plan.toml --stamp 2024-06-15T09:00:00Z --out tests/golden/minidsp/flex-htx-from-plan.xml` | `tests/test_minidsp_config_write.py::TestGoldenFile` - byte for byte |
| `minidsp/inspect-settings-2.txt` | `minirew xml inspect tests/fixtures/minidsp/Flex\ HTx-settings-2.xml` | `tests/test_minidsp_xml_cli.py::TestInspect` - the table, line for line |
| `minidsp/diff-settings-2-to-bumper.txt` | `minirew xml diff` over the reference pair (A vs `-extradbbumpright.xml`) | `tests/test_minidsp_xml_cli.py::TestDiff` - the one value change, the three text-only ones and the verdict line |
| `minidsp/validate-settings-2.txt` | `minirew xml validate tests/fixtures/minidsp/Flex\ HTx-settings-2.xml` | `tests/test_minidsp_xml_cli.py::TestValidate` - the check tally of a clean preset |

To re-record it deliberately (after changing the writer, the plan or the template):

```bash
.venv/bin/python -m minirew.cli xml write \
    --template tests/fixtures/minidsp/Flex\ HTx-settings-2.xml \
    --plan tests/golden/minidsp/plan.toml \
    --stamp 2024-06-15T09:00:00Z \
    --out tests/golden/minidsp/flex-htx-from-plan.xml
git diff --stat tests/golden/          # read it: every line must be explainable by the plan
```

`--stamp` is what makes the file reproducible at all: it pins `<lastsaved>`, and
`<timestamp>` is only bumped by one from the template's value, so nothing in the golden
depends on when it was generated.

The three `.txt` snapshots are the `minirew xml inspect|diff|validate` tables themselves - those
commands' user interface - and paths inside them are recorded relative to the repository root, so
they are portable between machines.  To re-record all three deliberately (after changing a table, a
check or the verdict wording):

```bash
make snapshots          # scripts/dev/minidsp_snapshots.py
git diff tests/golden/  # read it: every changed line must be the change you made on purpose
```
