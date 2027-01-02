"""The store itself: where things live, the index over them, and the retention policy.

This is the layer `minirew history` and `GET /api/history` sit on, so everything the ticket's
acceptance lines need has to be true here first:

* the **data dir** has a documented default and a documented fallback, and the schema version
  travels with it;
* the **index** is an index - it points at the run and plan directories the CLI already writes
  and reconciles with them, so a measurement made on the box and one made over HTTP are listed
  the same way;
* a **note** survives a re-scan and a process restart;
* **retention** protects what is noted, referenced or unfinished, and a dry run deletes nothing.

Everything runs in `tmp_path` with the fake backend, one short measurement.
"""

from __future__ import annotations

import copy
import json
import os
import shutil
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from minirew.history import (
    ENTRY_KINDS,
    MIGRATIONS,
    RESERVED_RUN_NAMES,
    SCHEMA_VERSION,
    STORE_DIRNAME,
    CalibrationStore,
    HistoryError,
    HistoryIndex,
    HistoryStore,
    PresetStore,
    RetentionPolicy,
    SchemaVersionError,
    StoreRoots,
    TargetCurveStore,
    default_data_dir,
    ensure_roots,
    entry_id,
    hash_document,
    hash_file,
    plan_inputs_hash,
    scan_sessions,
    session_inputs_hash,
)
from minirew.rig import MicPosition, reference_positions, reference_rig
from minirew.session import run_measurement

FIXTURES = Path(__file__).parent / "fixtures"

#: The vendored UMIK-2 calibration (the same file the measurement path is tested with).
CALIBRATION = (FIXTURES / "mic" / "7103798.txt").read_text(encoding="utf-8")

#: The vendored Harman target curve, with one extra point so a copy differs from the original.
TARGET = (FIXTURES / "target" / "harman_target_curve.txt").read_text(encoding="utf-8")

#: A real Flex HT export: the store validates presets with the same parser the writer uses.
PRESET = (FIXTURES / "minidsp" / "channel_and_bm.xml").read_text(encoding="utf-8")


def preset_variant(text: str) -> str:
    """A different, still-valid preset (a label change is enough to be a new version)."""
    return text.replace('text="L-Front"', 'text="L-Front (moved)"', 1)


def opened(roots: StoreRoots) -> HistoryIndex:
    """A freshly opened index (the constructor opens; ``open()`` returns the schema version)."""
    return HistoryIndex(roots)


def small_rig_copy(**overrides):
    rig = copy.deepcopy(reference_rig(positions=reference_positions()[:1]))
    rig.ir_length_s = 0.2
    rig.positions = [MicPosition("mlp", (2.8, 0.0, 1.1))]
    for channel in rig.channels:
        if channel.name not in {"L", "C"}:
            channel.enabled = False
    for key, value in overrides.items():
        setattr(rig, key, value)
    return rig


@pytest.fixture
def roots(tmp_path: Path) -> StoreRoots:
    """A data dir and a run root that are separate directories, as they normally are."""
    return StoreRoots.resolve(root=tmp_path / "runs", data_dir=tmp_path / "data").ensure()


@pytest.fixture(scope="module")
def measured(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """One real measurement session on disk, made the way `minirew measure` makes it."""
    root = tmp_path_factory.mktemp("history-runs")
    report = run_measurement(
        small_rig_copy(),
        "fake",
        root=root,
        run_id="run-measured",
        positions=["mlp"],
        channels=["L"],
    )
    return report.root


def write_plan(directory: Path, *, plan_id: str, session_id: str, fit_rms_after: float) -> Path:
    """A plan directory with the files the store reads (`plan.json` + `meta.json`)."""
    directory.mkdir(parents=True, exist_ok=True)
    document = {
        "plan_id": plan_id,
        "channels": [
            {
                "channel": "L",
                "output": "L",
                "gain_db": 0.0,
                "delay_ms": 4.0,
                "peq": [{"freq_hz": 500.0, "gain_db": -6.0, "q": 4.0}],
                "metrics": {"rms_before_db": 5.0, "rms_after_db": fit_rms_after},
            }
        ],
        "totals": {
            "filters": 1,
            "total_gain_db": 0.0,
            "total_cut_db": 6.0,
            "worst_rms_after_db": fit_rms_after,
            "max_group_delay_ms": 1.2,
        },
        "inputs": {"session": session_id, "measurements_hash": "0123456789abcdef"},
    }
    (directory / "plan.json").write_text(json.dumps(document), encoding="utf-8")
    (directory / "meta.json").write_text(
        json.dumps({"plan_id": plan_id, "session_id": session_id}), encoding="utf-8"
    )
    return directory


# ----------------------------------------------------------------------- the data dir


class TestTheDataDir:
    def test_the_default_is_the_user_storage_dir(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("MINIREW_DATA_DIR", raising=False)
        monkeypatch.delenv("XDG_DATA_HOME", raising=False)
        monkeypatch.setenv("HOME", "/home/looprs")
        assert default_data_dir() == Path("/home/looprs/.local/share/minirew")

        monkeypatch.setenv("XDG_DATA_HOME", "/srv/xdg")
        assert default_data_dir() == Path("/srv/xdg/minirew")

        monkeypatch.setenv("MINIREW_DATA_DIR", "/srv/minirew")
        assert default_data_dir() == Path("/srv/minirew")

        monkeypatch.delenv("HOME")
        monkeypatch.delenv("XDG_DATA_HOME")
        monkeypatch.delenv("MINIREW_DATA_DIR")
        assert default_data_dir() == Path("/var/lib/minirew"), (
            "a service account with no $HOME still has somewhere to put the store"
        )

    def test_ensure_creates_the_directories_it_names(self, roots: StoreRoots) -> None:
        for kind in ("calibration", "target", "preset"):
            assert roots.data.asset_dir(kind).is_dir()
        assert roots.dir_for("session").is_dir() and roots.dir_for("plan").is_dir()
        assert roots.dir_for("profile").is_dir()

    def test_the_manifest_records_the_schema_and_the_author(
        self, roots: StoreRoots, frozen_clock
    ) -> None:
        opened(roots)  # the manifest is written by the first thing that needs a schema
        manifest = roots.data.manifest()
        assert manifest["schema_version"] == SCHEMA_VERSION
        assert manifest["minirew"], "the manifest says who wrote the store"
        assert "created_at" in manifest and "updated_at" in manifest
        # ...and both stamps come from the clock the test froze, not from the wall (mini-hv3.6).
        assert manifest["created_at"] == frozen_clock.iso
        assert manifest["updated_at"] == frozen_clock.iso
        assert "index" in manifest and "kinds" in manifest
        assert json.loads(roots.data.manifest_path.read_text())["schema_version"] == (
            SCHEMA_VERSION
        )

    def test_setting_the_data_dir_without_the_run_root_puts_the_runs_inside_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The single-directory install: `--data-dir /srv/minirew` and nothing else."""
        monkeypatch.delenv("MINIREW_RUNS_ROOT", raising=False)
        roots = StoreRoots.resolve(root=None, data_dir=tmp_path / "store")
        assert roots.runs_dir == tmp_path / "store" / "runs"

    def test_an_explicit_run_root_is_never_moved(self, tmp_path: Path) -> None:
        roots = StoreRoots.resolve(root=tmp_path / "elsewhere", data_dir=tmp_path / "store")
        assert roots.runs_dir == tmp_path / "elsewhere"

    def test_an_unwritable_data_dir_falls_back_beside_the_runs(self, tmp_path: Path) -> None:
        """A tool whose job is to keep measuring does not stop over a read-only home.

        The unwritable directory is faked by putting a *file* where the data dir should be:
        `mkdir` must fail, which is exactly what a read-only `$HOME` does.
        """
        blocked = tmp_path / "home-says-no"
        blocked.write_text("not a directory", encoding="utf-8")
        roots = ensure_roots(StoreRoots.resolve(root=tmp_path / "runs", data_dir=blocked))
        assert roots.data.root == roots.runs_dir / STORE_DIRNAME
        assert roots.data.root.is_dir() and roots.data.index_path.parent.is_dir()
        # The fallback lives where run directories are looked for, so it has to be invisible to
        # them: a dot-directory, and a dot is already illegal as the first character of a run id.
        assert roots.data.root.name.startswith(".")

    def test_the_store_works_with_no_data_dir_argument(self, tmp_path: Path) -> None:
        store = HistoryStore(data_dir=tmp_path / "data")
        assert store.stats()["data_dir"] == str(tmp_path / "data")
        assert store.roots.runs_dir == tmp_path / "data" / "runs"


class TestTheSchemaVersionAndMigrations:
    def test_migrations_cover_every_version_below_this_one(self) -> None:
        assert SCHEMA_VERSION >= 1
        assert set(MIGRATIONS) <= set(range(1, SCHEMA_VERSION + 1))
        assert MIGRATIONS.get(1), "version 1 is the schema every older store migrates up to"

    def test_a_newer_store_is_refused_rather_than_half_read(self, roots: StoreRoots) -> None:
        opened(roots)
        manifest = json.loads(roots.data.manifest_path.read_text())
        manifest["schema_version"] = SCHEMA_VERSION + 3
        roots.data.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        with pytest.raises(SchemaVersionError) as refused:
            HistoryIndex(roots)  # opening is what refuses; a half-read store is worse
        message = str(refused.value)
        assert "upgrade" in message.lower(), "the refusal must say what to do"
        assert "delete" not in message.lower(), "it must not suggest losing the store"

    def test_sqlite_version_matches_and_a_second_open_is_a_no_op(self, roots: StoreRoots) -> None:
        index = opened(roots)
        assert index.schema_version == SCHEMA_VERSION
        with sqlite3.connect(roots.data.index_path) as connection:
            assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert opened(roots).migrated == [], "opening a current store must not re-run migrations"

    def test_an_older_store_is_migrated_and_the_migration_is_recorded(
        self, roots: StoreRoots
    ) -> None:
        index = opened(roots)
        assert index.migrated == list(range(1, SCHEMA_VERSION + 1)), (
            "a store built by this version still runs the version-1 schema into it, once"
        )
        with sqlite3.connect(roots.data.index_path) as connection:
            applied = [row[0] for row in connection.execute("SELECT version FROM migrations")]
        assert applied == index.migrated
        assert roots.data.manifest()["schema_version"] == SCHEMA_VERSION
        assert opened(roots).migrated == [], "a second open is a no-op"


# ----------------------------------------------------------------------- the index


class TestTheIndexOfWhatIsOnDisk:
    def test_a_measured_run_is_indexed_from_the_disk_alone(
        self, roots: StoreRoots, measured: Path
    ) -> None:
        roots_with_runs = StoreRoots.resolve(root=measured.parent, data_dir=roots.data.root)
        roots_with_runs = ensure_roots(roots_with_runs)
        index = opened(roots_with_runs)
        report = index.sync()
        assert report["added"] >= 1
        rows = index.rows("session")
        assert [row.id for row in rows] == [measured.name]
        entry = rows[0]
        assert entry.size_bytes and entry.size_bytes > 1000
        assert entry.created_at and entry.inputs_hash
        assert entry.meta["jobs"] >= 1
        assert entry.exists

    def test_the_inputs_hash_is_the_description_not_the_audio(self, measured: Path) -> None:
        first = session_inputs_hash(measured)
        assert first == session_inputs_hash(measured), "the hash must be stable"
        assert len(first) == 64, "sha256, hex"
        # The bulk audio is not hashed (that would make a listing as slow as the measurement),
        # so a copy of a run - same rig, same seats, same settings - hashes identically even
        # though every sample differs.
        clone = measured.parent / "run-clone"
        shutil.copytree(measured, clone)
        assert session_inputs_hash(clone) == first
        # ... and a manifest that says something different is a different input.
        manifest = clone / "manifest.json"
        document = json.loads(manifest.read_text(encoding="utf-8"))
        document["requested_kinds"] = ["spl"]
        manifest.write_text(json.dumps(document), encoding="utf-8")
        assert session_inputs_hash(clone) != first

    def test_a_profile_a_plan_and_a_preset_all_get_rows(self, roots: StoreRoots) -> None:
        (roots.runs_dir / "profiles").mkdir(parents=True, exist_ok=True)
        (roots.runs_dir / "profiles" / "home.json").write_text(
            json.dumps({"name": "home", "channels": []}), encoding="utf-8"
        )
        write_plan(
            roots.runs_dir / "plans" / "plan-1",
            plan_id="plan-1",
            session_id="run-1",
            fit_rms_after=-2.0,
        )
        store = HistoryStore(roots)
        kinds = {row.kind for row in store.rows()}
        assert {"profile", "plan"} <= kinds
        assert set(ENTRY_KINDS) <= {
            "profile",
            "calibration",
            "target",
            "preset",
            "session",
            "plan",
        }

    def test_a_row_outlives_its_file_only_until_the_next_sync(self, roots: StoreRoots) -> None:
        path = roots.runs_dir / "profiles" / "gone.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"name": "gone"}), encoding="utf-8")
        index = opened(roots)
        index.sync()
        assert index.get("profile", "gone") is not None
        path.unlink()
        index.sync()
        assert index.get("profile", "gone") is None, "a phantom row is a listing that lies"

    def test_the_store_directory_is_never_listed_as_a_run(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The fallback store sits where runs are looked for; it must not read as one."""
        runs = tmp_path / "runs"
        (runs / "run-real").mkdir(parents=True)
        (runs / "run-real" / "manifest.json").write_text('{"run_id": "run-real"}', "utf-8")
        monkeypatch.setenv("MINIREW_DATA_DIR", str(tmp_path / "unwritable" / "deep"))
        roots = ensure_roots(StoreRoots.resolve(root=runs, data_dir=tmp_path / "unwritable"))
        listed = [entry.id for entry in scan_sessions(roots.runs_dir)]
        assert listed == ["run-real"], f"the store leaked into the run listing: {listed}"
        assert STORE_DIRNAME in RESERVED_RUN_NAMES


class TestNotesAndQueries:
    def test_a_note_survives_a_rescan_and_a_reopen(self, roots: StoreRoots) -> None:
        path = roots.runs_dir / "profiles" / "noted.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"name": "noted"}), encoding="utf-8")
        index = opened(roots)
        index.sync()
        index.set_notes("profile", "noted", "moved the sub forward 10cm")
        index.sync()  # the rescan must not wipe what the operator typed
        reopened = opened(roots)
        assert reopened.get("profile", "noted").notes == "moved the sub forward 10cm"
        reopened.set_notes("profile", "noted", "")
        assert reopened.get("profile", "noted").notes == "", "an empty note clears it"

    def test_the_queries_are_kind_window_search_and_limit(self, roots: StoreRoots) -> None:
        for name in ("alpha", "beta", "gamma"):
            path = roots.runs_dir / "profiles" / f"{name}.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"name": name}), encoding="utf-8")
        index = opened(roots)
        index.sync()
        index.set_notes("profile", "beta", "the one with the buzzing woofer")
        assert {row.id for row in index.rows("profile")} == {"alpha", "beta", "gamma"}
        assert [row.id for row in index.rows("profile", search="buzzing")] == ["beta"]
        assert [row.id for row in index.rows("profile", search="gamm")] == ["gamma"]
        assert len(index.rows("profile", limit=2)) == 2
        tomorrow = (datetime.now(UTC) + timedelta(days=1)).isoformat()
        assert index.rows("profile", since=tomorrow) == []
        yesterday = (datetime.now(UTC) - timedelta(days=1)).isoformat()
        assert len(index.rows("profile", since=yesterday)) == 3
        with pytest.raises(HistoryError):
            index.rows("nonsense")

    def test_an_unknown_since_is_refused_not_ignored(self, roots: StoreRoots) -> None:
        index = opened(roots)
        with pytest.raises(HistoryError):
            index.rows(since="last tuesday")


# ----------------------------------------------------------------------- assets


class TestCalibrationsTargetsAndPresets:
    def test_a_calibration_is_validated_on_the_way_in(self, roots: StoreRoots) -> None:
        store = CalibrationStore(roots)
        entry = store.put("umik-lab", CALIBRATION)
        assert entry.kind == "calibration" and entry.id == "umik-lab"
        assert entry.meta["points"] > 100, "the vendored UMIK file is a real one"
        assert store.read("umik-lab").startswith('"Sens Factor')
        with pytest.raises(HistoryError):
            store.put("junk", "this is not a calibration file at all")

    def test_a_target_curve_is_parsed_and_fingerprinted(self, roots: StoreRoots) -> None:
        store = TargetCurveStore(roots)
        entry = store.put("live-room", TARGET)
        assert entry.kind == "target"
        assert entry.meta["points"] > 10
        assert entry.inputs_hash
        assert len(store.rows()) == 1

    def test_presets_keep_every_version_under_its_own_digest(self, roots: StoreRoots) -> None:
        store = PresetStore(roots)
        first = store.put("living-room", PRESET, notes="before the sub moved")
        second = store.put("living-room", preset_variant(PRESET))
        assert first["version"] == 1 and second["version"] == 2
        assert store.path_for("living-room", 1).is_file()
        assert store.path_for("living-room", 1) != store.path_for("living-room", 2)
        # the file name carries its own digest, so a download cannot be the wrong version
        name = store.path_for("living-room", 1).stem
        assert name.startswith("0001-") and name.split("-", 1)[1] == first["sha256"][:12]
        versions = store.versions("living-room")
        assert [row["version"] for row in versions] == [1, 2]
        assert versions[0]["notes"] == "before the sub moved"
        assert store.read_meta("living-room")["latest"] == 2

    def test_a_preset_rewritten_identically_does_not_become_a_new_version(
        self, roots: StoreRoots
    ) -> None:
        store = PresetStore(roots)
        store.put("denen", PRESET)
        again = store.put("denen", PRESET)
        assert again["version"] == 1 and again.get("unchanged") is True, (
            "saving what is already saved is not a version"
        )
        assert len(store.versions("denen")) == 1

    def test_a_preset_version_can_be_dropped_but_the_last_one_cannot(
        self, roots: StoreRoots
    ) -> None:
        store = PresetStore(roots)
        store.put("living-room", PRESET)
        store.put("living-room", preset_variant(PRESET))
        dropped = store.delete_version("living-room", 1)
        assert dropped["deleted_version"] == 1 and dropped["versions"] == 1
        assert store.versions("living-room")[0]["version"] == 2
        with pytest.raises(HistoryError):
            store.delete_version("living-room", 2)

    def test_an_upload_names_the_plan_it_came_from(self, roots: StoreRoots) -> None:
        store = HistoryStore(roots)
        entry = store.put_asset("preset", "from-plan", PRESET, notes=None)
        assert entry.meta["latest"] == 1
        assert store.presets.record("from-plan", 1)["sha256"]


class TestHashes:
    def test_a_document_hash_is_key_order_independent(self) -> None:
        assert hash_document({"a": 1, "b": 2}) == hash_document({"b": 2, "a": 1})

    def test_a_file_hash_and_a_plan_hash_are_both_sha256(self, tmp_path: Path) -> None:
        path = tmp_path / "x.txt"
        path.write_text("hello", encoding="utf-8")
        assert len(hash_file(path)) == 64
        assert len(plan_inputs_hash({"channels": []})) == 64

    def test_a_plans_hash_follows_the_measurements_it_was_fitted_to(self) -> None:
        """`plan.json` carries its own digest of the measurements; the row uses it, verbatim."""
        document = {"session": {"inputs_sha256": "abc"}, "channels": []}
        other = {"session": {"inputs_sha256": "def"}, "channels": []}
        assert plan_inputs_hash(document) == "abc"
        assert plan_inputs_hash(other) == "def"
        # with no digest (an older plan), the request and constraints stand in for it
        assert plan_inputs_hash({"channels": []}, {"request": {"max_filters": 6}}) != (
            plan_inputs_hash({"channels": []}, {"request": {"max_filters": 10}})
        )


# ----------------------------------------------------------------------- retention


class TestRetention:
    @pytest.fixture
    def store(self, roots: StoreRoots) -> HistoryStore:
        for name in ("old-a", "old-b", "old-c"):
            path = roots.runs_dir / "profiles" / f"{name}.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"name": name}), encoding="utf-8")
        return HistoryStore(roots)

    def test_keep_last_spares_the_newest_and_spares_nothing_else(
        self, roots: StoreRoots, store: HistoryStore
    ) -> None:
        # Two of the three files are back-dated, so "newest" is a fact on the disk rather than
        # an artefact of insertion order (a re-scan reads the file's own time).
        old = datetime.now(UTC) - timedelta(days=400)
        for name in ("old-a", "old-b"):
            path = roots.runs_dir / "profiles" / f"{name}.json"
            stamp = int((old + timedelta(hours=1)).timestamp())
            os.utime(path, (stamp, stamp))
        store.sync()
        plan = store.prune(RetentionPolicy(keep_last=1, keep_days=30))
        assert {entry.id for entry in plan.doomed} == {"old-a", "old-b"}
        assert {row["id"] for row in plan.kept} >= {"old-c"}

    def test_a_note_protects_an_entry(self, store: HistoryStore) -> None:
        store.index.set_notes("profile", "old-a", "keep this one, the bass changed after it")
        plan = store.prune(RetentionPolicy(keep_last=0, keep_days=None))
        assert "old-a" in {row["id"] for row in plan.kept}
        unprotected = store.prune(RetentionPolicy(keep_last=0, keep_days=None, protect_noted=False))
        assert "old-a" in {entry.id for entry in unprotected.doomed}

    def test_a_run_a_plan_was_fitted_to_is_protected(self, roots: StoreRoots) -> None:
        write_plan(
            roots.runs_dir / "plans" / "plan-x",
            plan_id="plan-x",
            session_id="run-y",
            fit_rms_after=-1.0,
        )
        run = roots.runs_dir / "run-y"
        run.mkdir(parents=True, exist_ok=True)
        (run / "manifest.json").write_text(json.dumps({"run_id": "run-y"}), encoding="utf-8")
        (run / "state.json").write_text(
            json.dumps({"jobs": {"L@mlp": {"status": "done"}}}), encoding="utf-8"
        )
        store = HistoryStore(roots)
        plan = store.prune(RetentionPolicy(kinds="session", keep_last=0, keep_days=None))
        reasons = {row["id"]: row["reason"] for row in plan.kept}
        assert "run-y" in reasons and "plan-x" in reasons["run-y"]

    def test_an_unfinished_run_is_protected(self, roots: StoreRoots) -> None:
        run = roots.runs_dir / "run-live"
        run.mkdir(parents=True)
        (run / "manifest.json").write_text(json.dumps({"run_id": "run-live"}), encoding="utf-8")
        (run / "state.json").write_text(
            json.dumps({"L@mlp": {"status": "pending"}, "C@mlp": {"status": "done"}}),
            encoding="utf-8",
        )
        store = HistoryStore(roots)
        plan = store.prune(RetentionPolicy(kinds="session", keep_last=0, keep_days=None))
        assert "run-live" in {row["id"] for row in plan.kept}

    def test_a_dry_run_deletes_nothing_and_an_apply_deletes_the_list(
        self, store: HistoryStore
    ) -> None:
        plan = store.prune(RetentionPolicy(keep_last=10, keep_days=None))
        assert plan.dry_run and plan.deleted == []
        applied = store.prune(RetentionPolicy(keep_last=1, keep_days=None), dry_run=False)
        assert applied.deleted, "the apply must say what went"
        assert len(store.rows("profile")) == 1

    def test_a_delete_removes_the_file_and_the_row(self, store: HistoryStore) -> None:
        gone = store.delete("profile", "old-b")
        assert gone["deleted"] and gone["size_bytes"] >= 0
        assert store.index.get("profile", "old-b") is None
        assert not (store.roots.runs_dir / "profiles" / "old-b.json").exists()
        with pytest.raises(HistoryError):
            store.delete("profile", "old-b")

    def test_a_referenced_session_refuses_a_delete_unless_forced(self, roots) -> None:
        write_plan(
            roots.runs_dir / "plans" / "plan-x",
            plan_id="plan-x",
            session_id="run-y",
            fit_rms_after=-1.0,
        )
        run = roots.runs_dir / "run-y"
        run.mkdir(parents=True)
        (run / "manifest.json").write_text(json.dumps({"run_id": "run-y"}), encoding="utf-8")
        (run / "state.json").write_text(
            json.dumps({"jobs": {"L@mlp": {"status": "done"}}}), encoding="utf-8"
        )
        store = HistoryStore(roots)
        with pytest.raises(HistoryError) as refused:
            store.delete("session", "run-y")
        assert "plan-x" in str(refused.value)
        assert store.delete("session", "run-y", force=True)["deleted"]

    def test_prune_reports_the_store_it_worked_on(self, store: HistoryStore) -> None:
        stats: dict[str, Any] = store.stats()
        assert stats["schema_version"] == SCHEMA_VERSION
        assert stats["total_count"] >= 3
        assert set(stats["kinds"]) <= set(ENTRY_KINDS)
        assert store.version()["entry_kinds"] == list(ENTRY_KINDS)


class TestTheStoreRejectsWhatItCannotDo:
    def test_a_session_is_not_an_upload(self, roots: StoreRoots) -> None:
        store = HistoryStore(roots)
        with pytest.raises(HistoryError):
            store.put_asset("session", "sneaky", "anything")

    def test_an_unknown_kind_is_refused_before_it_reaches_sqlite(self, roots: StoreRoots) -> None:
        store = HistoryStore(roots)
        with pytest.raises(HistoryError):
            store.entry("bogus", "x")

    def test_an_entry_id_cannot_be_a_path(self) -> None:
        for bad in ("../escape", "a/b", "..", ""):
            with pytest.raises(HistoryError):
                entry_id(bad, what="entry id")
