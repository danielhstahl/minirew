"""Who decides the audio backend: ``--backend`` beats the config file, which beats ``fake``.

The trap this pins: ``--backend`` used to carry a hard argparse default of ``fake``, so no command
could tell "the operator said fake" from "nobody said anything".  A ``minirew.toml`` with
``backend = "alsa"`` then printed itself truthfully under ``minirew config`` while ``audio list``
enumerated the simulated rig and ``measure`` measured it - plausible numbers, wrong world.
The server never had this bug (:meth:`ServerSettings.from_config` already falls back to
``config.audio.backend``); only the CLI commands did.
"""

from __future__ import annotations

import contextlib
import io
from pathlib import Path
from typing import Any

import pytest

import minirew.cli as cli
from minirew.cli import main
from minirew.fake import fake_backend_for
from minirew.rig import reference_rig


def run_cli(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = main(list(argv))
    return int(code), out.getvalue(), err.getvalue()


class _StubSession:
    """Enough of :class:`MeasurementSession` to see which backend ``measure`` asked for."""

    seen: list[str] = []

    def __init__(self, rig: Any, backend: Any, **kwargs: Any) -> None:
        type(self).seen.append(str(backend))
        self.run_id = "stub"
        self.rig = rig
        self.store = None

    def plan(self) -> list[Any]:
        return []


def test_the_config_backend_reaches_audio_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[str] = []
    cfg = tmp_path / "minirew.toml"
    cfg.write_text('[audio]\nbackend = "alsa"\n', encoding="utf-8")
    monkeypatch.setattr(
        cli,
        "get_backend",
        lambda name="fake", **kw: asked.append(str(name)) or fake_backend_for(reference_rig()),
    )
    code, out, _ = run_cli("--config", str(cfg), "audio", "list")
    assert code == 0
    assert asked == ["alsa"], "audio list opened the wrong backend"
    assert "backend: alsa" in out, "the listing must say which world it came from"


def test_an_explicit_flag_beats_the_config_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[str] = []
    cfg = tmp_path / "minirew.toml"
    cfg.write_text('[audio]\nbackend = "alsa"\n', encoding="utf-8")
    monkeypatch.setattr(
        cli,
        "get_backend",
        lambda name="fake", **kw: asked.append(str(name)) or fake_backend_for(reference_rig()),
    )
    code, out, _ = run_cli("--backend", "fake", "--config", str(cfg), "audio", "list")
    assert code == 0
    assert asked == ["fake"], "--backend is the one-off override the docs promise"


def test_with_no_config_the_default_is_still_fake(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing may reach for hardware by accident: with no config at all the answer is `fake`."""
    asked: list[str] = []
    monkeypatch.setattr(
        cli,
        "get_backend",
        lambda name="fake", **kw: asked.append(str(name)) or fake_backend_for(reference_rig()),
    )
    code, _out, _ = run_cli("--config", "/nonexistent/minirew.toml", "audio", "list")
    assert code == 0
    assert asked == ["fake"]


def test_measure_carries_the_configured_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same resolution has to reach the measurement path, not just the device listing."""
    cfg = tmp_path / "minirew.toml"
    cfg.write_text('[audio]\nbackend = "alsa"\n', encoding="utf-8")
    _StubSession.seen = []
    monkeypatch.setattr(cli, "MeasurementSession", _StubSession)
    code, _out, _ = run_cli(
        "--config",
        str(cfg),
        "measure",
        "spl",
        "--dry-run",
        "--root",
        str(tmp_path / "runs"),
        "--run-id",
        "b1",
    )
    assert code == 0
    assert _StubSession.seen == ["alsa"], "measure silently fell back to the simulated rig"


def test_a_probe_still_never_touches_hardware_under_self_test(tmp_path: Path) -> None:
    """`--self-test` is the documented no-hardware run, whatever the config says."""
    cfg = tmp_path / "minirew.toml"
    cfg.write_text('[audio]\nbackend = "alsa"\n', encoding="utf-8")
    code, out, _ = run_cli("--config", str(cfg), "audio", "probe", "--self-test")
    assert code == 0
    assert "smoke (fake)" in out, "the self-test left the fake world"


def test_the_listing_names_a_kernel_card_the_backend_would_not_show(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PortAudio drops a PCM it cannot open and never says so; the listing has to."""
    cards = tmp_path / "cards"
    cards.write_text(" 2 [HT ]: USB-Audio - Flex HT\n", encoding="utf-8")
    monkeypatch.setattr(cli, "kernel_card_names", lambda *_a, **_kw: ["Flex HT"])
    monkeypatch.setattr(cli, "get_backend", lambda name="fake", **kw: _RealishStub())
    code, out, _ = run_cli("--backend", "alsa", "audio", "list")
    assert code == 0
    assert "did not list: Flex HT" in out, out
    assert "fuser" in out, out


def test_the_simulated_backend_does_not_complain_about_the_machines_cards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """>`--backend fake` lists the simulation on purpose; every real card is "missing" there."""
    monkeypatch.setattr(cli, "kernel_card_names", lambda *_a, **_kw: ["Flex HT", "Something Else"])
    code, out, _ = run_cli("--backend", "fake", "audio", "list")
    assert code == 0 and "did not list" not in out, out


class _RealishStub:
    """A backend that enumerated only the motherboard, the way a busy card disappears."""

    name = "alsa"

    def devices(self):
        from minirew.audio_io import DeviceInfo

        return [DeviceInfo(name="HDA Intel PCH HDMI", index=0, max_output_channels=2)]
