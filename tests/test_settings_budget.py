"""The scope + settings-budget ADR stays true to the code (`mini-e39.3`).

[`docs/adr/0003-scope-and-settings-budget.md`](../docs/adr/0003-scope-and-settings-budget.md) is
the answer to "are we going to add X?" and "why is the default this rather than that?". Prose
rots, so this module makes every checkable claim in it checkable:

* **the surface counts are ratchets.** Seven numbers (config keys, serve settings, rig keys,
  CLI commands, CLI flags, environment variables, web-console controls) are pinned at their
  current value. A new
  user-facing setting must replace or default an existing one - if it genuinely cannot, the ADR
  is amended and the number moves in the same commit.
* **the defaults table is the live default.** Every row of Decision 4 is re-derived from
  `AppConfig()`, `DEFAULT_SWEEPS` and the `Rig` field defaults, so a default that moves without
  the table moving is a test failure rather than a stale document.
* **the defaults agree with the recorded rig.** Where `tests/fixtures/expected.json` states a
  choice (100 Hz LR4, cuts only, the 12 ms reserve, the Harman shelf), the shipped default is
  either that value or the difference is named in the ADR's deviation table - the ticket's
  acceptance criterion, as a test.
* **the parity matrix's `deliberately not` column resolves here.** Every such row in
  `docs/parity.md` has to be justified by a non-goal row in the ADR, so the two documents cannot
  drift into disagreeing about what "out of scope" means.

The ADR is the contract; this file only checks it against reality.
"""

from __future__ import annotations

import argparse
import dataclasses
import functools
import json
import re
import typing
from pathlib import Path

import pytest
from pydantic import BaseModel

from minirew.cli import build_parser
from minirew.config import AppConfig, Speaker
from minirew.delay import DEFAULT_HEADROOM_MS
from minirew.optimizer.multisub import DEFAULT_DELAY_BOUND_MS, DEFAULT_GAIN_BOUND_DB
from minirew.rig import Rig
from minirew.server.settings import ServerSettings
from minirew.signals import DEFAULT_SWEEPS
from minirew.target import HARMAN_BASS_LIFT

REPO = Path(__file__).resolve().parents[1]
ADR_PATH = REPO / "docs" / "adr" / "0003-scope-and-settings-budget.md"
README = REPO / "README.md"
PARITY = REPO / "docs" / "parity.md"
FIXTURE_EXPECTED = REPO / "tests" / "fixtures" / "expected.json"
UI_INDEX = REPO / "src" / "minirew" / "server" / "static" / "index.html"

#: The ratchet: what the surface is today, measured by the functions below. Raising one needs the
#: sentence Decision 3 asks for (what it costs, what it replaces or defaults, which step of the
#: scope sentence needs it) written into the ADR in the same commit.
MAX_CONFIG_KEYS = 85
MAX_SERVER_SETTINGS = 9
MAX_RIG_KEYS = 29
MAX_CLI_COMMANDS = 24
MAX_CLI_FLAGS = 258
MAX_ENV_VARS = 12
MAX_UI_CONTROLS = 43

RULE = (
    "a new user-facing setting must replace or default an existing one "
    "(docs/adr/0003-scope-and-settings-budget.md, Decision 3)"
)


# ------------------------------------------------------------------------- measuring the code


def config_setting_keys() -> list[str]:
    """Every key you can write in a config file, as dotted paths."""

    def walk(model: type[BaseModel], prefix: str) -> list[str]:
        out: list[str] = []
        for name, field in model.model_fields.items():
            if name == "source_path":  # the path the model loaded from, not a user key
                continue
            annotation = field.annotation
            for arg in typing.get_args(field.annotation):
                if isinstance(arg, type) and issubclass(arg, BaseModel):
                    annotation = arg
            if isinstance(annotation, type) and issubclass(annotation, BaseModel):
                out += walk(annotation, f"{prefix}{name}.")
            else:
                out.append(f"{prefix}{name}")
        return out

    return walk(AppConfig, "")


def server_setting_keys() -> list[str]:
    """The `serve` surface: `ServerSettings` fields an operator can actually set.

    `config` and `config_path` are plumbing (the retained config object and where it came
    from), and `backend` is the global `--backend` flag every command already carries -
    which is why the ADR's row says nine, not twelve.
    """
    plumbing = {"config", "config_path", "backend"}
    return [f.name for f in dataclasses.fields(ServerSettings) if f.name not in plumbing]


def rig_document_keys() -> list[str]:
    """The keys of a rig document (`[[positions]]`/`[[channels]]` count once each)."""
    return [field.name for field in dataclasses.fields(Rig)]


def _subparsers() -> argparse._SubParsersAction | None:  # noqa: SLF001
    for action in build_parser()._actions:  # noqa: SLF001 - argparse has no public hook
        if isinstance(action, argparse._SubParsersAction):  # noqa: SLF001
            return action
    return None


def cli_commands() -> set[str]:
    action = _subparsers()
    return set((action.choices or {}) if action else ())


def cli_flags() -> list[str]:
    """Long flags, one entry per (subcommand, flag) - what a user actually types."""
    action = _subparsers()
    if action is None:  # pragma: no cover
        return []
    return [
        f"{name} {option}"
        for name, sub in sorted(action.choices.items())
        for option in sorted(
            {
                string
                for act in sub._actions  # noqa: SLF001
                for string in act.option_strings
                if string.startswith("--")
            }
        )
    ]


def env_vars() -> set[str]:
    return {
        match
        for path in (REPO / "src").rglob("*.py")
        for match in re.findall(r"MINIREW_[A-Z0-9_]+", path.read_text(encoding="utf-8"))
    }


def ui_controls() -> int:
    html = UI_INDEX.read_text(encoding="utf-8")
    return len(re.findall(r"<input\b", html)) + len(re.findall(r"<select\b", html))


# ---------------------------------------------------------------------------- the ADR as data

ADR_TEXT = ADR_PATH.read_text(encoding="utf-8") if ADR_PATH.is_file() else ""


def section(heading: str, text: str = ADR_TEXT) -> str:
    """The body of the `## heading...` section, up to the next `## ` heading."""
    lines = text.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith(f"## {heading}"))
    body = lines[start + 1 :]
    end = next((i for i, line in enumerate(body) if line.startswith("## ")), len(body))
    return "\n".join(body[:end])


def tables(body: str) -> list[list[list[str]]]:
    """Every markdown table in `body`, each as rows of stripped cells (separator row dropped)."""
    out: list[list[list[str]]] = []
    rows: list[list[str]] = []
    for line in body.splitlines():
        if line.startswith("|"):
            cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
            if not all(set(cell) <= {"-", " ", ":"} for cell in cells):
                rows.append(cells)
        elif rows:
            out.append(rows)
            rows = []
    if rows:
        out.append(rows)
    return out


def _plain(cell_text: str) -> str:
    return cell_text.replace("`", "").replace("*", "").strip()


def keyed_rows(heading: str) -> dict[str, list[str]]:
    """The first table of `## heading`, keyed by its (markup-stripped) first cell."""
    for table in tables(section(heading)):
        return {_plain(row[0]): row for row in table[1:]}
    raise AssertionError(f"no table in the ADR's '{heading}' section")  # pragma: no cover


def cell(rows: dict[str, list[str]], label: str) -> str:
    """Everything a row says after its label, as one string."""
    assert label in rows, f"the ADR has no row starting '{label}': {sorted(rows)}"
    return " ".join(rows[label][1:])


@functools.lru_cache(maxsize=1)
def defaults_rows() -> dict[str, list[str]]:
    return keyed_rows("Decision 4")


@pytest.fixture(scope="module")
def adr() -> str:
    assert ADR_PATH.is_file(), f"missing {ADR_PATH}"
    return ADR_TEXT


# ---------------------------------------------------------------------- the surface budget


class TestTheSurfaceIsRatcheted:
    """Each count is today's number; growing one is the ADR amendment Decision 3 asks for."""

    def test_config_keys(self) -> None:
        keys = config_setting_keys()
        assert len(keys) <= MAX_CONFIG_KEYS, (
            f"the config file has grown to {len(keys)} keys (was {MAX_CONFIG_KEYS}): {RULE}. "
            f"Keys: {sorted(keys)}"
        )

    def test_server_settings(self) -> None:
        keys = server_setting_keys()
        assert len(keys) <= MAX_SERVER_SETTINGS, (
            f"the serve surface has grown to {len(keys)} settings "
            f"(was {MAX_SERVER_SETTINGS}): {RULE}. Keys: {sorted(keys)}"
        )

    def test_rig_keys(self) -> None:
        keys = rig_document_keys()
        assert len(keys) <= MAX_RIG_KEYS, (
            f"the rig document has grown to {len(keys)} keys (was {MAX_RIG_KEYS}): {RULE}"
        )

    def test_cli_commands(self) -> None:
        commands = cli_commands()
        assert len(commands) <= MAX_CLI_COMMANDS, (
            f"the CLI has grown to {len(commands)} commands (was {MAX_CLI_COMMANDS}): {RULE}"
        )

    def test_cli_flags(self) -> None:
        flags = cli_flags()
        assert len(flags) <= MAX_CLI_FLAGS, (
            f"the CLI has grown to {len(flags)} flags (was {MAX_CLI_FLAGS}): {RULE}. "
            "First check whether an existing flag or config key can carry the intent."
        )

    def test_environment_variables(self) -> None:
        found = env_vars()
        assert len(found) <= MAX_ENV_VARS, (
            f"{len(found)} MINIREW_* environment variables (was {MAX_ENV_VARS}): {RULE}. "
            f"Found: {sorted(found)}"
        )

    def test_web_console_controls(self) -> None:
        count = ui_controls()
        assert count <= MAX_UI_CONTROLS, (
            f"the web console's static shell has {count} controls (was {MAX_UI_CONTROLS}): "
            f"{RULE}. Decision 6: the UI exposes what the model has and grows no knobs of its "
            "own - a rig field belongs in the profile document."
        )

    def test_the_adr_quotes_the_same_counts(self) -> None:
        """Each count is stated, measured, and stated *in its own row* of the ADR's table."""
        rows = keyed_rows("Context")

        def row_for(fragment: str) -> list[str]:
            for label, row in rows.items():
                if fragment in label:
                    return row
            raise AssertionError(f"the ADR's surface table has no row matching {fragment!r}")

        for fragment, measured in (
            ("config-file keys", len(config_setting_keys())),
            ("server settings", len(server_setting_keys())),
            ("rig-document keys", len(rig_document_keys())),
            ("minirew subcommands", len(cli_commands())),
            ("long CLI flags", len(cli_flags())),
            ("environment variables", len(env_vars())),
            ("web console", ui_controls()),
        ):
            row = row_for(fragment)
            assert row[1] == f"**{measured}**", (
                f"the ADR's {fragment!r} row quotes {row[1]!r} but the code measures "
                f"{measured}; move the table and the ratchet together, never one alone"
            )


# ----------------------------------------------------------------- the defaults, from the code

CFG = AppConfig()
RIG_DEFAULTS = {field.name: field.default for field in dataclasses.fields(Rig)}
SPL_TARGET_DEFAULT = float(Speaker.model_fields["spl_target_db"].default)


def expected_defaults() -> dict[str, list[str]]:
    """`{defaults-table row: [strings its row must contain]}`, every one derived from the code."""
    sat, sub, full = (DEFAULT_SWEEPS[k] for k in ("satellite", "sub", "full"))
    head = CFG.headroom
    audio, mic, target, opt, bass, log, api = (
        CFG.audio,
        CFG.mic,
        CFG.target,
        CFG.optimizer,
        CFG.bass_management,
        CFG.logging,
        CFG.api,
    )
    return {
        "satellite sweep": [
            f"{sat.low_hz:g} Hz",
            f"{sat.high_hz / 1000:g} kHz",
            f"{sat.duration_s:.1f} s",
            f"{sat.leading_silence_s * 1000:g} ms lead",
            f"{sat.trailing_silence_s * 1000:g} ms tail",
            f"{sat.fade_ms:g} ms fade",
        ],
        "subwoofer sweep": [
            f"{sub.low_hz:g} – {sub.high_hz:g} Hz",
            f"{sub.duration_s:.1f} s",
            f"{sub.trailing_silence_s * 1000:g} ms tail",
        ],
        "full-range sweep": [
            f"{full.low_hz:g} Hz – {full.high_hz / 1000:g} kHz",
            f"{full.duration_s:.1f} s",
        ],
        "sweep level": [
            f"{abs(sat.level_dbfs):g} dBFS",
            f"clip_retry_step_db = {RIG_DEFAULTS['clip_retry_step_db']:.1f}",
            f"max_clip_retries = {RIG_DEFAULTS['max_clip_retries']}",
        ],
        "sample rate / block": [f"{audio.samplerate / 1000:g} kHz / {audio.blocksize}"],
        "smoothing (fit band)": [str(target.smoothing)],
        "smoothing (stored curves)": [", ".join(mic.smoothing)],
        "SPL weighting / weight": [f"{str(mic.weighting).upper()}, {mic.time_weight}"],
        "SPL target": [f"{SPL_TARGET_DEFAULT:.1f} dB"],
        "target curve": [str(target.kind), f"+{HARMAN_BASS_LIFT.bass_gain_db:g} dB bass lift"],
        "EQ policy": ["cut_only = true"],
        "filters per output": [str(opt.max_filters_per_output)],
        "head-room budget": [
            f"{opt.max_total_gain_db:.1f} dB summed boost",
            f"{opt.max_total_cut_db:.1f} dB summed cut",
        ],
        "filter ranges": [
            f"{opt.min_frequency_hz:g} Hz – {opt.max_frequency_hz / 1000:g} kHz",
            f"{abs(opt.min_gain_db):g} to +{opt.max_gain_db:g} dB",
            f"Q {opt.min_q:g}–{opt.max_q:g}",
            f"{opt.gain_step_db:g} dB step",
            f"min_useful_q = {opt.min_useful_q:.1f}",
            f"≤{opt.null_max_hz:g} Hz",
            f"≤{opt.null_max_depth_db:g} dB",
        ],
        "fit tolerance / give-up": [
            f"{opt.target_tolerance_db:g} dB tolerance",
            f"{opt.max_target_error_db:.1f} dB",
            f"{opt.time_budget_s:g} s per channel",
        ],
        "multi-sub bounds": [f"±{DEFAULT_DELAY_BOUND_MS:g} ms", f"±{DEFAULT_GAIN_BOUND_DB:g} dB"],
        "delay head-room": [f"{DEFAULT_HEADROOM_MS:.1f} ms"],
        "crossover": [f"{bass.crossover_hz:g} Hz", f"{bass.family}{bass.order}"],
        "centre corner": [f"{bass.center_hz:g} Hz"],
        "bass-management gain": [
            f"{abs(bass.gain_db):.1f} dB",
            f"+{bass.lfe_offset_db:.1f} dB",
            "lfe_through_bm_gain = true",
        ],
        "signal-path budget": [
            f"mode `{head.mode}`",
            f"margin **{head.margin_db:.1f} dB**",
            f"sums `{head.correlation}`",
            f"source **{head.reference_dbfs:g} dBFS**",
        ],
        "IR window": [
            f"{RIG_DEFAULTS['ir_length_s']:g} s length",
            f"{RIG_DEFAULTS['ir_pre_roll_s'] * 1000:g} ms pre-roll",
            f"{RIG_DEFAULTS['arrival_threshold_db']:g} dB arrival threshold",
        ],
        "QC thresholds": [f"min_snr_db = {RIG_DEFAULTS['min_snr_db']:.1f}"],
        "runs / artefacts": [f'runs_root = "{CFG.runs_root}"'],
        "logging": [str(log.level), "text"],
        "API": [f"{api.bind}:{api.port}"],
    }


class TestTheDefaultsTableIsTheCode:
    def test_every_row_of_the_table_is_checked(self) -> None:
        """No row of Decision 4 is left unchecked, in either direction."""
        documented, checked = set(defaults_rows()), set(expected_defaults())
        assert documented == checked, (
            "the ADR's defaults table and this test must cover the same rows: "
            f"ADR-only {sorted(documented - checked)}, test-only {sorted(checked - documented)}"
        )

    @pytest.mark.parametrize("label", sorted(expected_defaults()))
    def test_documented_default_is_the_live_default(self, label: str) -> None:
        row = cell(defaults_rows(), label)
        missing = [piece for piece in expected_defaults()[label] if piece not in row]
        assert not missing, f"'{label}': the ADR says {row!r} but the code says {missing}"

    def test_cut_only_is_the_shipped_policy(self) -> None:
        assert CFG.optimizer.cut_only is True

    def test_the_reference_defaults_are_the_reference_rig(self) -> None:
        assert CFG.bass_management.crossover_hz == 100.0
        assert CFG.target.kind == "harman"
        assert CFG.optimizer.max_filters_per_output == 10


# ------------------------------------------------- the recorded rig agrees, or it is listed

RECORDED = json.loads(FIXTURE_EXPECTED.read_text(encoding="utf-8"))["expected"]


class TestDefaultsAgainstTheRecordedRig:
    """`expected.json` is the regression target: a difference must be stated, not discovered."""

    def test_crossover_is_the_recorded_lr4_at_100_hz(self) -> None:
        crossover = RECORDED["crossover"]
        assert CFG.bass_management.crossover_hz == crossover["satellites_hz"]
        assert f"{CFG.bass_management.family}{CFG.bass_management.order}" == crossover["topology"]
        assert crossover["device_hp_type"].startswith(CFG.bass_management.family)
        assert crossover["device_hp_type"].endswith(f"_{CFG.bass_management.order}")
        assert "100 Hz" in cell(defaults_rows(), "crossover")

    def test_cut_only_matches_a_record_of_cuts_only(self) -> None:
        # MSO's export is all cuts (a fixed 6.0 dB deep) and the satellites carry no PEQ at all.
        assert abs(RECORDED["mso"]["peq_cut_depth_db"]) == 6.0
        assert RECORDED["peq"]["satellite_active_sections"] == 0
        assert CFG.optimizer.cut_only is True

    def test_the_delay_reserve_is_the_recorded_one(self) -> None:
        assert RECORDED["time_alignment"]["reference_delay_ms"] == DEFAULT_HEADROOM_MS

    def test_the_target_is_the_recorded_harman_shelf(self) -> None:
        assert CFG.target.kind == "harman"
        assert HARMAN_BASS_LIFT.bass_gain_db == pytest.approx(6.0)

    def test_every_difference_from_the_record_is_in_the_deviation_table(self) -> None:
        """Each known delta is stated with both numbers, not left to be discovered."""
        deviations = keyed_rows("Decision 5")
        required = {
            "bass_management.center_hz": [
                f"{RECORDED['crossover']['satellites_hz']:g} Hz",
                f"{CFG.bass_management.center_hz:g} Hz",
            ],
            "layout.speakers[].spl_target_db": [
                f"{RECORDED['spl']['reference_spl_db']:g} dB",
                f"{SPL_TARGET_DEFAULT:.1f} dB",
            ],
            "sweep play level": [
                f"{abs(RECORDED['spl']['sweep_level_dbfs']):g} dBFS",
                f"{abs(DEFAULT_SWEEPS['satellite'].level_dbfs):g} dBFS",
            ],
            "no PEQ on the satellites": ["no PEQ", "cut"],
            "the delay reference speaker": ["L", "earliest_arrival"],
        }
        for label, pieces in required.items():
            row = cell(deviations, label)
            missing = [piece for piece in pieces if piece not in row]
            assert not missing, f"deviation '{label}' must name both numbers, missing {missing}"
        assert set(deviations) == set(required), (
            "Decision 5 lists exactly the differences from the record; if a default moved, "
            "say so in the same commit"
        )

    def test_no_recorded_number_is_missing_from_the_adr(self) -> None:
        """Anything the record states that shapes a default appears somewhere in the ADR."""
        for needle in (
            f"{RECORDED['crossover']['pre_mso_c_hz']:g} Hz",  # the earlier C corner
            f"{RECORDED['mso']['subback_delay_ms']:g} ms",  # MSO's sub-to-sub delay
            f"{RECORDED['mso']['lfe_compensation_db']:.1f} dB",  # the LFE arithmetic
        ):
            assert needle in ADR_TEXT, f"the record states {needle}; the ADR never mentions it"


# --------------------------------------------------------------------- the ADR's other promises


class TestTheAdrIsWiredIn:
    def test_it_exists_and_is_linked_from_the_readme(self) -> None:
        assert ADR_PATH.is_file(), "the scope / settings-budget ADR is missing"
        readme = README.read_text(encoding="utf-8")
        assert "docs/adr/0003-scope-and-settings-budget.md" in readme, (
            "the README must link the ADR - the ticket's acceptance criterion"
        )
        # ... and quote the same budget, so the two pages cannot disagree about the surface.
        for phrase in (
            f"{len(config_setting_keys())} config keys",
            f"{len(server_setting_keys())} serve settings",
            f"{len(rig_document_keys())} rig keys",
            f"{len(cli_commands())} commands",
            f"{len(cli_flags())} flags",
            f"{len(env_vars())} environment variables",
            f"{ui_controls()} web-console controls",
        ):
            assert phrase in readme, f"the README's settings budget is stale about {phrase!r}"

    def test_parity_matrix_resolves_its_refusals_here(self) -> None:
        assert "0003-scope-and-settings-budget.md" in PARITY.read_text(encoding="utf-8"), (
            "docs/parity.md's `deliberately not` column must resolve to the ADR, not a ticket"
        )

    def test_every_deliberately_not_capability_is_justified_in_the_adr(self) -> None:
        """No `deliberately not` row in parity.md may be a refusal this ADR has not argued for."""
        justified = [
            (re.compile(r"RTA", re.I), "RTA"),
            (re.compile(r"waterfall|spectrogram|cumulative spectral", re.I), "waterfall"),
            (re.compile(r"distortion", re.I), "distortion"),
            (re.compile(r"\bFIR\b", re.I), "FIR"),
            (re.compile(r"exported biquad|coefficient", re.I), "coefficient"),
            (re.compile(r"\bGUI\b|filter editing", re.I), "GUI"),
            (re.compile(r"phase|group.delay", re.I), "phase"),
            (re.compile(r"pdf", re.I), "PDF"),
            (re.compile(r"surround|per-seat", re.I), "per-seat"),
        ]
        adr = ADR_TEXT.lower()
        refusals = []
        for line in PARITY.read_text(encoding="utf-8").splitlines():
            cells = [text.strip() for text in line.strip().strip("|").split("|")]
            if len(cells) >= 2 and cells[1].startswith("`deliberately not`"):
                refusals.append(cells[0])
        assert refusals, "docs/parity.md has no `deliberately not` rows to justify"
        for capability in refusals:
            for pattern, needle in justified:
                if pattern.search(capability):
                    assert needle.lower() in adr, (
                        f"docs/parity.md refuses {capability!r}; the ADR must justify it "
                        f"(looked for {needle!r})"
                    )
                    break
            else:  # pragma: no cover - fires if parity.md grows a refusal quietly
                raise AssertionError(
                    f"docs/parity.md refuses {capability!r}, which this test does not know: "
                    "add it to the ADR's non-goals and to the keyword list here"
                )

    def test_every_non_goal_row_has_a_reopening_trigger(self) -> None:
        rows = keyed_rows("Decision 2")
        thin = [label for label, row in rows.items() if len(row) < 4 or not row[-1].strip()]
        assert not thin, f"non-goal rows without a 'reopen when' cell: {sorted(thin)}"

    def test_open_work_is_not_claimed_as_out_of_scope(self) -> None:
        """A ticket is `open`, not a non-goal; the ADR separates the two and must keep doing it.

        `mini-lu3.9` (REW-measurement import) is not in the list any more: it landed as
        `minirew optimize --from-rew`, and the ADR now names it as landed work rather than as
        open work.  A landed ticket must still not turn up in Decision 2's non-goal rows.
        """
        open_tickets = ("mini-lu3.10", "mini-pep.4", "mini-pep.7")
        listed = " ".join(keyed_rows("Decision 2"))
        for ticket in open_tickets + ("mini-lu3.9",):
            assert ticket in ADR_TEXT, f"{ticket} should be named in the ADR"
            assert ticket not in listed, f"{ticket} has a ticket - it is not a non-goal"

    def test_the_escape_hatch_surfaces_are_named(self) -> None:
        body = section("Decision 6")
        for surface in ("/api/profiles", "xml write --plan", "MINIREW_", "--remote"):
            assert surface in body, f"Decision 6 must name the {surface} escape hatch"

    def test_the_placement_order_is_stated(self) -> None:
        """Decision 3's rule is the one the ratchet message quotes, so they must agree."""
        body = section("Decision 3")
        for step in ("replace", "default", "rig key", "config key", "CLI flag", "web-UI control"):
            assert step in body, f"Decision 3 must keep the '{step}' step of the placement order"
