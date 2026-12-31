"""The clock, the timezone and the locale: what a run must never be able to notice (``mini-hv3.6``).

The other half of hermeticity.  ``tests/test_hermetic.py`` keeps the network out; this module
keeps *when* out, because three things used to be able to change a result quietly:

* **the wall clock**.  Run ids, ``manifest.json``, a plan's ``generated_at`` and a preset's
  ``<lastsaved>`` are all stamps, so a run recorded at 09:00 and the same run recorded at 21:00
  used to differ in bytes with nothing wrong in the data.  The fix is a seam:
  :func:`minirew.util.utc_now` is the only call in the package that asks a clock what time it
  is, and ``frozen_clock`` replaces that binding - and every module that imported it - for one
  test.  The byte-identity claim is then checkable in one run instead of two runs eight hours
  apart: freeze the clock at two instants eight hours apart, build, and the artefacts have to be
  the same bytes.
* **the timezone**.  Everything that stamps uses UTC-aware times, so ``TZ`` cannot move a stamp;
  ``scripts/ci/test.sh`` exports ``TZ=UTC`` and the conftest pins it again inside the process,
  and one test here puts the machine in UTC+14 to prove the artefacts do not care.
* **the locale**.  A decimal point and a thousands separator are locale-shaped, and a child
  process inherits the parent's environment, so the pin is exported, not just set.

If any of these goes red, something started reading the wall clock, the zone or the collation
again - which is exactly the regression the ticket is about.
"""

from __future__ import annotations

import json
import locale
import os
import re
import subprocess
import sys
import time
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import conftest
from conftest import (
    FROZEN_INSTANT,
    PINNED_TZ,
    REPORT_STAMP,
    VENDOR_PRESET,
    freeze_clock,
)
from minirew import util
from minirew.minidsp.config_io import loads as load_settings
from minirew.report import plan_from_session, write_artifacts
from minirew.server.store import ProfileStore
from minirew.session import MeasurementSession, MeasurementStore

REPO = Path(__file__).resolve().parents[1]
GOLDEN = REPO / "tests" / "golden" / "report"
SRC = REPO / "src" / "minirew"

#: A second instant, eight hours and a calendar change away from the default frozen one.
#: Chosen so that a stamp taken from it cannot accidentally equal a stamp taken from the first.
LATER_INSTANT = "2031-06-11T23:47:12+00:00"
#: A zone that is neither UTC nor the runner's, and is ahead of the epoch by a whole day edge.
FAR_AHEAD_TZ = "Pacific/Kiritimati"  # UTC+14, no DST


@pytest.fixture
def far_ahead() -> Iterator[str]:
    """Put this process in UTC+14 for one test, then put the pin back.

    ``TZ`` only takes effect through :func:`time.tzset`, and the restore has to tzset too -
    otherwise the zone would leak into whichever test ran next.
    """
    saved = os.environ.get("TZ")
    os.environ["TZ"] = FAR_AHEAD_TZ
    time.tzset()
    try:
        yield FAR_AHEAD_TZ
    finally:
        if saved is None:
            os.environ["TZ"] = PINNED_TZ
        else:  # pragma: no cover - the suite always pins it
            os.environ["TZ"] = saved
        time.tzset()


def artefacts(plan: Any, out: Path) -> dict[str, bytes]:
    """Every byte ``write_artifacts`` produces under *out*, keyed by relative path."""
    out.mkdir(parents=True, exist_ok=True)
    write_artifacts(plan, out, template=VENDOR_PRESET, plots=False)
    return {
        str(path.relative_to(out)): path.read_bytes()
        for path in sorted(out.rglob("*"))
        if path.is_file()
    }


# =====================================================================================
# the pins are on
# =====================================================================================


class TestThePinsAreOn:
    def test_the_process_runs_at_utc(self) -> None:
        assert os.environ.get("TZ") == PINNED_TZ
        if hasattr(time, "tzset"):
            assert time.tzname[0] in ("UTC", "GMT"), time.tzname
        # ...and that is the zone the standard library sees, not just the variable.
        assert datetime.now().astimezone().utcoffset() == timedelta(0)

    def test_the_locale_is_a_utf_8_one_this_machine_actually_has(self) -> None:
        """The pin is a name the C library accepted, not one we hoped for."""
        assert conftest.PINNED_LOCALE, "no usable locale was found to pin"
        assert os.environ["LC_ALL"] == conftest.PINNED_LOCALE
        assert os.environ["LANG"] == conftest.PINNED_LOCALE
        assert locale.getpreferredencoding(False).upper().replace("-", "") == "UTF8"

    def test_a_child_process_inherits_the_pins(self) -> None:
        """Half the suite drives the CLI as a subprocess; the pins have to travel with it."""
        probe = subprocess.run(
            [
                sys.executable,
                "-c",
                "import json,os,time;print(json.dumps([os.environ.get('TZ'),"
                "os.environ.get('LC_ALL'),time.tzname[0]]))",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        tz, lc_all, tzname = json.loads(probe.stdout)
        assert tz == PINNED_TZ and lc_all == conftest.PINNED_LOCALE
        if hasattr(time, "tzset"):
            assert tzname in ("UTC", "GMT"), tzname

    def test_the_stamps_are_utc_in_a_zone_14_hours_ahead(self, far_ahead: str) -> None:
        """Moving the machine's zone 14 hours ahead must not move a stamp by one second."""
        assert datetime.now().astimezone().utcoffset() == timedelta(hours=14)
        assert util.utc_now().utcoffset() == timedelta(0)
        assert util.iso_now().endswith("+00:00")


# =====================================================================================
# the frozen clock reaches the code, not just the test
# =====================================================================================


class TestTheFrozenClockReachesTheCode:
    def test_every_binding_that_asks_for_now_is_frozen(
        self, frozen_clock: conftest.FrozenClock
    ) -> None:
        """The seam is the contract: every module holding one of the two names reads the clock."""
        seam = conftest._clock_seam()
        assert seam, "no clock bindings found at all: the seam moved"
        modules = {module.__name__ for module, _name, _kind in seam}
        assert {
            "minirew.util",
            "minirew.session",
            "minirew.report",
            "minirew.history",
        } <= modules, modules
        for module, name, kind in seam:
            answer = getattr(module, name)()
            expected = frozen_clock.moment if kind == "utc" else frozen_clock.iso
            assert answer == expected, f"{module.__name__}.{name} is not frozen"

    def test_the_clock_is_frozen_for_the_block_and_free_after_it(self) -> None:
        before = util.utc_now()
        with freeze_clock(FROZEN_INSTANT) as clock:
            assert util.utc_now() == clock.moment
            assert util.iso_now() == clock.iso
        assert util.utc_now() >= before
        assert util.utc_now() != datetime.fromisoformat(FROZEN_INSTANT)

    def test_the_run_id_and_the_manifest_come_from_the_frozen_clock(
        self, small_rig: Any, tmp_path: Path
    ) -> None:
        """`minirew measure` with no ``--run-id`` names the run after the clock it read."""
        with freeze_clock(FROZEN_INSTANT):
            session = MeasurementSession(small_rig, "fake", root=tmp_path / "runs")
        assert session.run_id == "run-20261225-100000", session.run_id
        assert session.store.manifest()["created_at"] == FROZEN_INSTANT

    def test_the_run_id_follows_the_clock_and_is_reproducible(
        self, small_rig: Any, tmp_path: Path
    ) -> None:
        """Two runs of the same instant name themselves the same; a different instant differs."""
        first = MeasurementSession(small_rig, "fake", root=tmp_path / "a")
        with freeze_clock(FROZEN_INSTANT):
            frozen_once = MeasurementSession(small_rig, "fake", root=tmp_path / "b").run_id
            frozen_twice = MeasurementSession(small_rig, "fake", root=tmp_path / "c").run_id
        with freeze_clock(LATER_INSTANT):
            later = MeasurementSession(small_rig, "fake", root=tmp_path / "d").run_id
        assert frozen_once == frozen_twice
        assert frozen_once != later != first.run_id

    def test_the_run_store_stamps_its_state_with_the_frozen_clock(
        self, tmp_path: Path, frozen_clock: conftest.FrozenClock
    ) -> None:
        store = MeasurementStore.open(tmp_path / "runs", "run-pinned", create=True)
        store.save_state({})
        assert json.loads(store.state_path.read_text(encoding="utf-8"))["updated_at"] == (
            frozen_clock.iso
        )

    def test_a_saved_profile_carries_the_frozen_stamp(
        self, tmp_path: Path, api_rig: Any, frozen_clock: conftest.FrozenClock
    ) -> None:
        store = ProfileStore(tmp_path / "profiles", default_rig=api_rig)
        store.put("pinned", conftest.api_rig_document())
        saved = json.loads((store.path_for("pinned")).read_text(encoding="utf-8"))
        assert saved["_saved_at"] == frozen_clock.iso

    def test_a_preset_is_restamped_with_the_frozen_clock(
        self, frozen_clock: conftest.FrozenClock
    ) -> None:
        """``<lastsaved>`` is epoch milliseconds, so it is a clock read like any other."""
        config = load_settings(VENDOR_PRESET.read_text(encoding="utf-8"), source="<test>")
        config.refresh_lastsaved()
        assert config.lastsaved_utc == frozen_clock.moment

    def test_a_plan_without_a_stamp_is_stamped_with_the_frozen_clock(
        self, fixture_session: Path, frozen_clock: conftest.FrozenClock
    ) -> None:
        plan = plan_from_session(fixture_session)
        assert plan.generated_at == frozen_clock.iso


# =====================================================================================
# the goldens do not know what time it is
# =====================================================================================


class TestTheGoldensDoNotCareWhatTimeItIs:
    def test_two_wall_clocks_write_the_same_artefacts(
        self, report_plan: Any, tmp_path: Path
    ) -> None:
        """The acceptance line, in one run instead of two eight hours apart.

        Freezing at two instants and building twice is the same experiment as running the job
        twice in a day: the plan, the markdown, the table and the REW text have to be the same
        bytes, because the only stamp in them is the one the golden was recorded with.
        """
        with freeze_clock(FROZEN_INSTANT):
            early = artefacts(report_plan, tmp_path / "early")
        with freeze_clock(LATER_INSTANT):
            late = artefacts(report_plan, tmp_path / "late")
        assert early and late
        assert early.keys() == late.keys(), "the artefact set changed between two runs"
        differ = sorted(name for name in early if early[name] != late[name])
        assert not differ, f"artefacts depend on the wall clock: {differ}"

    def test_a_different_local_timezone_writes_the_same_artefacts(
        self, report_plan: Any, tmp_path: Path, far_ahead: str
    ) -> None:
        with freeze_clock(FROZEN_INSTANT):
            utc_run = artefacts(report_plan, tmp_path / "utc")
        with freeze_clock(FROZEN_INSTANT):
            assert datetime.now().astimezone().utcoffset() == timedelta(hours=14)
            elsewhere = artefacts(report_plan, tmp_path / "kiritimati")
        assert utc_run.keys() == elsewhere.keys()
        differ = sorted(name for name in utc_run if utc_run[name] != elsewhere[name])
        assert not differ, f"artefacts depend on TZ: {differ}"

    def test_the_committed_golden_is_stamped_on_purpose(self) -> None:
        """A golden whose ``generated_at`` is the recording stamp cannot drift with the clock."""
        committed = json.loads((GOLDEN / "plan.json").read_text(encoding="utf-8"))
        assert committed["generated_at"] == REPORT_STAMP, (
            "tests/golden/report/plan.json was recorded without a stamp: re-record it with "
            "`make report-goldens` (scripts/dev/report_goldens.py stamps deliberately)"
        )


# =====================================================================================
# the seam stays a seam
# =====================================================================================

#: Asking a wall clock for the time.  ``fromtimestamp`` is deliberately absent: it converts an
#: instant somebody else already read, which is not the same thing.
WALL_CLOCK_CALL = re.compile(r"\bdatetime\.(now|utcnow)\s*\(")


class TestTheClockSeamStaysASeam:
    def test_only_util_asks_a_clock_what_time_it_is(self) -> None:
        """``utc_now`` is the one door; a bare ``datetime.now`` in the package is a bug.

        Not a style rule - a frozen test cannot freeze what does not go through the seam, so
        every new ``datetime.now`` is a new way for a golden to depend on when CI ran.  The one
        wall-clock read that stays is ``time.time()`` for the server's *uptime*, which measures
        a duration and is not a stamp.
        """
        offenders: list[str] = []
        for path in sorted(SRC.rglob("*.py")):
            if path.name == "util.py":
                continue
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
                if WALL_CLOCK_CALL.search(line) and not line.lstrip().startswith("#"):
                    offenders.append(f"{path.relative_to(REPO)}:{number}: {line.strip()}")
        assert not offenders, "ask minirew.util.utc_now instead:\n" + "\n".join(offenders)

    def test_the_seam_functions_are_the_ones_the_tests_freeze(self) -> None:
        """If ``iso_now`` stops calling ``utc_now``, the frozen clock is decoration."""
        with freeze_clock(FROZEN_INSTANT) as clock:
            assert util.iso_now() == clock.iso
        assert util.utc_now().tzinfo is not None, "the seam has to hand back an aware datetime"

    def test_the_frozen_instant_is_the_golden_day(self) -> None:
        """One stamp story, not two: the frozen clock and the goldens are the same moment."""
        assert datetime.fromisoformat(FROZEN_INSTANT) == datetime.fromisoformat(REPORT_STAMP), (
            "conftest.FROZEN_INSTANT and conftest.REPORT_STAMP have drifted apart"
        )
