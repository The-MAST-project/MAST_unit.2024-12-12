"""The V-curve picture's colors, and saving it on white and on dark.

``vcurve.png`` is the picture on white, for reports and the GUI. ``vcurve-dark.png`` beside it is
the same picture in dark colors, for the dome and the control room at night. Each plotter keeps
its own drawing and passes it to :func:`save_light_and_dark`.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from common.filer import MoveGuardian

if TYPE_CHECKING:
    from matplotlib.axes import Axes

PNG_FILE = "vcurve.png"
DARK_PNG_FILE = "vcurve-dark.png"


@dataclass(frozen=True)
class Palette:
    """The colors a V-curve is drawn in, by role."""

    background: str
    ink: str
    frame: str  # the axes' border
    grid: str
    legend_edge: str
    curve: str
    samples: str
    alert: str
    best: str
    tolerance: str


#: ps3cli's plot.
PS3_LIGHT = Palette(
    background="white",
    ink="black",
    frame="black",
    grid="#b0b0b0",
    legend_edge="0.8",
    curve="blue",
    samples="green",
    alert="red",
    best="black",
    tolerance="green",
)
#: GitHub Primer's dark colors, matched to the light ones role for role.
PS3_DARK = Palette(
    background="#0d1117",
    ink="#e6edf3",
    frame="#30363d",
    grid="#30363d",
    legend_edge="#30363d",
    curve="#4493f8",
    samples="#3fb950",
    alert="#ff7b72",
    best="#e6edf3",
    tolerance="#3fb950",
)
#: The HFD plot.
HFD_LIGHT = replace(
    PS3_LIGHT, curve="tab:green", samples="tab:blue", alert="tab:red", best="tab:orange", tolerance="tab:orange"
)
HFD_DARK = replace(PS3_DARK, curve="#3fb950", samples="#4493f8", best="#d29922", tolerance="#d29922")


def apply_palette(ax: Axes, palette: Palette) -> None:
    """Color what is not data: the background, border, ticks, labels, title and legend."""
    ax.figure.set_facecolor(palette.background)
    ax.set_facecolor(palette.background)
    for spine in ax.spines.values():
        spine.set_color(palette.frame)
    ax.tick_params(color=palette.frame, labelcolor=palette.ink)
    for text in (ax.title, ax.xaxis.label, ax.yaxis.label):
        text.set_color(palette.ink)
    legend = ax.get_legend()
    if legend is not None:
        legend.get_frame().set(facecolor=palette.background, edgecolor=palette.legend_edge)
        for text in legend.get_texts():
            text.set_color(palette.ink)


def save_light_and_dark(
    folder: str,
    draw: Callable[[Axes, Palette], None],
    *,
    light: Palette,
    dark: Palette,
    figsize: tuple[float, float],
    dpi: int,
) -> None:
    """Save ``draw``'s picture into ``folder`` as ``PNG_FILE`` and ``DARK_PNG_FILE``.

    On bare Agg figures, not through pyplot: no window and nothing shared with another thread.
    Both are rendered before either is renamed into place, the light one last, so ``PNG_FILE``
    being there means both are, and whole.
    """
    from matplotlib.backends.backend_agg import FigureCanvasAgg  # noqa: PLC0415 -- only to save
    from matplotlib.figure import Figure  # noqa: PLC0415

    pictures = ((Path(folder) / DARK_PNG_FILE, dark), (Path(folder) / PNG_FILE, light))
    saved = []
    with MoveGuardian().protect([path for path, _ in pictures]):
        for path, palette in pictures:
            fig = Figure(figsize=figsize)
            FigureCanvasAgg(fig)
            draw(fig.add_subplot(), palette)
            part = path.with_name(f"{path.name}.part")
            fig.savefig(part, format="png", dpi=dpi)
            saved.append((part, path))
        for part, path in saved:
            os.replace(part, path)
