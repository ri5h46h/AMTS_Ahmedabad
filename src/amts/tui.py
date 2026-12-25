"""Terminal explorer for AMTS buses (curses), in the style of delhi_bus_tui.py.

Screens (the mode name is shown in the top bar):

    home    saved lists and how old they are          keys: r v / f t ? q
    search  type to filter routes / buses / stops      Enter picks, Esc cancels
    route   live buses on a route, both directions     Enter opens a bus
    bus     one bus: its stops with times              f refreshes
    board   arrival board of a stop                    Enter opens a bus
    status  health check of every endpoint
    help

Background threads (so the screen never freezes):
    * a live thread refreshes the current route / bus / board every --interval seconds
    * a master thread keeps the saved lists up to date (only if older than --max-age)
All requests go through one client, one at a time, at least 2 s apart.

Run:  uv run amts          (screen)
      uv run amts refresh  (download the saved lists now)
      uv run amts status   (check every endpoint)
"""

from __future__ import annotations

import argparse
import curses
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from amts.api import (
    AmtsClient,
    ApiError,
    Board,
    BusTrip,
    RouteLive,
    age_seconds,
    parse_board,
    parse_bus_trip,
    parse_route_live,
)
from amts.masters import Masters, RefreshResult, age_text
from amts.status import Check, check_all, format_check

# GPS age thresholds (provisional; the server gives no "stale" flag we trust).
GPS_FRESH_S = 120
GPS_STALE_S = 600

ENTER_KEYS = {10, 13, curses.KEY_ENTER}
BACKSPACE_KEYS = {127, 8, curses.KEY_BACKSPACE}
ESC = 27

HELP = [
    "AMTS Ahmedabad bus explorer",
    "",
    "r  find a route by number or name      v  find a bus by plate      /  find a stop",
    "Up/Down, j/k, PgUp/PgDn, Home/End  move       Enter  open       Esc or q  back",
    "f  refresh now (live screens: this view; home: download the saved lists)",
    "t  check every endpoint (status)       ?  this help       q  quit (from home)",
    "",
    "What you are looking at",
    "  - Route: one call returns both directions. GPS age is time since the bus last sent a position.",
    "  - Bus: the stops of its current trip. 'Skipped' is the API's own word; why it marks so many",
    "    stops is not understood yet. Actual times are sparse (often missing for early stops).",
    "  - Stop board: AMC's live estimates for a stop. ETA values are AMC's, not checked by us.",
    "  - Stop search gives MASTER station IDs. A route's stops use a different ID system,",
    "    so a stop on the bus screen can not be opened as a board yet.",
]


# --------------------------------------------------------------------------
# Screens: a real curses one and a text grid for tests
# --------------------------------------------------------------------------


class CursesScreen:
    def __init__(self, win: Any) -> None:
        self.win = win
        self.attrs: dict[str, int] = {"": 0}
        self._init_styles()

    def _init_styles(self) -> None:
        bold, rev, dim = curses.A_BOLD, curses.A_REVERSE, getattr(curses, "A_DIM", 0)
        self.attrs.update(bold=bold, sel=rev, dim=dim, hdr=rev | bold)
        if curses.has_colors():
            curses.start_color()
            try:
                curses.use_default_colors()
                bg = -1
            except curses.error:
                bg = curses.COLOR_BLACK
            for i, color in enumerate(
                (curses.COLOR_CYAN, curses.COLOR_GREEN, curses.COLOR_YELLOW, curses.COLOR_RED), 1
            ):
                curses.init_pair(i, color, bg)
            curses.init_pair(5, curses.COLOR_WHITE, curses.COLOR_BLUE)
            self.attrs.update(
                cyan=curses.color_pair(1) | bold,
                ok=curses.color_pair(2),
                warn=curses.color_pair(3),
                err=curses.color_pair(4) | bold,
                hdr=curses.color_pair(5) | bold,
            )
        else:
            self.attrs.update(cyan=bold, ok=0, warn=bold, err=bold | rev)

    def size(self) -> tuple[int, int]:
        return self.win.getmaxyx()

    def clear(self) -> None:
        self.win.erase()

    def refresh(self) -> None:
        self.win.refresh()

    def put(self, y: int, x: int, text: str, style: str = "") -> None:
        h, w = self.size()
        if y < 0 or y >= h or x >= w:
            return
        text = text[: max(0, w - x - (1 if y == h - 1 else 0))]  # the last cell of the last row can not be written
        try:
            self.win.addstr(y, x, text, self.attrs.get(style, 0))
        except curses.error:
            pass


class GridScreen:
    """Same interface as CursesScreen, but draws into a list of strings. Used by tests."""

    def __init__(self, h: int = 30, w: int = 100) -> None:
        self.h, self.w = h, w
        self.clear()

    def size(self) -> tuple[int, int]:
        return self.h, self.w

    def clear(self) -> None:
        self.grid = [[" "] * self.w for _ in range(self.h)]
        self.styles: dict[tuple[int, int], str] = {}

    def refresh(self) -> None:
        pass

    def put(self, y: int, x: int, text: str, style: str = "") -> None:
        if y < 0 or y >= self.h:
            return
        for i, ch in enumerate(text[: max(0, self.w - x)]):
            self.grid[y][x + i] = ch
            self.styles[(y, x + i)] = style

    def lines(self) -> list[str]:
        return ["".join(row).rstrip() for row in self.grid]

    def text(self) -> str:
        return "\n".join(self.lines())


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------


def fit(text: str, width: int) -> str:
    """Cut to width with '~' at the end if it was too long, pad with spaces if too short."""
    if len(text) > width:
        return text[: max(0, width - 1)] + "~" if width > 0 else ""
    return text.ljust(width)


def short_age(seconds: float | None) -> str:
    if seconds is None:
        return "?"
    if seconds < 0:
        return "0s"
    if seconds < 90:
        return f"{int(seconds)}s"
    if seconds < 5400:
        return f"{int(seconds // 60)}m"
    return f"{seconds / 3600:.1f}h"


def gps_style(seconds: float | None) -> str:
    if seconds is None:
        return "dim"
    if seconds <= GPS_FRESH_S:
        return "ok"
    return "warn" if seconds <= GPS_STALE_S else "err"


@dataclass
class Line:
    text: str
    style: str = ""
    item: int | None = None  # position among selectable rows, or None for plain text
    pin: bool = False  # pinned lines (at the top) stay on screen while the rest scrolls


@dataclass
class View:
    mode: str
    state: dict[str, Any] = field(default_factory=dict)
    cursor: int = 0
    top: int = 0


@dataclass
class Live:
    view: Any  # RouteLive | BusTrip | Board | None
    fetched_at: float | None
    error: str | None = None


# --------------------------------------------------------------------------
# The app
# --------------------------------------------------------------------------


class App:
    def __init__(
        self,
        client: AmtsClient | None,
        masters: Masters,
        *,
        interval: float = 15.0,
        max_age_s: float = 6 * 3600,
    ) -> None:
        self.client = client
        self.masters = masters
        self.interval = max(10.0, interval)
        self.max_age_s = max_age_s
        self.view = View("home")
        self.stack: list[View] = []
        self.quit = False
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.target: tuple | None = None
        self.live: dict[tuple, Live] = {}
        self.query = ""
        self.results: list[dict[str, Any]] = []
        self.refreshing = False
        self.refresh_note = ""
        self.status_checks: list[Check] = []
        self.status_running = False
        self.message = ""
        self.message_until = 0.0

    # ---- navigation ----

    def go(self, mode: str, *, replace: bool = False, **state: Any) -> None:
        if not replace:
            self.stack.append(self.view)
        self.view = View(mode, state)
        self._sync_target()

    def back(self) -> None:
        self.view = self.stack.pop() if self.stack else View("home")
        self._sync_target()

    def _sync_target(self) -> None:
        mode, st = self.view.mode, self.view.state
        if mode == "route":
            self.target = ("route", st["route_id"])
        elif mode == "bus":
            self.target = ("bus", st["vehicle_id"], st["regno"])
        elif mode == "board":
            self.target = ("board", st["station_id"])
        else:
            self.target = None
        self.wake.set()

    def say(self, text: str, seconds: float = 6.0) -> None:
        self.message, self.message_until = text, time.time() + seconds

    # ---- background work ----

    def fetch_live(self, target: tuple) -> None:
        """Download one live view and store it. On failure keep the old data and note the error."""
        try:
            assert self.client is not None
            kind = target[0]
            if kind == "route":
                view: Any = parse_route_live(self.client.route_tracking(target[1]).require_ok())
            elif kind == "bus":
                view = parse_bus_trip(self.client.vehicle_trip(target[1], target[2]).require_ok())
            else:
                view = parse_board(self.client.station_eta(target[1]).require_ok())
            record = Live(view, time.time())
        except Exception as exc:  # the thread must survive anything the server sends
            with self.lock:
                old = self.live.get(target)
            text = str(exc) if isinstance(exc, ApiError) else f"unexpected answer: {exc!r}"
            record = Live(old.view if old else None, old.fetched_at if old else None, text)
        with self.lock:
            self.live[target] = record

    def live_loop(self) -> None:
        while not self.quit:
            self.wake.wait(timeout=self.interval)
            self.wake.clear()
            target = self.target
            if self.quit or target is None:
                continue
            self.fetch_live(target)

    def start_live_thread(self) -> None:
        threading.Thread(target=self.live_loop, daemon=True).start()

    def refresh_masters(self, *, force: bool) -> None:
        if self.refreshing or self.client is None:
            self.say("already refreshing the saved lists")
            return
        self.refreshing = True
        threading.Thread(target=self._masters_worker, args=(force,), daemon=True).start()

    def _masters_worker(self, force: bool) -> None:
        done: list[RefreshResult] = []

        def progress(r: RefreshResult) -> None:
            done.append(r)
            self.refresh_note = f"saved lists: {len(done)}/6 checked ({r.name}: {r.status})"

        try:
            assert self.client is not None
            self.refresh_note = "saved lists: starting"
            results = self.masters.refresh_all(self.client, force=force, max_age_s=self.max_age_s, on_result=progress)
            bad = [r for r in results if r.status in ("kept old", "failed")]
            if bad:
                self.refresh_note = "problem: " + "; ".join(f"{r.name} {r.status} ({r.message})" for r in bad)
            elif any(r.status == "updated" for r in results):
                self.refresh_note = "saved lists updated just now"
            else:
                self.refresh_note = "saved lists are recent enough, nothing downloaded"
        except Exception as exc:
            self.refresh_note = f"problem refreshing saved lists: {exc!r}"
        finally:
            self.refreshing = False

    def start_status(self) -> None:
        if self.status_running or self.client is None:
            return
        self.status_running = True
        self.status_checks = []

        def work() -> None:
            try:
                assert self.client is not None
                check_all(self.client, self.masters, on_check=self.status_checks.append)
            except Exception as exc:
                self.status_checks.append(Check("status check", "-", "FAIL", 0.0, repr(exc)))
            finally:
                self.status_running = False

        threading.Thread(target=work, daemon=True).start()

    # ---- keys ----

    def item_count(self) -> int:
        mode = self.view.mode
        if mode == "search":
            return len(self.results)
        live = self.live.get(self.target) if self.target else None
        if mode == "route":
            return len(self.route_buses())
        if mode == "bus":
            return len(live.view.stops) if live and isinstance(live.view, BusTrip) else 0
        if mode == "board":
            return len(live.view.rows) if live and isinstance(live.view, Board) else 0
        return 0

    def route_buses(self) -> list[tuple[Any, Any]]:
        live = self.live.get(self.target) if self.target else None
        if not live or not isinstance(live.view, RouteLive):
            return []
        return [(d, b) for d in live.view.directions for b in d.buses]

    def on_key(self, k: int) -> None:
        if k in (-1, curses.KEY_RESIZE):
            return
        mode = self.view.mode
        if mode == "search":
            self._key_search(k)
            return
        if k in (ESC, ord("q")):
            if mode == "home":
                if k == ord("q"):
                    self.quit = True
                    self.wake.set()
            else:
                self.back()
            return
        if k == ord("?"):
            if mode != "help":
                self.go("help")
        elif k == ord("r"):
            self._open_search("route")
        elif k == ord("v"):
            self._open_search("bus")
        elif k == ord("/"):
            self._open_search("stop")
        elif k == ord("t"):
            if mode != "status":
                self.go("status")
            self.start_status()
        elif k == ord("f"):
            if mode == "home":
                self.refresh_masters(force=True)
            elif self.target:
                self.wake.set()
        elif k in ENTER_KEYS:
            self._enter()
        else:
            self._move(k)

    def _move(self, k: int) -> None:
        v = self.view
        n = self.item_count()
        page = 10
        step = {
            curses.KEY_UP: -1,
            ord("k"): -1,
            curses.KEY_DOWN: 1,
            ord("j"): 1,
            curses.KEY_PPAGE: -page,
            curses.KEY_NPAGE: page,
        }.get(k)
        if n:
            if step is not None:
                v.cursor = max(0, min(n - 1, v.cursor + step))
            elif k == curses.KEY_HOME:
                v.cursor = 0
            elif k == curses.KEY_END:
                v.cursor = n - 1
        else:  # plain text screens just scroll
            if step is not None:
                v.top = max(0, v.top + step)
            elif k == curses.KEY_HOME:
                v.top = 0

    def _open_search(self, kind: str) -> None:
        self.query = ""
        self.results = []
        if self.view.mode == "search":
            self.view = View("search", {"kind": kind})
        else:
            self.go("search", kind=kind)

    def _key_search(self, k: int) -> None:
        if k == ESC:
            self.back()
        elif k in ENTER_KEYS:
            self._enter()
        elif k in BACKSPACE_KEYS:
            self.query = self.query[:-1]
            self._research()
        elif k in (curses.KEY_UP, curses.KEY_DOWN, curses.KEY_PPAGE, curses.KEY_NPAGE, curses.KEY_HOME, curses.KEY_END):
            self._move(k)
        elif 32 <= k <= 126:
            self.query += chr(k)
            self._research()

    def _research(self) -> None:
        kind = self.view.state["kind"]
        if kind == "route":
            self.results = self.masters.search_routes(self.query)
        elif kind == "bus":
            self.results = self.masters.search_vehicles(self.query)
        else:
            self.results = self.masters.search_stations(self.query)
        self.view.cursor = 0
        self.view.top = 0

    def _enter(self) -> None:
        mode, v = self.view.mode, self.view
        if mode == "search":
            if not self.results:
                return
            row = self.results[min(v.cursor, len(self.results) - 1)]
            kind = v.state["kind"]
            if kind == "route":
                self.go("route", replace=True, route_id=int(row["strRouteId"]), title=str(row.get("strRouteNo", "")))
            elif kind == "bus":
                self.go("bus", replace=True, vehicle_id=int(row["vehicleid"]), regno=str(row["vehicleregno"]))
            else:
                self.go(
                    "board", replace=True, station_id=int(row["stationid"]), title=str(row.get("displaysationname", ""))
                )
        elif mode == "route":
            buses = self.route_buses()
            if buses:
                _, bus = buses[min(v.cursor, len(buses) - 1)]
                self._open_bus(bus.vehicle_id, bus.number)
        elif mode == "board":
            live = self.live.get(self.target) if self.target else None
            if live and isinstance(live.view, Board) and live.view.rows:
                row = live.view.rows[min(v.cursor, len(live.view.rows) - 1)]
                master = self.masters.find_vehicle(row.bus)
                if master:
                    self._open_bus(int(master["vehicleid"]), str(master["vehicleregno"]))
                else:
                    self.say(f"bus {row.bus} is not in the saved vehicle list")

    def _open_bus(self, vehicle_id: int | None, regno: str) -> None:
        if vehicle_id is None or not regno:
            self.say("this bus has no vehicle ID in the answer")
            return
        self.go("bus", vehicle_id=vehicle_id, regno=regno)

    # ---- drawing ----

    def draw(self, scr: Any) -> None:
        scr.clear()
        h, w = scr.size()
        if h < 6 or w < 40:
            scr.put(0, 0, "terminal too small", "warn")
            return
        body = getattr(self, f"_draw_{self.view.mode}")
        lines, sel = body(w)
        self._header(scr, w)
        self._lines(scr, 1, h - 1, w, lines, sel)
        self._footer(scr, h, w)

    def _header(self, scr: Any, w: int) -> None:
        m = self.masters
        label = {
            "home": "home",
            "search": f"find {self.view.state.get('kind', '')}",
            "route": "route",
            "bus": "bus",
            "board": "stop board",
            "status": "status",
            "help": "help",
        }[self.view.mode]
        text = f" AMTS Ahmedabad | {label} | routes {m.count('routes')}  stops {m.count('stations')}  buses {m.count('vehicles')}"
        scr.put(0, 0, fit(text, w), "hdr")

    def _footer(self, scr: Any, h: int, w: int) -> None:
        if self.message and time.time() < self.message_until:
            scr.put(h - 1, 0, fit(self.message, w), "warn")
            return
        keys = {
            "home": "r route  v bus  / stop  f download lists  t status  ? help  q quit",
            "search": "type to filter  Up/Down choose  Enter open  Esc cancel",
            "route": "Up/Down choose  Enter open bus  f refresh  r/v// search  Esc back",
            "bus": "Up/Down scroll  f refresh  Esc back",
            "board": "Up/Down choose  Enter open bus  f refresh  Esc back",
            "status": "t run again  Esc back",
            "help": "Esc back",
        }[self.view.mode]
        scr.put(h - 1, 0, fit(keys, w), "dim")

    def _lines(self, scr: Any, y0: int, y1: int, w: int, lines: list[Line], sel: int | None) -> None:
        pinned = 0
        while pinned < len(lines) and lines[pinned].pin:
            pinned += 1
        if y1 - y0 - pinned < 3:  # terminal too short to pin anything
            pinned = 0
        head, body = lines[:pinned], lines[pinned:]
        height = y1 - y0 - pinned
        v = self.view
        sel_line = next((i for i, ln in enumerate(body) if sel is not None and ln.item == sel), None)
        top = v.top
        if sel_line is not None:
            if sel_line < top:
                top = max(0, sel_line - 2)  # keep a little context (section header) above
            if sel_line >= top + height:
                top = sel_line - height + 1
        top = max(0, min(top, max(0, len(body) - height)))
        v.top = top
        for row, ln in enumerate(head):
            scr.put(y0 + row, 0, ln.text, ln.style)
        for row, ln in enumerate(body[top : top + height]):
            style = "sel" if (sel_line is not None and top + row == sel_line) else ln.style
            text = fit(ln.text, w) if style == "sel" else ln.text
            scr.put(y0 + pinned + row, 0, text, style)

    # Each _draw_* returns (lines, selected item index or None).

    def _live(self) -> Live | None:
        return self.live.get(self.target) if self.target else None

    def _status_line(self, live: Live | None) -> Line:
        if live is None:
            return Line("loading...", "dim")
        age = short_age(time.time() - live.fetched_at) if live.fetched_at else "never"
        if live.error:
            return Line(f"updated {age} ago | problem: {live.error}", "warn")
        return Line(f"updated {age} ago", "dim")

    def _draw_home(self, w: int) -> tuple[list[Line], int | None]:
        m = self.masters
        lines = [Line("Saved lists (data/masters)", "bold")]
        for name in ("routes", "stations", "vehicles", "config", "schedule_types", "service_types"):
            err = m.meta.get(name, {}).get("last_error")
            text = f"  {name:<15}{m.count(name):>6}   updated {age_text(m.age_seconds(name))}"
            lines.append(Line(text + (f"   last problem: {err}" if err else ""), "warn" if err else ""))
        lines.append(Line(""))
        if self.refreshing:
            lines.append(Line(self.refresh_note or "refreshing...", "cyan"))
        elif self.refresh_note:
            style = "warn" if self.refresh_note.startswith("problem") else "dim"
            lines.append(Line(self.refresh_note, style))
        if not m.count("routes"):
            lines.append(Line("No routes saved yet. Wait for the download to finish, or press f.", "warn"))
        lines += [Line(""), Line("r find a route    v find a bus    / find a stop    t endpoint status    ? help")]
        return lines, None

    def _draw_help(self, w: int) -> tuple[list[Line], int | None]:
        return [Line(t, "bold" if i == 0 else "") for i, t in enumerate(HELP)], None

    def _draw_search(self, w: int) -> tuple[list[Line], int | None]:
        kind = self.view.state["kind"]
        label = {"route": "route number or name", "bus": "bus plate", "stop": "stop name or code"}[kind]
        lines = [Line(f"{label}> {self.query}_", "cyan", pin=True)]
        if not self.query:
            lines.append(Line("Start typing. Examples: 71/1sh   ABAC-64   lal darwaja", "dim"))
        elif not self.results:
            have = {
                "route": self.masters.count("routes"),
                "bus": self.masters.count("vehicles"),
                "stop": self.masters.count("stations"),
            }[kind]
            lines.append(
                Line("Nothing matches." if have else "That saved list is empty; press Esc, then f on home.", "warn")
            )
        for i, row in enumerate(self.results):
            if kind == "route":
                text = f"{str(row.get('strRouteNo', '')):<16} {row.get('strFromStation', '')} -> {row.get('strToStation', '')}   (id {row.get('strRouteId')})"
            elif kind == "bus":
                text = f"{row.get('vehicleregno', '')}   (id {row.get('vehicleid')})"
            else:
                text = (
                    f"{row.get('displaysationname', '')}   code {row.get('stationCode', '')}   "
                    f"{row.get('lattitude', '')}, {row.get('longitude', '')}   (id {row.get('stationid')})"
                )
            lines.append(Line("  " + text, item=i))
        return lines, min(self.view.cursor, max(0, len(self.results) - 1)) if self.results else None

    def _draw_route(self, w: int) -> tuple[list[Line], int | None]:
        live = self._live()
        st = self.view.state
        lines = [
            Line(f"Route {st.get('title', '')}   (id {st['route_id']})", "bold", pin=True),
            self._status_line(live),
        ]
        lines[1].pin = True
        view = live.view if live else None
        if not isinstance(view, RouteLive):
            return lines, None
        i = 0
        for d in view.directions:
            lines.append(Line(""))
            lines.append(Line(f"{d.frm} -> {d.to}    {d.stop_count} stops, {len(d.buses)} buses", "cyan"))
            if d.buses:
                lines.append(Line("    Bus         Type     Trip   GPS age       Position              Head", "dim"))
            else:
                lines.append(Line("    no buses on this direction right now", "dim"))
            for b in d.buses:
                age = age_seconds(b.last_refresh)
                pos = f"{b.lat:.4f}, {b.lon:.4f}" if b.lat is not None and b.lon is not None else "-"
                head = f"{b.heading:.0f}" if b.heading is not None else "-"
                flag = " stale" if age is not None and age > GPS_STALE_S else ""
                lines.append(
                    Line(
                        f"    {fit(b.number, 11)} {fit(b.service, 8)} {fit(b.trip_start, 6)} {fit(short_age(age) + flag, 12)} {fit(pos, 21)} {head}",
                        gps_style(age),
                        i,
                    )
                )
                i += 1
        return lines, min(self.view.cursor, max(0, i - 1)) if i else None

    def _draw_bus(self, w: int) -> tuple[list[Line], int | None]:
        live = self._live()
        st = self.view.state
        lines = [Line(f"Bus {st['regno']}   (id {st['vehicle_id']})", "bold", pin=True), self._status_line(live)]
        lines[1].pin = True
        trip = live.view if live else None
        if not isinstance(trip, BusTrip):
            return lines, None
        age = age_seconds(trip.updated)
        lines.append(Line(f"{trip.service}   route {trip.route_no}   {trip.route_name}   {trip.trip_status}", pin=True))
        lines.append(
            Line(
                f"GPS {short_age(age)} ago   previous stop: {trip.prev_stop or '-'}   next stop: {trip.next_stop or '-'}",
                gps_style(age),
                pin=True,
            )
        )
        if trip.location:
            lines.append(Line(trip.location, "dim", pin=True))
        lines.append(Line("", pin=True))
        if not trip.has_trip:
            lines.append(Line("No active trip for this bus right now (the server says: no data found).", "warn"))
            return lines, None
        name_w = max(20, min(44, w - 62))
        lines.append(Line(f"      #  {fit('Stop', name_w)}  Sched   ETA     Actual  API status", "dim", pin=True))
        for i, s in enumerate(trip.stops):
            style = {"arrived": "ok", "Skipped": "dim"}.get(s.status, "")
            lines.append(
                Line(
                    f"    {i + 1:>3}  {fit(s.name, name_w)}  {fit(s.scheduled, 6)}  {fit(s.eta, 6)}  {fit(s.actual, 6)}  {s.status}",
                    style,
                    i,
                )
            )
        if not self.view.state.get("placed"):
            first_up = next((i for i, s in enumerate(trip.stops) if s.status == "upcoming"), 0)
            self.view.cursor = first_up
            self.view.top = max(0, first_up - 5)  # show a few stops before the next one
            self.view.state["placed"] = True
        return lines, min(self.view.cursor, len(trip.stops) - 1)

    def _draw_board(self, w: int) -> tuple[list[Line], int | None]:
        live = self._live()
        st = self.view.state
        lines = [
            Line(f"Stop {st.get('title', '')}   (station id {st['station_id']})", "bold", pin=True),
            self._status_line(live),
        ]
        lines[1].pin = True
        board = live.view if live else None
        if not isinstance(board, Board):
            return lines, None
        lines.append(Line(f"{len(board.rows)} buses listed by AMC, soonest first", "dim", pin=True))
        if not board.rows:
            lines.append(Line("Nothing is listed for this stop right now.", "warn"))
            return lines, None
        lines.append(Line("", pin=True))
        to_w = max(16, min(34, w - 50))
        lines.append(
            Line(f"    {fit('Route', 9)} {fit('Towards', to_w)} {fit('Bus', 11)} {fit('Type', 9)} ETA", "dim", pin=True)
        )
        for i, r in enumerate(board.rows):
            style = "ok" if r.minutes == 0 else ""
            lines.append(
                Line(
                    f"    {fit(r.route_no, 9)} {fit(r.towards, to_w)} {fit(r.bus, 11)} {fit(r.service, 9)} {r.estimate}",
                    style,
                    i,
                )
            )
        return lines, min(self.view.cursor, len(board.rows) - 1)

    def _draw_status(self, w: int) -> tuple[list[Line], int | None]:
        lines = [Line("Endpoint status" + ("   (running...)" if self.status_running else "   (done)"), "bold")]
        lines.append(Line("The three big lists are downloaded for this check, so they are saved too.", "dim"))
        lines.append(Line(""))
        for c in list(self.status_checks):
            style = {"OK": "ok", "NO DATA": "cyan", "WARN": "warn", "FAIL": "err"}[c.state]
            lines.append(Line(format_check(c), style))
        if not self.status_checks and not self.status_running:
            lines.append(Line("Press t to run the check.", "dim"))
        return lines, None


# --------------------------------------------------------------------------
# Running it
# --------------------------------------------------------------------------


def run(stdscr: Any, app: App) -> None:
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    stdscr.timeout(250)  # redraw 4 times a second, so ages tick even without keys
    scr = CursesScreen(stdscr)
    app.start_live_thread()
    while not app.quit:
        app.draw(scr)
        scr.refresh()
        app.on_key(stdscr.getch())


def main(argv: list[str] | None = None, *, client: AmtsClient | None = None, masters: Masters | None = None) -> int:
    parser = argparse.ArgumentParser(prog="amts", description="AMTS Ahmedabad live bus explorer")
    parser.add_argument(
        "command",
        nargs="?",
        choices=["refresh", "status"],
        help="refresh: download saved lists; status: check endpoints",
    )
    parser.add_argument("--no-refresh", action="store_true", help="do not download saved lists at start")
    parser.add_argument(
        "--max-age", type=float, default=6.0, help="hours before saved lists are downloaded again (0 = every start)"
    )
    parser.add_argument("--interval", type=float, default=15.0, help="seconds between live refreshes (minimum 10)")
    args = parser.parse_args(argv)

    own_client = client is None
    client = client or AmtsClient()
    masters = masters or Masters().load()
    try:
        if args.command == "refresh":
            results = masters.refresh_all(
                client,
                force=True,
                on_result=lambda r: print(f"{r.name:<16}{r.status:<10}{r.rows or '-':>6}  {r.message}"),
            )
            return 0 if all(r.status == "updated" for r in results) else 1
        if args.command == "status":
            checks = check_all(client, masters, on_check=lambda c: print(format_check(c), flush=True))
            return 1 if any(c.state == "FAIL" for c in checks) else 0

        app = App(client, masters, interval=args.interval, max_age_s=args.max_age * 3600)
        if not args.no_refresh:
            app.refresh_masters(force=False)
        os.environ.setdefault("ESCDELAY", "25")  # make Esc react at once
        curses.wrapper(run, app)
        return 0
    except KeyboardInterrupt:
        return 130
    finally:
        if own_client:
            client.close()
