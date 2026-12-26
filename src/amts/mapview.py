"""A text map of one direction of a route: the line, its stops and the buses on it.

Works like the Delhi map: arrows pan, + and - zoom, 0 fits the whole route.
Pure drawing code, so it can be tested without a terminal.

Cells are about twice as tall as wide, so one row covers twice the metres of one column.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from amts.geo import Leg

ARROWS = ("^", ">", "v", "<")  # north, east, south, west
NAMES_BELOW_M_PER_COL = 100  # zoomed in at least this far: stop names are written next to the stops
NAME_MAX = 24


@dataclass(slots=True)
class Viewport:
    x: float  # centre, metres east (same flat map as Leg.to_xy)
    y: float  # centre, metres north
    m_per_col: float


@dataclass(slots=True)
class MapBus:
    label: str  # short text, for example "66"
    lat: float
    lon: float
    heading: float | None
    style: str = ""
    selected: bool = False
    idle: bool = False  # position known but the bus has no trip: drawn with a "?"
    halted: bool = False  # no trip and not moving (our guess): drawn as (66)
    away: bool = False  # far from the route line: drawn with a "!" at the end


def short_label(regno: str) -> str:
    """'ABAC-66' -> '66', 'AEEV165' -> '165'. Falls back to the last 3 characters."""
    digits = ""
    for ch in reversed(regno.strip()):
        if ch.isdigit():
            digits = ch + digits
        elif digits:
            break
    return digits[-3:] or regno.strip()[-3:]


def arrow(heading: float | None) -> str:
    return "" if heading is None else ARROWS[int(((heading % 360) + 45) // 90) % 4]


def fit(leg: Leg, w: int, h: int, extra: list[tuple[float, float]] | None = None) -> Viewport:
    """A view with the whole route line in it, and also the extra (lat, lon) points (for example a bus far from the line)."""
    x0, y0, x1, y1 = leg.bounds()
    for lat, lon in extra or []:
        x, y = leg.to_xy(lat, lon)
        x0, x1, y0, y1 = min(x0, x), max(x1, x), min(y0, y), max(y1, y)
    width, height = max(x1 - x0, 100.0), max(y1 - y0, 100.0)
    m_per_col = max(width / max(10, w - 8), height / (2 * max(4, h - 2))) * 1.05
    return Viewport((x0 + x1) / 2, (y0 + y1) / 2, m_per_col)


def centred_on(leg: Leg, lat: float, lon: float, vp: Viewport) -> Viewport:
    x, y = leg.to_xy(lat, lon)
    return Viewport(x, y, vp.m_per_col)


def zoom(vp: Viewport, factor: float) -> Viewport:
    return Viewport(vp.x, vp.y, min(max(vp.m_per_col * factor, 5.0), 5000.0))


def pan(vp: Viewport, cols: float, rows: float) -> Viewport:
    """Move the view by a number of columns right and rows up."""
    return Viewport(vp.x + cols * vp.m_per_col, vp.y + rows * 2 * vp.m_per_col, vp.m_per_col)


def _cell(vp: Viewport, w: int, h: int, x: float, y: float) -> tuple[int, int]:
    return round((x - vp.x) / vp.m_per_col + w / 2), round(h / 2 - (y - vp.y) / (2 * vp.m_per_col))


def _line_char(dc: int, dr: int) -> str:
    """Character for a line going dc columns right and dr rows down. A row is about twice as tall as a column."""
    if dc == 0 and dr == 0:
        return "-"
    angle = math.degrees(math.atan2(2 * abs(dr), abs(dc)))  # 0 = flat, 90 = upright, as it looks on screen
    if angle < 25:
        return "-"
    if angle > 65:
        return "|"
    return "\\" if (dc > 0) == (dr > 0) else "/"  # screen rows grow downwards


def _bresenham(c0: int, r0: int, c1: int, r1: int):
    dc, dr = abs(c1 - c0), -abs(r1 - r0)
    sc, sr = (1 if c0 < c1 else -1), (1 if r0 < r1 else -1)
    err = dc + dr
    while True:
        yield c0, r0
        if c0 == c1 and r0 == r1:
            return
        e2 = 2 * err
        if e2 >= dr:
            err += dr
            c0 += sc
        if e2 <= dc:
            err += dc
            r0 += sr


def add_scale_bar(canvas: list[list[tuple[str, str]]], w: int, h: int, vp: Viewport) -> None:
    """Draw a scale bar such as +---+ 1 km on the last row."""
    target = vp.m_per_col * 14
    nice = next((n for n in (50, 100, 200, 500, 1000, 2000, 5000, 10000, 20000) if n >= target), 20000)
    cols = max(3, round(nice / vp.m_per_col))
    bar = "+" + "-" * (cols - 2) + "+"
    label = f"{nice / 1000:g} km" if nice >= 1000 else f"{nice} m"
    for start, chunk in ((1, bar), (cols + 2, label)):
        for i, ch in enumerate(chunk):
            if 0 <= start + i < w and 0 <= h - 1 < len(canvas):
                canvas[h - 1][start + i] = (ch, "dim")


def render(
    w: int,
    h: int,
    vp: Viewport,
    leg: Leg,
    buses: list[MapBus],
    *,
    highlight_stop: str | None = None,
) -> list[list[tuple[str, str]]]:
    """Return h rows of w cells, each cell (character, style name)."""
    canvas: list[list[tuple[str, str]]] = [[(" ", "")] * w for _ in range(h)]

    def put(c: int, r: int, ch: str, style: str = "") -> None:
        if 0 <= r < h and 0 <= c < w:
            canvas[r][c] = (ch, style)

    def text(c: int, r: int, s: str, style: str) -> None:
        for i, ch in enumerate(s):
            put(c + i, r, ch, style)

    # the line: first collect the cells it passes, then choose each character from the direction
    # of the line a few cells either side, so a curve does not turn into noise
    path: list[tuple[int, int]] = []
    prev = None
    for lat, lon in leg.latlon:
        cell = _cell(vp, w, h, *leg.to_xy(lat, lon))
        if prev is not None and prev != cell:
            far = (
                (prev[0] < -w and cell[0] < -w) or (prev[0] > 2 * w and cell[0] > 2 * w)
                or (prev[1] < -h and cell[1] < -h) or (prev[1] > 2 * h and cell[1] > 2 * h)
            )  # fmt: skip
            if not far:
                path.extend(list(_bresenham(prev[0], prev[1], cell[0], cell[1]))[1:])
        prev = cell
    for i, (c, r) in enumerate(path):
        lo, hi = path[max(0, i - 3)], path[min(len(path) - 1, i + 3)]
        put(c, r, _line_char(hi[0] - lo[0], hi[1] - lo[1]), "dim")

    # stops: all of them when zoomed in, otherwise only the two ends (64 marks would hide the line).
    # Names: the two ends and the highlighted stop always; the others once zoomed in far enough, each one only
    # where its name does not run over another name, the route line or a bus.
    zoomed_in = vp.m_per_col <= 120
    names_on = vp.m_per_col <= NAMES_BELOW_M_PER_COL
    on_line = set(path)
    taken: set[tuple[int, int]] = set()
    pending: list[tuple[int, int, str]] = []

    def claim(c: int, r: int, name: str) -> bool:
        cells = {(c + i, r) for i in range(-1, len(name) + 1)}
        if cells & taken or (cells & on_line):
            return False
        taken.update(cells)
        return True

    for n, (name, lat, lon, _arc) in enumerate(leg.stops):
        c, r = _cell(vp, w, h, *leg.to_xy(lat, lon))
        end = n in (0, len(leg.stops) - 1)
        if name == highlight_stop:
            put(c, r, "O", "warn")
            text(c + 2, r, name, "warn")
            taken.update((c + i, r) for i in range(-1, len(name) + 3))
        elif end:
            put(c, r, "#", "cyan")
            text(c + 2, r, name, "cyan")
            taken.update((c + i, r) for i in range(-1, len(name) + 3))
        elif zoomed_in:
            put(c, r, "o", "cyan")
            if names_on and -2 <= r <= h + 1:
                pending.append((c, r, name[:NAME_MAX]))
    for c, r, name in pending:
        for dc, dr in ((2, 0), (-2 - len(name), 0), (2, -1), (2, 1), (-2 - len(name), -1), (-2 - len(name), 1)):
            if claim(c + dc, r + dr, name):
                text(c + dc, r + dr, name, "dim")
                break

    # buses on top
    for b in sorted(buses, key=lambda b: b.selected):
        c, r = _cell(vp, w, h, *leg.to_xy(b.lat, b.lon))
        label = f"({b.label})" if b.halted else b.label + arrow(b.heading) + ("?" if b.idle else "")
        label += "!" if b.away else ""
        text(c - len(label) // 2, r, label, "sel" if b.selected else (b.style or "bold"))

    add_scale_bar(canvas, w, h, vp)
    return canvas


def draw(scr, y0: int, canvas: list[list[tuple[str, str]]]) -> None:
    """Send a rendered canvas to a screen, grouping runs of the same style into one write."""
    for r, row in enumerate(canvas):
        c = 0
        while c < len(row):
            style = row[c][1]
            end = c
            while end < len(row) and row[end][1] == style:
                end += 1
            chunk = "".join(ch for ch, _ in row[c:end])
            if chunk.strip() or style in ("sel", "warn"):
                scr.put(y0 + r, c, chunk, style)
            c = end


def metres_label(m: float | None) -> str:
    if m is None or math.isnan(m):
        return "-"
    return f"{m / 1000:.1f} km" if m >= 1000 else f"{round(m, -1):.0f} m"
