"""Static response plots for the plan report (``mini-lu3.6``).

The report has to show three things per channel - what was measured (**before**), what the
plan leaves behind (**after**), and what the filters themselves do (**predicted**) - and it
has to do it in a file a human opens in a browser or an email, with no JavaScript and no
build step.  So: :mod:`matplotlib` on the ``Agg`` backend, written out as **SVG**.  SVG is
text, so it diffs, it inlines into ``report.html`` without an ``<img>`` request, and it
stays crisp on a phone.

Two things are deliberate:

* **headless by construction**.  ``Agg`` is selected before :mod:`matplotlib.pyplot` is
  imported, so the module works over ssh, in CI and inside a container with no display.
  Nothing here reads a font config beyond matplotlib's own defaults and nothing opens a
  window.
* **reproducible bytes**.  ``svg.hashsalt`` is pinned and the ``Date`` metadata is dropped,
  which makes two renders of the same figure byte-identical (matplotlib would otherwise
  stamp a timestamp and randomise its ids).  A committed golden plot therefore means
  something - ``tests/test_report_plots.py`` pins one.

matplotlib is imported lazily inside :func:`figure_svg` so that a plan built with
``--no-plots`` (or a library caller that only wants ``plan.json``) never pays the ~0.5 s
import cost.  A missing matplotlib is a :class:`~minirew.errors.PlanningError` naming the
extra to install, not a traceback from a report that was 90 % written.
"""

from __future__ import annotations

import io
from collections.abc import Mapping, Sequence
from typing import Any

from .errors import PlanningError

__all__ = [
    "PLOT_DPI",
    "PLOT_SIZE_IN",
    "PANEL_BAND_OCTAVES",
    "TRACES",
    "VERIFY_TRACES",
    "figure_svg",
    "is_available",
    "panel_figure_svg",
    "response_figure_svg",
]

#: Figure size in inches and the dpi the SVG is drawn at (SVG carries both as a viewBox).
PLOT_SIZE_IN: tuple[float, float] = (7.6, 4.4)
PLOT_DPI: int = 110

#: How much wider than the data a frequency axis is drawn, in octaves at each end.
PANEL_BAND_OCTAVES: float = 0.15

#: The three panels, in the order the report tells the story in, and what each draws out of
#: a channel's ``curves`` mapping.  ``target`` is drawn on the first two: it is the question
#: and the after panel is the answer to it.
TRACES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("before", "before: measured against the target", ("measured_db", "target_db")),
    ("after", "after: measured with the plan applied", ("corrected_db", "target_db")),
    ("predicted", "predicted: what the filters add", ("eq_db",)),
)

#: The same story as :data:`TRACES`, with one thing added to the middle panel: what the plan
#: *predicted* the after curve would be, so a verification plot shows the claim and the
#: measurement in the same axes (``mini-lu3.8``).
VERIFY_TRACES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("before", "before: measured against the target", ("measured_db", "target_db")),
    (
        "after",
        "after: re-measured with the plan, against what it predicted",
        ("corrected_db", "predicted_db", "target_db"),
    ),
    ("predicted", "predicted: what the filters add", ("eq_db",)),
)

#: Line style per trace key: ``(colour, dash, width)``.  Colours are chosen to stay apart
#: for the two common kinds of colour-blindness (blue/orange, not red/green).
_STYLE: dict[str, tuple[str, str, float]] = {
    "measured_db": ("#1b3a6b", "", 1.1),
    "target_db": ("#8c8c8c", "--", 1.0),
    "corrected_db": ("#c25e00", "", 1.1),
    "eq_db": ("#1b7f4b", "", 1.3),
    "predicted_db": ("#7a5cad", ":", 1.0),
}

_LABEL: dict[str, str] = {
    "measured_db": "measured",
    "target_db": "target",
    "corrected_db": "with plan",
    "eq_db": "PEQ",
    "predicted_db": "predicted",
}


def is_available() -> bool:
    """Whether matplotlib can be imported here (the report degrades, never crashes)."""
    try:
        import importlib.util

        return importlib.util.find_spec("matplotlib") is not None
    except ImportError:  # pragma: no cover - a broken install, not a missing one
        return False


def _pyplot() -> Any:
    """Import matplotlib on the Agg backend and return ``pyplot``.

    ``matplotlib.use("Agg")`` has to happen before ``pyplot`` is imported, so the two lines
    belong together; forcing Agg also overrides an operator's ``MPLBACKEND`` (a ``TkAgg``
    default on a desktop would otherwise try to open a window from a headless job).
    """
    try:
        import matplotlib

        matplotlib.use("Agg", force=True)
        import matplotlib.pyplot as plt
    except ImportError as exc:  # pragma: no cover - depends on the environment
        raise PlanningError(
            f"the report's plots need matplotlib, which is not importable here: {exc}; "
            "install it (uv sync) or pass --no-plots"
        ) from exc
    return plt


def _context() -> Any:
    """A figure-creating context with the reproducible-bytes rcParams applied."""
    plt = _pyplot()
    import matplotlib as mpl

    # Pinned so a render is a function of its data and nothing else (see the module
    # docstring): the id salt, the fonts (DejaVu Sans is matplotlib's own default, named so
    # a later fontconfig change cannot move the tick labels) and no date in the file.
    mpl.rcParams["svg.hashsalt"] = "minirew"
    mpl.rcParams["svg.fonttype"] = "none"  # text stays text: greppable, tiny, accessible
    mpl.rcParams["font.family"] = "DejaVu Sans"
    mpl.rcParams["font.size"] = 8.5
    mpl.rcParams["axes.grid"] = True
    mpl.rcParams["grid.alpha"] = 0.32
    mpl.rcParams["grid.linewidth"] = 0.6
    mpl.rcParams["axes.axisbelow"] = True
    mpl.rcParams["figure.facecolor"] = "white"
    mpl.rcParams["savefig.facecolor"] = "white"
    return plt


def _draw_panel(
    ax: Any, freqs: Sequence[float], curves: Mapping[str, Sequence[float]], keys: tuple[str, ...]
) -> None:
    """One panel: the named traces from ``curves``, log-frequency in, dB out."""
    for key in keys:
        if key not in curves:
            continue
        colour, dash, width = _STYLE[key]
        ax.plot(
            freqs,
            curves[key],
            color=colour,
            linestyle=dash or "-",
            linewidth=width,
            label=_LABEL[key],
        )
    ax.set_xscale("log")
    lo, hi = float(freqs[0]), float(freqs[-1])
    pad = 2.0**PANEL_BAND_OCTAVES
    ax.set_xlim(lo / pad, min(hi * pad, 24_000.0))
    ax.set_ylim(-24.0, 14.0)
    ax.set_ylabel("level (dB)")
    if ax.get_legend_handles_labels()[0]:
        ax.legend(loc="lower right", ncols=len(keys))


def _mark_filters(ax: Any, filters: Sequence[Mapping[str, Any]]) -> None:
    """Tick the filter centres on the predicted panel: which biquad is which bump."""
    for entry in filters:
        freq = entry.get("freq_hz")
        if freq is None:
            continue
        ax.axvline(float(freq), color="#1b7f4b", linewidth=0.5, alpha=0.45)


def figure_svg(figure: Any) -> str:
    """Render a matplotlib *figure* to an SVG string, without a timestamp.

    The single place the ``Date`` metadata is dropped: with ``svg.hashsalt`` pinned in
    :func:`_context`, this is what makes the bytes of a plot a function of its data.
    """
    buffer = io.StringIO()
    figure.savefig(buffer, format="svg", metadata={"Date": None})
    import matplotlib.pyplot as plt

    plt.close(figure)
    return buffer.getvalue()


def response_figure_svg(
    freqs: Sequence[float],
    curves: Mapping[str, Sequence[float]],
    *,
    title: str,
    subtitle: str = "",
    panels: tuple[tuple[str, str, tuple[str, ...]], ...] = TRACES,
    filters: Sequence[Mapping[str, Any]] = (),
) -> bytes:
    """A three-panel before / after / predicted figure as SVG bytes.

    ``curves`` holds one sequence per trace key (``measured_db``, ``target_db``,
    ``corrected_db``, ``eq_db``) on the shared ``freqs`` grid; a panel that names a key the
    channel does not have is drawn empty rather than failing, because a plan with no EQ has
    nothing to predict and the report still wants its row.
    """
    plt = _context()
    figure, axes = plt.subplots(
        len(panels), 1, figsize=(PLOT_SIZE_IN[0], PLOT_SIZE_IN[1] * len(panels) / 3.0), dpi=PLOT_DPI
    )
    axes = list(axes) if len(panels) > 1 else [axes]
    for ax, (_key, caption, keys) in zip(axes, panels, strict=True):
        _draw_panel(ax, freqs, curves, keys)
        ax.set_title(caption, fontsize=9, loc="left")
    axes[-1].set_xlabel("frequency (Hz)")
    if filters:
        _mark_filters(axes[-1], filters)
    figure.suptitle(title, fontsize=11, x=0.012, ha="left")
    if subtitle:
        figure.suptitle(subtitle, fontsize=8.5, x=0.012, y=0.965, ha="left", color="#555555")
    figure.tight_layout(rect=(0.0, 0.0, 1.0, 0.955 if subtitle else 1.0))
    return figure_svg(figure).encode("utf-8")


def panel_figure_svg(
    freqs: Sequence[float],
    curves: Mapping[str, Sequence[float]],
    *,
    keys: tuple[str, ...],
    title: str,
    subtitle: str = "",
) -> bytes:
    """A single-panel plot (the merged-sub figure, which has no filter list of its own)."""
    panel = ((title, title, keys),)
    return response_figure_svg(freqs, curves, title=title, subtitle=subtitle, panels=panel)
