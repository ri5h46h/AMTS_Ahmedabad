"""A text map of the whole city: one mark for every bus the collector has a position for.

Pure drawing code, tested without a terminal. It reuses the view and pan/zoom of the route map.
No streets and no route lines: the buses themselves show where the roads are. Far out, one cell can
hold several buses (shown as a number); zoomed in, each bus gets its short label and heading arrow.

Marks (far out):   o bus with a trip     ? bus without a trip     . GPS older than 10 minutes
                   2..9 or * several buses in one cell           @ the selected bus
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from amts.mapview import Viewport, _cell, add_scale_bar, arrow

ORIGIN = (23.03, 72.58)  # about the middle of Ahmedabad; only the zero point of the flat map
LABELS_BELOW_M_PER_COL = 160  # zoomed in beyond this: label every bus instead of one mark per cell
M_PER_DEG_LAT = 110574.0


def to_xy(lat: float, lon: float) -> tuple[float, float]:
    """Metres east and north of ORIGIN (a flat map is fine over one city)."""
    return (
        (lon - ORIGIN[1]) * 111320.0 * math.cos(math.radians(ORIGIN[0])),
        (lat - ORIGIN[0]) * M_PER_DEG_LAT,
    )


@dataclass(slots=True)
class CityBus:
    label: str
    lat: float
    lon: float
    heading: float | None
    kind: str  # "trip" | "idle" | "stale"
    style: str = ""
    selected: bool = False


MARK = {"trip": "o", "idle": "?", "stale": "."}


def fit(buses: list[CityBus], w: int, h: int) -> Viewport:
    """A view with every bus in it (the whole city when there are none)."""
    if not buses:
        return Viewport(0.0, 0.0, 400.0)
    pts = [to_xy(b.lat, b.lon) for b in buses]
    x0, x1 = min(p[0] for p in pts), max(p[0] for p in pts)
    y0, y1 = min(p[1] for p in pts), max(p[1] for p in pts)
    width, height = max(x1 - x0, 500.0), max(y1 - y0, 500.0)
    m_per_col = max(width / max(10, w - 6), height / (2 * max(4, h - 2))) * 1.1
    return Viewport((x0 + x1) / 2, (y0 + y1) / 2, m_per_col)


def centred_on(bus: CityBus, vp: Viewport) -> Viewport:
    x, y = to_xy(bus.lat, bus.lon)
    return Viewport(x, y, vp.m_per_col)


def render(w: int, h: int, vp: Viewport, buses: list[CityBus]) -> list[list[tuple[str, str]]]:
    canvas: list[list[tuple[str, str]]] = [[(" ", "")] * w for _ in range(h)]

    def put(c: int, r: int, ch: str, style: str = "") -> None:
        if 0 <= r < h - 1 and 0 <= c < w:  # the last row is for the scale bar
            canvas[r][c] = (ch, style)

    def text(c: int, r: int, s: str, style: str) -> None:
        for i, ch in enumerate(s):
            put(c + i, r, ch, style)

    if vp.m_per_col <= LABELS_BELOW_M_PER_COL:
        for b in sorted(buses, key=lambda b: (b.selected, b.kind != "trip")):
            c, r = _cell(vp, w, h, *to_xy(b.lat, b.lon))
            label = b.label + arrow(b.heading) + ("?" if b.kind == "idle" else "")
            text(c - len(label) // 2, r, label, "sel" if b.selected else (b.style or "bold"))
    else:
        cells: dict[tuple[int, int], list[CityBus]] = {}
        for b in buses:
            cells.setdefault(_cell(vp, w, h, *to_xy(b.lat, b.lon)), []).append(b)
        for (c, r), group in cells.items():
            if len(group) == 1:
                b = group[0]
                put(c, r, MARK[b.kind], b.style or "bold")
            else:
                best = min(group, key=lambda b: {"trip": 0, "idle": 1, "stale": 2}[b.kind])
                put(c, r, str(len(group)) if len(group) < 10 else "*", best.style or "bold")
        for b in buses:
            if b.selected:
                c, r = _cell(vp, w, h, *to_xy(b.lat, b.lon))
                put(c, r, "@", "sel")
                text(c + 2, r, b.label, "sel")
    add_scale_bar(canvas, w, h, vp)
    return canvas


__all__ = ["CityBus", "centred_on", "fit", "render", "to_xy"]
