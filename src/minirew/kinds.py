"""What a measurement session may measure, and how a rig changes when it does not.

One vocabulary, three callers: the API's ``kinds`` field (``mini-pep.1``), the CLI's
``minirew measure spl|sweep|ir`` positionals (``mini-pep.6``) and the run journal, which
decides which per-job artefacts belong to a session.  Before this module the words lived in
:mod:`minirew.server.runner`, which meant anything reusing them had to import the web
layer; the whole point of moving them out is that ``minirew measure spl`` on a laptop with
no server running uses *exactly* the code the server uses.

``level``
    a short probe sweep, read for its SPL - what an operator watches while turning a trim.
``sweep``
    the rig's full log sweep, kept as a curve (``fr.csv``) without the impulse response.
``ir``
    the full chain: sweep, deconvolution, impulse response, transfer function.  Asking for
    ``ir`` implies the other two, because that is what the measurement produces anyway.
"""

from __future__ import annotations

import copy
from collections.abc import Iterable, Sequence
from dataclasses import replace
from typing import Any

from .errors import ConfigError
from .rig import Rig

#: What a session may be asked to measure, in the canonical order.
MEASUREMENT_KINDS: tuple[str, ...] = ("level", "sweep", "ir")
#: Used when nothing was asked for: the full chain, the workflow of record.
DEFAULT_KINDS: tuple[str, ...] = ("ir",)
#: A level-only session plays a short probe instead of the rig's multi-second sweep: the
#: operator is watching a meter, and 8 s per channel for that is a bad UI.
LEVEL_PROBE_S = 2.0
#: The CLI's extra spellings.  ``spl`` is what an operator calls a level reading - the
#: ticket's ``minirew measure spl`` - and ``all`` is every kind.
CLI_KIND_ALIASES: dict[str, str] = {"spl": "level", "all": "all"}


def resolve_kinds(values: Iterable[str] | None) -> tuple[str, ...]:
    """Normalise requested measurement kinds into the canonical order (raises ``ValueError``)."""
    if values is None:
        return DEFAULT_KINDS
    requested: set[str] = set()
    for value in values:
        text = str(value).strip().lower()
        if not text:
            continue
        if text == "all":
            requested.update(MEASUREMENT_KINDS)
            continue
        if text not in MEASUREMENT_KINDS:
            raise ValueError(
                f"unknown measurement kind {text!r}; expected one of"
                f" {', '.join(MEASUREMENT_KINDS)} (or 'all')"
            )
        requested.add(text)
    if not requested:
        return DEFAULT_KINDS
    return tuple(kind for kind in MEASUREMENT_KINDS if kind in requested)


def cli_kinds(values: Sequence[str] | None) -> tuple[str, ...]:
    """``minirew measure spl sweep`` -> ``("level", "sweep")`` (CLI spellings in, kinds out).

    A refusal is :class:`~minirew.errors.ConfigError`, which is what ``minirew`` prints as
    one line with exit ``2`` - a mistyped kind is a usage mistake, not a crash.
    """
    if not values:
        return DEFAULT_KINDS
    mapped = [CLI_KIND_ALIASES.get(str(v).strip().lower(), str(v).strip().lower()) for v in values]
    try:
        return resolve_kinds(mapped)
    except ValueError as exc:
        raise ConfigError(
            f"{exc}; `minirew measure` also accepts 'spl' (a level reading) and 'all'"
        ) from exc


def rig_for_kinds(rig: Rig, kinds: Sequence[str]) -> Rig:
    """The rig to run with: a short probe sweep when the session only wants levels.

    Anything that keeps an impulse response or a curve needs the rig's own sweep, so this is
    a no-op for ``ir`` and ``sweep`` (and for an empty request, which measures nothing).
    """
    if not kinds or "ir" in kinds or "sweep" in kinds:
        return rig
    probe = copy.deepcopy(rig)
    for channel in probe.channels:
        spec = channel.default_sweep()
        channel.sweep = replace(spec, duration_s=min(float(spec.duration_s), LEVEL_PROBE_S))
    probe.validate()
    return probe


def kinds_of_manifest(manifest: dict[str, Any]) -> tuple[str, ...]:
    """The kinds a stored run recorded (``ir`` for a run written before kinds existed)."""
    recorded = manifest.get("kinds") or ()
    try:
        return resolve_kinds(recorded) if recorded else DEFAULT_KINDS
    except ValueError:
        return DEFAULT_KINDS


__all__ = [
    "CLI_KIND_ALIASES",
    "DEFAULT_KINDS",
    "LEVEL_PROBE_S",
    "MEASUREMENT_KINDS",
    "cli_kinds",
    "kinds_of_manifest",
    "rig_for_kinds",
    "resolve_kinds",
]
