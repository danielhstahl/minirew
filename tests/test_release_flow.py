"""The release flow: one version, a changelog entry per release, and a tag that names it.

``mini-me4.6`` is the ticket that lets the loop ship versions instead of a moving ``main``.
Four moving parts, and this module holds each of them to its contract:

* **the version has one source** - ``[project] version`` in ``pyproject.toml``, read back by
  ``minirew.__version__`` through ``importlib.metadata``.  A literal ``__version__ = "…"`` is a
  second source and the gate refuses it;
* **``docs/CHANGELOG.md``** keeps one ``## [X.Y.Z] - YYYY-MM-DD`` section per release, each with
  at least one of Added/Fixed/Breaking;
* **``scripts/ci/release_check.sh``** is the gate, and this module is its unit test: the
  acceptance criterion is positive *and* negative fixture git repos, so every rule below is
  demonstrated twice - once on a tree that may ship, once on the same tree with exactly one
  rule broken;
* **``.github/workflows/release.yml``** publishes a GitHub Release with the sdist/wheel on a
  ``v*`` tag and does *not* publish to PyPI on a dry-run tag, which is asserted by running the
  same policy step the workflow runs (``scripts/ci/release_mode.sh``) rather than by reading
  the YAML and hoping.

The fixture repositories are real ``git init`` trees in ``tmp_path`` - the rules are about
commits, tags and reachability, and a fake git would test the fake rather than the rules.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path
from types import ModuleType

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
LOGIC = REPO / "scripts/ci/release_check.py"
CHECK_SH = REPO / "scripts/ci/release_check.sh"
MODE_SH = REPO / "scripts/ci/release_mode.sh"
BUILD_SH = REPO / "scripts/ci/release_build.sh"
WORKFLOW = REPO / ".github/workflows/release.yml"
CI_WORKFLOW = REPO / ".github/workflows/ci.yml"
CHANGELOG = REPO / "docs/CHANGELOG.md"
DOC = REPO / "docs/ci.md"
MAKEFILE = REPO / "Makefile"
RUNNER_SRC = REPO / "scripts/ci/run_workflows.py"


def _load_logic() -> ModuleType:
    """Import scripts/ci/release_check.py (scripts/ is not a package)."""
    name = "minirew_release_check"
    spec = importlib.util.spec_from_file_location(name, LOGIC)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


rc = _load_logic()


def _load_runner() -> ModuleType:
    name = "minirew_run_workflows_for_release"
    spec = importlib.util.spec_from_file_location(name, RUNNER_SRC)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------------------
# the fixture repositories
# ---------------------------------------------------------------------------------------

RELEASE_010 = """## [0.1.0] - 2026-01-01

The starting point.

### Added

* Everything: the sweep, the deconvolution, the plan.

### Fixed

* Nothing yet: this is the first release.

### Breaking

* None: this is the first release.
"""

RELEASE_020 = """## [0.2.0] - 2026-02-02

### Added

* `minirew spl`, which is why this release exists.

### Fixed

* The sweep clipped at 0 dBFS on a quiet room.

### Breaking

* None.
"""


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        [
            "git",
            "-c",
            "user.name=T",
            "-c",
            "user.email=t@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "-C",
            str(repo),
            *args,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _write(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _commit(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def pyproject(version: str) -> str:
    return (
        '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n\n'
        '[project]\nname = "demo"\n'
        f'version = "{version}"\nrequires-python = ">=3.11"\n'
    )


def release_repo(
    tmp_path: Path,
    *,
    version: str = "0.2.0",
    changelog: str | None = RELEASE_010 + RELEASE_020,
    tag_first: str = "v0.1.0",
    first_version: str = "0.1.0",
    bump_commit: bool = True,
) -> Path:
    """A repo with a tagged 0.1.0 and, by default, a release commit on top of it.

    The default state is the one that may ship: ``v0.1.0`` is tagged, ``pyproject.toml`` says
    ``0.2.0``, the changelog has a ``[0.2.0]`` section, and all of that arrived in a commit
    after the tag.  Every negative fixture is one mutation of it.
    """
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", "master")
    _write(repo, "pyproject.toml", pyproject(first_version))
    _write(repo, "src/demo/__init__.py", '"""The package."""\n\nVALUE = 1\n')
    _write(repo, "docs/CHANGELOG.md", "# Changelog\n\n" + RELEASE_010)
    _commit(repo, "start: 0.1.0")
    if tag_first:
        _git(repo, "tag", tag_first)
    if bump_commit:
        _write(repo, "pyproject.toml", pyproject(version))
        _write(
            repo,
            "docs/CHANGELOG.md",
            "# Changelog\n\n" + (changelog if changelog is not None else RELEASE_010 + RELEASE_020),
        )
        _write(repo, "src/demo/__init__.py", '"""The package."""\n\nVALUE = 2\n')
        _commit(repo, f"release: v{version}")
    return repo


def check(repo: Path, *args: str, env: dict[str, str] | None = None) -> tuple[int, str, str]:
    """Run the gate the way the workflow does: the entry point, on one fixture repository."""
    environ = {**os.environ}
    for name in (
        "RELEASE_REF",
        "GITHUB_REF",
        "GITHUB_REF_NAME",
        "RELEASE_TAG",
        "PYPI_PUBLISH",
        "DISPATCH_DRY_RUN",
    ):
        environ.pop(name, None)
    environ.update(env or {})
    proc = subprocess.run(
        ["bash", str(CHECK_SH), "--repo", str(repo), *args],
        capture_output=True,
        text=True,
        env=environ,
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


def mode_of(repo: Path, *args: str, env: dict[str, str] | None = None) -> dict[str, str]:
    """Run the policy step and hand back its step outputs."""
    environ = {**os.environ}
    for name in (
        "RELEASE_REF",
        "GITHUB_REF",
        "GITHUB_REF_NAME",
        "RELEASE_TAG",
        "PYPI_PUBLISH",
        "DISPATCH_DRY_RUN",
    ):
        environ.pop(name, None)
    out = repo / "gh-output"
    environ["GITHUB_OUTPUT"] = str(out)
    environ.update(env or {})
    proc = subprocess.run(
        ["bash", str(MODE_SH), "--repo", str(repo), *args],
        capture_output=True,
        text=True,
        env=environ,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    values = dict(
        line.split("=", 1) for line in out.read_text(encoding="utf-8").splitlines() if "=" in line
    )
    assert values, f"release_mode.sh wrote no step outputs: {proc.stdout}"
    return values


# ---------------------------------------------------------------------------------------
# the gate, on the tree that may ship
# ---------------------------------------------------------------------------------------


def test_a_bumped_and_changelogged_tree_passes(tmp_path: Path) -> None:
    repo = release_repo(tmp_path)
    code, out, err = check(repo)
    assert code == 0, out + err
    assert "PASS" in out
    assert "1 commit(s) since v0.1.0" in out


def test_the_gate_knows_which_tag_it_is_bumping_past(tmp_path: Path) -> None:
    repo = release_repo(tmp_path)
    code, out, _ = check(repo, "--json")
    assert code == 0
    report = json.loads(out)
    assert report["ok"] is True
    assert report["version"] == "0.2.0"
    assert report["base_tag"] == "v0.1.0"
    assert report["commits_since_base"] == 1
    assert report["changelog_commits"] == 1


def test_the_release_tag_itself_is_not_its_own_base(tmp_path: Path) -> None:
    """Actions runs the gate *on the tag push*, with that tag already in the clone."""
    repo = release_repo(tmp_path)
    _git(repo, "tag", "v0.2.0")
    code, out, err = check(repo, env={"RELEASE_REF": "refs/tags/v0.2.0"})
    assert code == 0, out + err
    assert "v0.2.0 already exists" in out  # a note: this is the tag being released


def test_a_dry_run_tag_is_not_its_own_base_either(tmp_path: Path) -> None:
    """``v0.2.0-dryrun`` is a rehearsal; the release after it is still a bump from ``v0.1.0``."""
    repo = release_repo(tmp_path)
    _git(repo, "tag", "v0.2.0-dryrun")
    code, out, err = check(repo, env={"RELEASE_REF": "refs/tags/v0.2.0"})
    assert code == 0, out + err
    assert "since v0.1.0" in out


# ---------------------------------------------------------------------------------------
# the gate, on the trees that may not ship (the negatives)
# ---------------------------------------------------------------------------------------


def _fails(repo: Path, needle: str, *args: str, env: dict[str, str] | None = None) -> None:
    code, out, err = check(repo, *args, env=env)
    assert code == 1, f"expected a failure, got {code}: {out}{err}"
    assert needle in out + err, f"expected {needle!r} in:\n{out}{err}"


def test_no_version_bump_fails(tmp_path: Path) -> None:
    """The version is the whole point: 0.1.0 tagged and 0.1.0 declared is not a release."""
    repo = release_repo(tmp_path, version="0.1.0")
    _fails(repo, "version not bumped")


def test_no_changelog_entry_fails(tmp_path: Path) -> None:
    """A bump nobody described is not a release either."""
    repo = release_repo(tmp_path, changelog=RELEASE_010)
    _fails(repo, "has no [0.2.0] section")


def test_changelog_not_touched_since_the_tag_fails(tmp_path: Path) -> None:
    """The entry has to arrive with the release, not before the tag it follows."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "master")
    _write(repo, "pyproject.toml", pyproject("0.1.0"))
    _write(repo, "docs/CHANGELOG.md", "# Changelog\n\n" + RELEASE_010 + RELEASE_020)
    _commit(repo, "start")
    _git(repo, "tag", "v0.1.0")
    _write(repo, "pyproject.toml", pyproject("0.2.0"))  # the bump, but CHANGELOG is untouched
    _commit(repo, "release: v0.2.0")
    _fails(repo, "was not touched in the 1 commit(s) since v0.1.0")


def test_a_release_entry_needs_added_fixed_or_breaking(tmp_path: Path) -> None:
    """The ticket's own rule, enforced: a release must say what it added, fixed or broke."""
    thin = RELEASE_010 + "## [0.2.0] - 2026-02-02\n\n### Changed\n\n* Renamed a thing.\n"
    repo = release_repo(tmp_path, changelog=thin)
    _fails(repo, "missing Added/Fixed/Breaking")


def test_an_empty_release_entry_fails(tmp_path: Path) -> None:
    thin = RELEASE_010 + "## [0.2.0] - 2026-02-02\n\n### Added\n\n### Fixed\n\n### Breaking\n"
    repo = release_repo(tmp_path, changelog=thin)
    _fails(repo, "has no bullets")


def test_an_unknown_subsection_fails(tmp_path: Path) -> None:
    thin = RELEASE_010 + RELEASE_020.replace("### Fixed", "### Tweaked")
    repo = release_repo(tmp_path, changelog=thin)
    _fails(repo, "does not know: Tweaked")


def test_an_undated_release_entry_fails(tmp_path: Path) -> None:
    thin = RELEASE_010 + RELEASE_020.replace("## [0.2.0] - 2026-02-02", "## [0.2.0]")
    repo = release_repo(tmp_path, changelog=thin)
    _fails(repo, "needs a date")


def test_an_unparsable_version_fails(tmp_path: Path) -> None:
    repo = release_repo(tmp_path, version="1.2")
    _fails(repo, "is not a X.Y.Z version")


def test_a_hardcoded_version_fails(tmp_path: Path) -> None:
    """The second source of truth is always the one that goes stale."""
    repo = release_repo(tmp_path)
    _write(repo, "src/demo/__init__.py", '__version__ = "0.2.0"\n')
    _commit(repo, "oops: hard-coded the version")
    _fails(repo, "hard-coded in the package")


def test_a_version_older_than_the_last_tag_fails(tmp_path: Path) -> None:
    repo = release_repo(tmp_path, first_version="0.1.0", version="0.2.0")
    _git(repo, "tag", "v0.9.0")
    _fails(repo, "is older than the last tag")


def test_releasing_an_already_released_version_fails(tmp_path: Path) -> None:
    repo = release_repo(tmp_path)
    _git(repo, "tag", "v0.2.0")
    _write(repo, "src/demo/__init__.py", '"""Later."""\n')
    _commit(repo, "work after the release")
    # No tag in play (a plain preflight): the version is tagged and HEAD has moved on.
    _fails(repo, "already tagged")


def test_a_tag_that_names_another_version_fails(tmp_path: Path) -> None:
    repo = release_repo(tmp_path)
    _fails(repo, "does not name the version", env={"RELEASE_REF": "refs/tags/v9.9.9"})


def test_a_release_never_moves_backwards_across_pre_releases(tmp_path: Path) -> None:
    """An rc tag is a release of the same version, so it must not count as the bump base."""
    repo = release_repo(tmp_path)
    _git(repo, "tag", "v0.3.0-rc1")
    # 0.2.0 < 0.3.0, rc or not: shipping 0.2.0 after 0.3.0-rc1 would be a regression.
    _fails(repo, "is older than the last tag")


# ---------------------------------------------------------------------------------------
# the rules that only hold of a release commit
# ---------------------------------------------------------------------------------------


def test_consistency_mode_keeps_an_ordinary_commit_green(tmp_path: Path) -> None:
    """What ``ci.yml`` runs on every commit: the version is at the last tag, and that is fine."""
    repo = release_repo(tmp_path, version="0.1.0")  # no bump: an ordinary commit after v0.1.0
    _fails(repo, "version not bumped")
    code, out, err = check(repo, "--consistency")
    assert code == 0, out + err
    assert "agree" in out


def test_consistency_mode_still_refuses_a_broken_changelog(tmp_path: Path) -> None:
    thin = RELEASE_010.replace("### Fixed\n\n* Nothing yet: this is the first release.\n", "")
    repo = release_repo(tmp_path, version="0.1.0", changelog=thin)
    code, out, err = check(repo, "--consistency")
    assert code == 1, out + err
    assert "is missing Fixed" in out + err


def test_a_dry_run_tag_rehearses_without_the_release_state_rules(tmp_path: Path) -> None:
    """``v0.1.0-dryrun`` on an unbumped tree: the pipeline runs, the bump rule becomes a note."""
    repo = release_repo(tmp_path, version="0.1.0")
    code, out, err = check(repo, env={"RELEASE_REF": "refs/tags/v0.1.0-dryrun"})
    assert code == 0, out + err
    assert "rehearsed" in out
    assert "rehearsal: reported, not fatal" in out


def test_a_dry_run_tag_still_needs_a_real_changelog_entry(tmp_path: Path) -> None:
    """A rehearsal may skip the release-state rules, not the "say what you shipped" rule."""
    thin = "## [0.1.0] - 2026-01-01\n\n### Changed\n\n* Renamed a thing.\n"
    repo = release_repo(tmp_path, version="0.1.0", changelog=thin)
    code, out, err = check(repo, env={"RELEASE_REF": "refs/tags/v0.1.0-dryrun"})
    assert code == 1, out + err
    assert "missing Added/Fixed/Breaking" in out + err


def test_the_ref_gate_makes_a_branch_a_clean_no_op(tmp_path: Path) -> None:
    """What ``release.yml`` runs on a ref that is not a tag: exit 0, nothing to do."""
    repo = release_repo(tmp_path, version="0.1.0")  # would fail as a release
    _fails(repo, "version not bumped", env={"RELEASE_REF": "refs/heads/master"})
    code, out, _ = check(repo, "--gate-ref", env={"RELEASE_REF": "refs/heads/master"})
    assert code == 0
    assert "not a release ref" in out


def test_no_repository_is_not_a_verdict(tmp_path: Path) -> None:
    empty = tmp_path / "not-a-repo"
    empty.mkdir()
    code, _, err = check(empty)
    assert code == 2
    assert "not a git repository" in err


# ---------------------------------------------------------------------------------------
# the mode: what a ref is allowed to publish
# ---------------------------------------------------------------------------------------


def test_a_final_tag_publishes_the_release_but_never_pypi_by_default(tmp_path: Path) -> None:
    repo = release_repo(tmp_path)
    values = mode_of(repo, env={"RELEASE_REF": "refs/tags/v0.2.0"})
    assert values["mode"] == "release"
    assert values["publish_release"] == "true"
    assert values["publish_pypi"] == "false"
    assert values["prerelease"] == "false"


def test_pypi_needs_the_repository_to_ask_for_it(tmp_path: Path) -> None:
    repo = release_repo(tmp_path)
    values = mode_of(repo, env={"RELEASE_REF": "refs/tags/v0.2.0", "PYPI_PUBLISH": "true"})
    assert values["publish_pypi"] == "true"


def test_a_pre_release_is_never_published_to_pypi(tmp_path: Path) -> None:
    repo = release_repo(tmp_path)
    values = mode_of(repo, env={"RELEASE_REF": "refs/tags/v0.2.0-rc1", "PYPI_PUBLISH": "true"})
    assert values["mode"] == "prerelease"
    assert values["publish_release"] == "true"
    assert values["prerelease"] == "true"
    assert values["publish_pypi"] == "false"


def test_a_dry_run_tag_publishes_nothing(tmp_path: Path) -> None:
    """The acceptance criterion, in the smallest form: dry-run tag -> no PyPI, no release."""
    repo = release_repo(tmp_path)
    values = mode_of(repo, env={"RELEASE_REF": "refs/tags/v0.2.0-dryrun", "PYPI_PUBLISH": "true"})
    assert values["mode"] == "dry-run"
    assert values["publish_release"] == "false"
    assert values["publish_pypi"] == "false"
    assert values["ref_is_release"] == "true"  # it still gates and builds


def test_a_dispatch_dry_run_rehearses_the_declared_version(tmp_path: Path) -> None:
    repo = release_repo(tmp_path)
    values = mode_of(repo, env={"RELEASE_REF": "refs/heads/master", "DISPATCH_DRY_RUN": "true"})
    assert values["mode"] == "dry-run"
    assert values["tag"] == "v0.2.0-dryrun"
    assert values["publish_pypi"] == "false"


def test_an_ordinary_ref_is_not_a_release(tmp_path: Path) -> None:
    repo = release_repo(tmp_path)
    values = mode_of(repo, env={"RELEASE_REF": "refs/heads/master"})
    assert values["mode"] == "none"
    assert values["ref_is_release"] == "false"
    assert values["publish_release"] == "false" and values["publish_pypi"] == "false"


def test_a_tag_that_is_not_a_version_is_not_a_release(tmp_path: Path) -> None:
    repo = release_repo(tmp_path)
    values = mode_of(repo, env={"RELEASE_REF": "refs/tags/not-a-version"})
    assert values["mode"] == "none"


def test_the_mode_reads_the_tag_it_is_given(tmp_path: Path) -> None:
    repo = release_repo(tmp_path)
    values = mode_of(repo, "--tag", "v0.2.0", env={"PYPI_PUBLISH": "true"})
    assert (
        values["tag"] == "v0.2.0"
        and values["version"] == "0.2.0"
        and values["publish_pypi"] == "true"
    )


# ---------------------------------------------------------------------------------------
# versions and tags: the grammar the rest of the gate leans on
# ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1.2.3", "1.2.3"),
        ("0.0.0", "0.0.0"),
        ("1.2.3rc1", "1.2.3rc1"),
        ("1.2.3-rc1", "1.2.3rc1"),
        ("1.2.3+local.1", "1.2.3"),
    ],
)
def test_versions_that_parse(text: str, expected: str) -> None:
    parsed = rc.parse_version(text)
    assert parsed is not None and str(parsed) == expected


@pytest.mark.parametrize("text", ["", "1", "1.2", "v1.2.3", "1.2.3.4", "x1.2.3", "1.2.3-"])
def test_versions_that_do_not(text: str) -> None:
    assert rc.parse_version(text) is None


def test_a_pre_release_sorts_below_its_release() -> None:
    ordered = [rc.parse_version(v) for v in ("1.2.0-rc1", "1.2.0-rc2", "1.2.0", "1.10.0", "1.9.9")]
    assert sorted(v for v in ordered if v) == [
        rc.parse_version("1.2.0-rc1"),
        rc.parse_version("1.2.0-rc2"),
        rc.parse_version("1.2.0"),
        rc.parse_version("1.9.9"),
        rc.parse_version("1.10.0"),
    ]


@pytest.mark.parametrize(
    ("name", "base", "suffix"),
    [
        ("v1.2.3", "1.2.3", ""),
        ("v1.2.3-rc1", "1.2.3", "rc1"),
        ("v1.2.0-dryrun", "1.2.0", "dryrun"),
        ("v0.0.0", "0.0.0", ""),
    ],
)
def test_tags_that_parse(name: str, base: str, suffix: str) -> None:
    tag = rc.parse_tag(name)
    assert tag is not None and tag.base == base and tag.suffix == suffix


@pytest.mark.parametrize("name", ["1.2.3", "v1.2", "v1", "release-1", "v1.2.3.4", "verify-1"])
def test_tags_that_do_not(name: str) -> None:
    assert rc.parse_tag(name) is None


def test_tag_classes() -> None:
    assert rc.parse_tag("v1.2.0-dryrun").is_dry_run
    assert rc.parse_tag("v1.2.0-rc1").is_prerelease
    assert not rc.parse_tag("v1.2.0").is_prerelease
    assert not rc.parse_tag("v1.2.0").is_dry_run


# ---------------------------------------------------------------------------------------
# the changelog parser, and the notes the release body is made of
# ---------------------------------------------------------------------------------------


def test_changelog_sections_are_parsed_with_their_bullets(tmp_path: Path) -> None:
    repo = release_repo(tmp_path)
    sections = rc.changelog_sections((repo / rc.CHANGELOG).read_text(encoding="utf-8"))
    names = [s.name for s in sections]
    assert names == ["0.1.0", "0.2.0"]
    assert sections[1].date == "2026-02-02"
    assert sections[1].missing() == []
    assert len(sections[1].subsections["Added"]) == 1
    assert sections[0].is_version and not rc.changelog_for(repo, "nope")


def test_an_unreleased_heading_is_not_a_release_entry(tmp_path: Path) -> None:
    repo = release_repo(tmp_path)
    _write(
        repo, rc.CHANGELOG, "# Changelog\n\n## [Unreleased]\n\n* Work in progress.\n" + RELEASE_020
    )
    sections = rc.changelog_sections((repo / rc.CHANGELOG).read_text(encoding="utf-8"))
    assert [s.name for s in sections] == ["Unreleased", "0.2.0"]
    assert not sections[0].is_version


def test_the_release_notes_are_one_version_s_worth(tmp_path: Path) -> None:
    repo = release_repo(tmp_path)
    body = rc.changelog_body_for(repo, "0.2.0")
    assert body.startswith("# [0.2.0] - 2026-02-02")
    assert "minirew spl" in body
    assert "0.1.0" not in body  # stops at the next section
    assert rc.changelog_body_for(repo, "9.9.9") == ""


# ---------------------------------------------------------------------------------------
# the built artefacts have to carry the version they claim to
# ---------------------------------------------------------------------------------------


def _fake_dist(repo: Path, *, wheel_version: str, sdist: bool = True, wheel: bool = True) -> Path:
    dist = repo / "dist"
    dist.mkdir(parents=True, exist_ok=True)
    version = rc.pyproject_version(repo) or "0.0.0"
    if wheel:
        with zipfile.ZipFile(dist / f"demo-{wheel_version}-py3-none-any.whl", "w") as archive:
            archive.writestr("demo/__init__.py", "")
            archive.writestr(
                f"demo-{wheel_version}.dist-info/METADATA",
                f"Metadata-Version: 2.1\nName: demo\nVersion: {wheel_version}\n",
            )
    if sdist:
        with tarfile.open(dist / f"demo-{wheel_version}.tar.gz", "w:gz") as archive:
            for name, text in (
                (rc.PYPROJECT, pyproject(version)),
                ("PKG-INFO", "Metadata-Version: 2.1\n"),
            ):
                info = tarfile.TarInfo(f"demo-{wheel_version}/{name}")
                raw = text.encode("utf-8")
                info.size = len(raw)
                archive.addfile(info, __import__("io").BytesIO(raw))
    return dist


def test_the_wheel_must_carry_the_declared_version(tmp_path: Path) -> None:
    repo = release_repo(tmp_path)
    dist = _fake_dist(repo, wheel_version="0.2.0")
    problems, notes = rc.built_problems(repo, dist)
    assert problems == [], problems
    assert notes == ["built: demo-0.2.0-py3-none-any.whl, demo-0.2.0.tar.gz"]


def test_a_wheel_built_from_another_version_is_refused(tmp_path: Path) -> None:
    repo = release_repo(tmp_path)
    dist = _fake_dist(repo, wheel_version="0.1.0")
    problems, _ = rc.built_problems(repo, dist)
    assert any("METADATA Version" in problem and "0.2.0" in problem for problem in problems), (
        problems
    )


def test_both_artefacts_are_required(tmp_path: Path) -> None:
    repo = release_repo(tmp_path)
    dist = _fake_dist(repo, wheel_version="0.2.0", sdist=False)
    problems, _ = rc.built_problems(repo, dist)
    assert any("no sdist" in problem for problem in problems), problems


def test_an_empty_dist_is_a_problem(tmp_path: Path) -> None:
    repo = release_repo(tmp_path)
    (repo / "dist").mkdir()
    problems, _ = rc.built_problems(repo, repo / "dist")
    assert problems and "is empty" in problems[0]


def test_a_missing_dist_is_a_problem(tmp_path: Path) -> None:
    repo = release_repo(tmp_path)
    problems, _ = rc.built_problems(repo, repo / "nowhere")
    assert problems and "no build output" in problems[0]


# ---------------------------------------------------------------------------------------
# the entry points, as the workflow calls them
# ---------------------------------------------------------------------------------------


def test_the_entry_point_is_unit_tested_end_to_end(tmp_path: Path) -> None:
    """The ticket's own words: ``release_check.sh`` against positive and negative fixtures."""
    assert check(release_repo(tmp_path))[0] == 0
    bad = tmp_path / "second"
    bad.mkdir()
    _git(bad, "init", "-q", "-b", "master")
    _write(bad, "pyproject.toml", pyproject("0.1.0"))
    _commit(bad, "no changelog at all")
    code, _, err = check(bad)
    assert code == 1
    assert "docs/CHANGELOG.md is missing" in err


def test_the_entry_point_prints_a_machine_readable_report(tmp_path: Path) -> None:
    code, out, _ = check(release_repo(tmp_path), "--json")
    assert code == 0
    assert set(json.loads(out)) >= {"ok", "version", "mode", "base_tag", "problems", "notes"}


def test_the_build_step_does_nothing_on_a_branch(tmp_path: Path) -> None:
    """``make ci`` runs this workflow on a branch; it must not build or publish there."""
    env = {**os.environ, "RELEASE_REF": "refs/heads/master", "GITHUB_REF": "refs/heads/master"}
    proc = subprocess.run(
        ["bash", str(BUILD_SH), "--gate-ref"], capture_output=True, text=True, env=env, check=False
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "not a release ref" in proc.stdout
    assert "uv build" not in proc.stdout


def test_the_version_command_answers_the_same_question(tmp_path: Path) -> None:
    proc = subprocess.run(
        [sys.executable, str(LOGIC), "version", "--repo", str(release_repo(tmp_path))],
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.stdout.strip() == "0.2.0"


def test_the_notes_command_writes_the_release_body(tmp_path: Path) -> None:
    repo = release_repo(tmp_path)
    out = repo / "release-notes.md"
    proc = subprocess.run(
        [sys.executable, str(LOGIC), "notes", "--repo", str(repo), "--out", str(out)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "wrote" in proc.stdout
    assert "minirew spl" in out.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------------------
# the workflow: triggers, explicit actions, and what it may publish
# ---------------------------------------------------------------------------------------


def _workflow(path: Path = WORKFLOW) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def test_the_release_workflow_triggers_on_a_version_tag() -> None:
    triggers = _workflow().get("on") or _workflow().get(True)
    assert "v*" in triggers["push"]["tags"], triggers
    assert "workflow_dispatch" in triggers, "a dry run must be possible without a tag"


def test_the_release_workflow_uses_explicit_pinned_actions() -> None:
    uses = [
        str(step.get("uses", ""))
        for job in _workflow()["jobs"].values()
        for step in job.get("steps", [])
    ]
    assert any(u.startswith("actions/checkout@") for u in uses), uses
    assert any(u.startswith("actions/setup-python@") for u in uses), uses
    assert any(u.startswith("astral-sh/setup-uv@") for u in uses), uses
    assert all("@" in u for u in uses if u), f"unpinned action: {uses}"
    # `mini-hv3.3`: a release is where a silently retagged action would do the most damage, so
    # the ref has to be a commit - tests/test_ci_contract.py is what polices the format.
    assert all(re.fullmatch(r"[^@]+@[0-9a-f]{40}", u) for u in uses if u), (
        f"an action in the release workflow is pinned to a mutable ref: {uses}"
    )


def test_the_release_workflow_clone_is_deep_enough_to_see_the_last_tag() -> None:
    checkout = [
        step
        for job in _workflow()["jobs"].values()
        for step in job.get("steps", [])
        if str(step.get("uses", "")).startswith("actions/checkout")
    ]
    assert checkout[0]["with"]["fetch-depth"] == 0


def test_the_release_workflow_is_thin_like_the_others() -> None:
    """Same contract as ci.yml: every ``run:`` step is one call into scripts/ci."""
    for job_id, job in _workflow()["jobs"].items():
        for step in job.get("steps", []):
            if "run" not in step:
                continue
            command = str(step["run"]).strip()
            assert re.fullmatch(r"bash scripts/ci/[a-z_]+\.sh( --[-a-z]+)*", command), (
                f"{job_id}: found {command!r}"
            )


def test_the_release_workflow_gates_every_publish_on_the_policy_step() -> None:
    workflow = _workflow()
    release = workflow["jobs"]["release"]
    steps = {str(step.get("id")): step for step in release["steps"] if step.get("id")}
    assert "mode" in steps, "the publish decision must come from scripts/ci/release_mode.sh"
    gh_release = [
        step
        for step in release["steps"]
        if str(step.get("uses", "")).startswith("softprops/action-gh-release")
    ]
    assert gh_release, "the workflow must publish a GitHub Release"
    assert gh_release[0]["if"] == "steps.mode.outputs.publish_release == 'true'"
    assert "dist/*" in str(gh_release[0]["with"]["files"])
    assert gh_release[0]["with"]["body_path"] == "release-notes.md"
    # The release job only needs write access to the repository to make the release.
    assert release["permissions"] == {"contents": "write"}


def test_a_dry_run_tag_cannot_reach_pypi_through_the_workflow() -> None:
    """The workflow's PyPI job is gated on the same output a dry-run tag sets to false."""
    workflow = _workflow()
    pypi = workflow["jobs"]["pypi"]
    assert pypi["needs"] == "release"
    assert pypi["if"] == "needs.release.outputs.publish_pypi == 'true'"
    assert pypi["environment"] == "pypi", (
        "publishing sits behind an environment, with or without reviewers"
    )
    assert workflow["jobs"]["release"]["outputs"]["publish_pypi"] == (
        "${{ steps.mode.outputs.publish_pypi }}"
    )


def test_the_release_workflow_runs_harmlessly_under_the_local_runner(tmp_path: Path) -> None:
    """`make ci` on a branch: every step of the release job, executed, every one a clean no-op.

    This is the acceptance criterion's local form - the workflow runs, nothing is published -
    with ``uses:`` steps reported skipped by the runner and the ``run:`` steps actually
    executed against this repository on a non-release ref.
    """
    rw = _load_runner()
    jobs = rw.load_jobs([WORKFLOW])
    assert len(jobs) == 2, [j.label for j in jobs]
    log_dir = tmp_path / "logs"
    results = rw.run_locally(
        {"release.yml": [j for j in jobs if j.job_id == "release"]}, log_dir, False
    )
    assert len(results) == 1
    verdict = results[0]
    assert verdict.status == rw.PASS, verdict.detail
    log = Path(verdict.log).read_text(encoding="utf-8")
    assert "not a release ref" in log
    assert "[fail]" not in log


@pytest.mark.slow
def test_a_dry_run_tag_runs_the_release_workflow_and_publishes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The acceptance criterion, end to end: ``v<X.Y.Z>-dryrun`` builds and publishes nothing.

    Every ``run:`` step of the release job is executed here, on this repository, with the ref
    the workflow would see - including ``uv build`` - and the verdict is that the artefacts
    were built, the version was verified, and both publish steps were refused (``PyPI no``, and
    the Actions-only steps reported skipped).  Marked ``slow`` because it really builds - the
    build backend has to be reachable, cached or not - and it clears ``UV_PYTHON`` so a matrix
    pin from the caller cannot point the build at an interpreter this box does not have.
    """
    version = rc.pyproject_version(REPO) or "0.0.0"
    dist, notes = tmp_path / "dist", tmp_path / "notes.md"
    monkeypatch.setenv("RELEASE_REF", f"refs/tags/v{version}-dryrun")
    monkeypatch.setenv("DIST", str(dist))
    monkeypatch.setenv("NOTES", str(notes))
    monkeypatch.setenv("PYPI_PUBLISH", "true")  # even an opted-in repo must not publish a dry run
    # The CI test job pins UV_PYTHON to a matrix row with downloads off; a rehearsal must build
    # with the interpreter that is actually here, which is what release_build.sh passes to uv.
    monkeypatch.delenv("UV_PYTHON", raising=False)
    monkeypatch.delenv("UV_PYTHON_DOWNLOADS", raising=False)

    rw = _load_runner()
    jobs = rw.load_jobs([WORKFLOW])
    results = rw.run_locally(
        {"release.yml": [j for j in jobs if j.job_id == "release"]}, tmp_path / "logs", False
    )
    verdict = results[0]
    log = Path(verdict.log).read_text(encoding="utf-8")
    assert verdict.status == rw.PASS, verdict.detail + "\n" + log

    assert f"dry-run of v{version}-dryrun: GitHub release no, PyPI no" in log
    assert "release_check: PASS" in log and "dist carries the version" in log
    assert [p.name for p in dist.glob("*.whl")], log
    assert [p.name for p in dist.glob("*.tar.gz")], log
    assert rc.built_problems(REPO, dist)[0] == []
    body = notes.read_text(encoding="utf-8")
    assert f"[{version}]" in body and "SHA-256:" in body
    # Both publish steps were seen and refused: the GitHub Release one because the dry run
    # says not to, the PyPI one because its job's `if:` was false (and neither can run here).
    assert "Publish the GitHub Release" in log
    assert "[fail]" not in log

    pypi = rw.run_locally(
        {"release.yml": [j for j in jobs if j.job_id == "pypi"]}, tmp_path / "logs2", False
    )
    assert pypi[0].status == rw.PASS, pypi[0].detail
    assert "needs a real runner" in Path(pypi[0].log).read_text(encoding="utf-8")


def test_the_build_entry_point_rehearses_into_a_throwaway_tree(tmp_path: Path) -> None:
    """``DIST=``/``NOTES=`` keep a rehearsal out of the working tree (docs/ci.md §5)."""
    dist, notes = tmp_path / "dist", tmp_path / "notes.md"
    env = {
        **os.environ,
        "RELEASE_REF": "refs/heads/master",  # gated: nothing to do on a branch
        "DIST": str(dist),
        "NOTES": str(notes),
    }
    proc = subprocess.run(
        ["bash", str(BUILD_SH), "--gate-ref"], capture_output=True, text=True, env=env, check=False
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert not dist.exists() and not notes.exists(), "a gated build must not build"


def test_ci_workflow_runs_the_release_contract_on_every_commit() -> None:
    text = CI_WORKFLOW.read_text(encoding="utf-8")
    assert "bash scripts/ci/release_check.sh --consistency" in text


# ---------------------------------------------------------------------------------------
# this repository's own release state
# ---------------------------------------------------------------------------------------


def test_minirew_version_comes_from_the_package_metadata() -> None:
    import minirew

    declared = rc.pyproject_version(REPO)
    assert declared, "pyproject.toml declares no version"
    assert minirew.__version__ == declared
    assert rc.parse_version(minirew.__version__) is not None


def test_no_version_literal_lives_in_the_package() -> None:
    assert rc.hardcoded_versions(REPO) == []


def test_this_repository_would_pass_its_own_gate() -> None:
    code, out, err = check(REPO)
    assert code == 0, out + err


def test_every_release_section_of_the_changelog_is_a_release_entry() -> None:
    sections = rc.changelog_sections(CHANGELOG.read_text(encoding="utf-8"))
    versions = [section for section in sections if section.is_version]
    assert versions, "the changelog has no release sections"
    for section in versions:
        assert section.missing() == [], f"[{section.name}] is missing " + "/".join(
            section.missing()
        )
        assert section.unknown() == [], f"[{section.name}] has unknown subsections"
        assert section.date, f"[{section.name}] has no release date"
        assert section.bullets, f"[{section.name}] has no bullets"


def test_the_changelog_has_a_section_for_the_version_being_prepared() -> None:
    version = rc.pyproject_version(REPO) or ""
    assert rc.changelog_for(REPO, version) is not None, f"docs/CHANGELOG.md has no [{version}]"


def test_the_tagging_procedure_is_documented() -> None:
    text = DOC.read_text(encoding="utf-8")
    for needle in (
        "git tag v",
        "scripts/ci/release_check.sh",
        "scripts/ci/release_mode.sh",
        "scripts/ci/release_build.sh",
        "dryrun",
        "PYPI_PUBLISH",
        "docs/CHANGELOG.md",
        "make release-check",
        "make release-build",
    ):
        assert needle in text, f"docs/ci.md does not mention {needle!r}"
    assert "## 5. Releases: versioning, the changelog and the tag" in text


def test_the_release_targets_are_in_the_makefile() -> None:
    text = MAKEFILE.read_text(encoding="utf-8")
    for target in ("release-check", "release-mode", "release-build", "release-notes"):
        assert f"{target}: ##" in text, target
        assert target in text.split(".PHONY:")[1].split("\n\n")[0], f"{target} is not in .PHONY"


def test_release_build_output_is_gitignored() -> None:
    ignore = (REPO / ".gitignore").read_text(encoding="utf-8").splitlines()
    for pattern in ("dist/", "release-notes.md"):
        assert pattern in ignore
