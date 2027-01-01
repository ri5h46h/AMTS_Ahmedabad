"""Terminal explorer for AMTS buses (curses), in the style of delhi_bus_tui.py.

Screens (the mode name is shown in the top bar):

    home    saved lists and how old they are          keys: r v / f t ? q
    search  type to filter routes / buses / stops      Enter picks, Esc cancels
    route   live buses on a route, both directions     Enter opens a bus, m map, i check missing buses
    map     the route line with buses on it           arrows pan, +/- zoom, b next bus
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
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from amts import mapview
from amts.api import (
    IST,
    MAX_RETRIES,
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
from amts.collector import build_groups
from amts.fleet import Fleet, base_route_no, plate_key, record_live_route
from amts.fleetdata import FleetBus, PositionFeed
from amts.geo import ON_ROUTE_M, Leg
from amts.idle import MAX_CHECK, IdleResult, check_bus
from amts.masters import Masters, RefreshResult, Shapes, age_text
from amts.status import Check, check_all, format_check

# GPS age thresholds (provisional; the server gives no "stale" flag we trust).
GPS_FRESH_S = 120
GPS_STALE_S = 600

AUTO_IDLE_S = 20.0  # seconds between two automatic checks of missing buses (one bus per check)
FLEET_SORTS = ["newest GPS", "route", "bus"]
AUTO_STEPS = [10, 15, 20, 25, 30, 45, 60, 90, 120]


def dur_text(seconds: float) -> str:
    seconds = round(seconds)
    return f"{seconds} s" if seconds < 90 else f"{seconds / 60:.0f} min"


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
    "On a route:  m  map of the route line     i  check buses seen on this route before but missing now",
    "             a  automatic check of those buses on / off      [ ]  seconds between two checks",
    "F  fleet: every bus the collector saved today (latest fix), from data/positions. Needs amts collect running.",
    "             s sort   x hide old fixes   Enter open bus   f reread the file",
    "On a bus:    m  that bus on the map of its route (its trip route, else the last route it was seen on)",
    "             a bus with no trip is drawn where it is (or was last seen), with ! when far from the route line",
    "On the map:  arrows or h j k l  pan      + / -  zoom (stop names appear)      0  fit      b  next bus",
    "             c  centre on the bus        d  other direction",
    "",
    "What you are looking at",
    "  - Route: one call returns both directions. GPS age is time since the bus last sent a position.",
    "  - Progress and next stop are worked out by us from the GPS position and the route shape, because",
    "    the API's own next-stop fields are empty or late. 'ARRIVED' = within 150 m of the last stop.",
    "  - Route tracking lists only buses with an ACTIVE TRIP. A bus can drive the route with GPS on and no",
    "    trip, and then it is missing. The registry (data/fleet.db) remembers buses seen on each route;",
    "    'i' asks about the missing ones, one request each, and shows where they are. While a route is on",
    "    screen the program also checks them by itself, one bus every 20 s (a / [ ] change it); only checks",
    "    made with i are written to data/logs/idle_checks.csv. The collector (amts collect) saves every",
    "    position of such buses to the day's CSV; the explorer does not write position files.",
    "  - A bus with no trip: from two GPS fixes (a minute or more apart) we say moving or not moving. On the",
    "    route line and moving: we guess its direction from the movement. Near the first or last stop and not",
    "    moving, or GPS silent over 10 min: HALTED. [ASSUMED] means OUR guess of the route (the one where it",
    "    was last seen), never data from AMC; it is dropped as soon as the bus is listed with a trip again.",
    "    Press i again a few minutes later for a better guess (the first check has nothing to compare with).",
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


@dataclass
class RouteRow:
    """One selectable row of the route screen: a live bus, or a known bus that is missing."""

    kind: str  # "live" | "idle"
    regno: str
    vehicle_id: int | None
    bus: Any = None  # BusPing for live rows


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
        fleet: Fleet | None = None,
        shapes: Shapes | None = None,
        log_dir: Path | None = None,
        auto_idle_s: float = AUTO_IDLE_S,
        positions_dir: Path | None = None,
    ) -> None:
        self.client = client
        self.masters = masters
        self.fleet = fleet
        self.shapes = shapes
        self.log_path = (log_dir / "idle_checks.csv") if log_dir else None
        self.legs: dict[int, Leg] = {}
        self.leg_errors: dict[int, tuple[float, str]] = {}
        self.missing: dict[str, list[Any]] = {}  # base route number -> known buses not in live tracking
        self.idle: dict[str, dict[str, IdleResult]] = {}  # base route number -> plate key -> result
        self.idle_running = False
        self.idle_note = ""
        self._idle_lock = threading.Lock()  # one check at a time, by hand (i) or automatic
        self.auto_idle = auto_idle_s > 0  # check the missing buses of the route on screen by itself
        self.auto_gap = min(max(auto_idle_s, AUTO_STEPS[0]), AUTO_STEPS[-1]) if auto_idle_s > 0 else AUTO_IDLE_S
        self.auto_next = 0.0
        self.clock = lambda: datetime.now(IST)  # tests replace this
        self.feed = PositionFeed(positions_dir) if positions_dir else None  # the collector's saved positions
        self.feed_wake = threading.Event()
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
        if mode in ("route", "map"):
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
                self._after_route(view)
            elif kind == "bus":
                view = parse_bus_trip(self.client.vehicle_trip(target[1], target[2]).require_ok())
                if self.fleet and view.has_trip:
                    self.fleet.record([(view.route_no, view.number, target[1])], "bus")
                if self.fleet and view.updated and view.lat is not None and view.lon is not None:
                    self.fleet.record_fix(
                        view.number or target[2], view.updated.isoformat(timespec="seconds"), view.lat, view.lon
                    )
            else:
                view = parse_board(self.client.station_eta(target[1]).require_ok())
                if self.fleet:
                    self.fleet.record([(r.route_no, r.bus, None) for r in view.rows], "board")
            record = Live(view, time.time())
        except Exception as exc:  # the thread must survive anything the server sends
            with self.lock:
                old = self.live.get(target)
            text = str(exc) if isinstance(exc, ApiError) else f"unexpected answer: {exc!r}"
            record = Live(old.view if old else None, old.fetched_at if old else None, text)
        with self.lock:
            self.live[target] = record

    def _after_route(self, view: RouteLive) -> None:
        """Remember the buses seen, work out which known buses are missing, load route shapes."""
        try:
            if self.fleet and view.route_no:
                record_live_route(self.fleet, view)
                live_keys = {plate_key(b.number) for d in view.directions for b in d.buses}
                self.missing[base_route_no(view.route_no)] = [
                    s for s in self.fleet.buses_of(view.route_no) if plate_key(s.regno) not in live_keys
                ]
            self.ensure_legs(view)
        except Exception as exc:  # extras must never make the main fetch fail
            self.say(f"extra step failed: {exc!r}")

    def ensure_legs(self, view: RouteLive) -> None:
        if self.shapes is None or self.client is None:
            return
        for d in view.directions:
            rid = d.route_id
            if rid is None or not d.stops or rid in self.legs:
                continue
            failed = self.leg_errors.get(rid)
            if failed and time.time() - failed[0] < 300:
                continue  # do not ask again for 5 minutes
            try:
                self.legs[rid] = Leg.build(self.shapes.get(self.client, rid), d.stops)
                self.leg_errors.pop(rid, None)
            except Exception as exc:
                self.leg_errors[rid] = (time.time(), str(exc))

    def _legs_for(self, view: RouteLive) -> list[tuple[Any, Leg | None]]:
        return [(d, self.legs.get(d.route_id) if d.route_id is not None else None) for d in view.directions]

    def _check_one(self, sighting: Any, route_no: str, legs: list, log_path: Path | None) -> IdleResult:
        assert self.client is not None
        vid = sighting.vehicle_id or self._vehicle_id_for(sighting.regno)
        latest = self.fleet.routes_of(sighting.regno) if self.fleet else []
        result = check_bus(
            self.client, sighting.regno, vid, route_no, legs, log_path,
            fleet=self.fleet, last_route=latest[0].route_no if latest else None, now=self.clock(),
        )  # fmt: skip
        self.idle.setdefault(route_no, {})[plate_key(sighting.regno)] = result
        return result

    def start_idle_check(self) -> None:
        """Ask the per-bus endpoint about buses of this route that are not in live tracking (the key i, by hand)."""
        live = self._live()
        if self.idle_running or self.client is None or not live or not isinstance(live.view, RouteLive):
            return
        view = live.view
        route_no = base_route_no(view.route_no)
        missing = self.missing.get(route_no, [])
        if not missing:
            self.say("nothing to check: every bus seen on this route before is in the live list")
            return
        if not self._idle_lock.acquire(blocking=False):
            return  # an automatic check is running right now; it takes a few seconds
        todo = missing[:MAX_CHECK]
        legs = self._legs_for(view)
        self.idle_running = True

        def work() -> None:
            try:
                for n, sighting in enumerate(todo, 1):
                    self.idle_note = f"checking {n}/{len(todo)}: {sighting.regno}"
                    self._check_one(sighting, route_no, legs, self.log_path)  # a check by hand goes to idle_checks.csv
                self.idle_note = f"checked {len(todo)} buses just now"
            except Exception as exc:
                self.idle_note = f"check stopped: {exc!r}"
            finally:
                self.auto_next = time.time() + self.auto_gap
                self.idle_running = False
                self._idle_lock.release()

        threading.Thread(target=work, daemon=True).start()
        if len(missing) > len(todo):
            self.say(f"checking the first {len(todo)} of {len(missing)} missing buses")

    # ---- automatic checks of the missing buses ----

    def watch_list(self, route_no: str) -> list[Any]:
        """The buses the automatic check looks after: missing from the live list, most recently seen first, at most MAX_CHECK."""
        missing = sorted(self.missing.get(route_no, []), key=lambda s: s.last_seen, reverse=True)
        return missing[:MAX_CHECK]

    def auto_tick(self) -> bool:
        """Check ONE missing bus of the route on screen, if it is time. True if a request was made."""
        if not self.auto_idle or self.client is None or self.fleet is None or self.view.mode not in ("route", "map"):
            return False
        now = time.time()
        live = self._live()
        if now < self.auto_next or not live or not isinstance(live.view, RouteLive):
            return False
        route_no = base_route_no(live.view.route_no)
        watch = self.watch_list(route_no)
        if not watch:
            return False
        if not self._idle_lock.acquire(blocking=False):
            return False
        self.idle_running = True
        try:
            done = self.idle.get(route_no, {})
            # the bus that was checked longest ago (a bus never checked comes first)
            sighting = min(
                watch, key=lambda s: done[plate_key(s.regno)].checked_at if plate_key(s.regno) in done else 0.0
            )
            self.idle_note = f"auto: checking {sighting.regno}"
            result = self._check_one(
                sighting, route_no, self._legs_for(live.view), None
            )  # no CSV line for automatic checks
            self.idle_note = f"auto: checked {sighting.regno}" + (f" ({result.error})" if result.error else "")
            return True
        except Exception as exc:
            self.idle_note = f"auto check stopped: {exc!r}"
            return False
        finally:
            self.auto_next = time.time() + self.auto_gap
            self.idle_running = False
            self._idle_lock.release()

    def auto_loop(self) -> None:
        while not self.quit:
            try:
                self.auto_tick()
            except Exception:
                pass  # an extra must never break the screen
            time.sleep(1.0)

    def toggle_auto(self) -> None:
        self.auto_idle = not self.auto_idle
        self.auto_next = time.time() + (self.auto_gap if self.auto_idle else 0)
        self.say(
            "automatic check of missing buses: "
            + (f"on, one bus every {self.auto_gap:g} s" if self.auto_idle else "off")
        )

    def change_auto_gap(self, direction: int) -> None:
        i = min(range(len(AUTO_STEPS)), key=lambda j: abs(AUTO_STEPS[j] - self.auto_gap))
        self.auto_gap = float(AUTO_STEPS[min(max(i + direction, 0), len(AUTO_STEPS) - 1)])
        self.say(f"one missing bus is checked every {self.auto_gap:g} s")

    def auto_text(self, route_no: str) -> str:
        n = len(self.watch_list(route_no))
        if not self.auto_idle:
            return "auto-check OFF (a turns it on)"
        return f"auto-check ON: one bus every {self.auto_gap:g} s, all {n} take about {dur_text(n * self.auto_gap)}  (a on/off, [ ] seconds)"

    def _vehicle_id_for(self, regno: str) -> int | None:
        row = self.masters.find_vehicle(regno)
        return int(row["vehicleid"]) if row and row.get("vehicleid") is not None else None

    def live_loop(self) -> None:
        while not self.quit:
            self.wake.wait(timeout=self.interval)
            self.wake.clear()
            target = self.target
            if self.quit or target is None:
                continue
            self.fetch_live(target)

    def feed_loop(self) -> None:
        """Read the collector's file while the fleet screen is open. Reads only, never asks the server."""
        while not self.quit:
            self.feed_wake.wait(timeout=3.0)
            self.feed_wake.clear()
            if self.quit:
                return
            if self.feed is not None and self.view.mode == "fleet":
                self.feed.refresh(self.clock())

    def open_fleet(self) -> None:
        if self.feed is None:
            self.say("no data folder for the collector's positions")
            return
        if self.view.mode == "fleet":
            return
        self.go("fleet", sort=0, hide_stale=False)
        self.feed_wake.set()

    def fleet_buses(self) -> list[FleetBus]:
        """Buses for the fleet screen, in the order chosen with s (hide old fixes with x)."""
        if self.feed is None:
            return []
        st = self.view.state
        now = self.clock()
        buses = self.feed.snapshot()
        if st.get("hide_stale"):
            buses = [b for b in buses if b.age(now) <= GPS_STALE_S]
        sort = FLEET_SORTS[st.get("sort", 0) % len(FLEET_SORTS)]
        if sort == "newest GPS":
            buses.sort(key=lambda b: (-b.gps_time.timestamp(), b.regno))
        elif sort == "route":
            buses.sort(key=lambda b: (b.route or "~" + b.last_route, b.regno))
        else:
            buses.sort(key=lambda b: plate_key(b.regno))
        return buses

    def start_live_thread(self) -> None:
        threading.Thread(target=self.live_loop, daemon=True).start()
        threading.Thread(target=self.auto_loop, daemon=True).start()
        threading.Thread(target=self.feed_loop, daemon=True).start()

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
            return len(self.route_rows())
        if mode == "fleet":
            return len(self.fleet_buses())
        if mode == "bus":
            return len(live.view.stops) if live and isinstance(live.view, BusTrip) else 0
        if mode == "board":
            return len(live.view.rows) if live and isinstance(live.view, Board) else 0
        return 0

    def route_rows(self) -> list[RouteRow]:
        """Live buses (direction by direction), then known buses missing from the live list."""
        live = self.live.get(self.target) if self.target else None
        if not live or not isinstance(live.view, RouteLive):
            return []
        rows = [RouteRow("live", b.number, b.vehicle_id, b) for d in live.view.directions for b in d.buses]
        for s in self.missing.get(base_route_no(live.view.route_no), []):
            rows.append(RouteRow("idle", s.regno, s.vehicle_id or self._vehicle_id_for(s.regno)))
        return rows

    def on_key(self, k: int) -> None:
        if k in (-1, curses.KEY_RESIZE):
            return
        mode = self.view.mode
        if mode == "search":
            self._key_search(k)
            return
        if mode == "map" and self._key_map(k):
            return
        if mode == "fleet" and self._key_fleet(k):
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
        elif k == ord("F") and mode in ("home", "route", "bus", "board", "fleet"):
            self.open_fleet()
        elif k == ord("f"):
            if mode == "fleet":
                if self.feed is not None:
                    self.feed.refresh(self.clock(), force=True)
            elif mode == "home":
                self.refresh_masters(force=True)
            elif self.target:
                self.wake.set()
        elif k == ord("i") and mode == "route":
            self.start_idle_check()
        elif k == ord("a") and mode in ("route", "map"):
            self.toggle_auto()
        elif k in (ord("["), ord("]")) and mode in ("route", "map"):
            self.change_auto_gap(-1 if k == ord("[") else 1)
        elif k == ord("m") and mode == "route":
            self.open_map()
        elif k == ord("m") and mode == "bus":
            self.open_bus_map()
        elif k in ENTER_KEYS:
            self._enter()
        else:
            self._move(k)

    def open_map(self) -> None:
        live = self._live()
        if not live or not isinstance(live.view, RouteLive) or not live.view.directions:
            self.say("the route is not loaded yet")
            return
        rows = self.route_rows()
        dir_idx, sel, focus = 0, 0, None
        if rows and self.view.cursor < len(rows):
            row = rows[self.view.cursor]
            if row.kind == "live":
                for di, d in enumerate(live.view.directions):
                    for bi, b in enumerate(d.buses):
                        if b is row.bus:
                            dir_idx, sel = di, bi
            else:  # a bus seen on this route before: show where it is (or was last) on this route's line
                spot = self._bus_spot(row.regno, row.vehicle_id)
                if spot is None:
                    self.say(f"no position known for {row.regno} yet (press i to ask the server)")
                    return
                focus = {"regno": row.regno, "has_trip": False, "spot": spot, "why": "seen on this route before"}
        self.go("map", route_id=self.view.state["route_id"], title=self.view.state.get("title", ""),
                dir_idx=dir_idx, sel=sel, vp=None, focus=focus, pick_dir=focus is not None)  # fmt: skip

    # ---- one bus on the map of its route ----

    def _bus_spot(self, regno: str, vehicle_id: int | None) -> dict[str, Any] | None:
        """Where a bus is now or was last seen: {"lat", "lon", "when" (datetime or None), "source" (text)}. Newest wins."""
        key, found = plate_key(regno), []
        live = self.live.get(("bus", vehicle_id, regno))
        trip = live.view if live and isinstance(live.view, BusTrip) else None
        if trip and trip.lat is not None and trip.lon is not None:
            found.append({"lat": trip.lat, "lon": trip.lon, "when": trip.updated, "source": "the bus screen"})
        if self.feed is not None:
            try:
                self.feed.refresh(self.clock(), force=True)
            except Exception:  # extras never stop the screen
                pass
            fb = self.feed.buses.get(key)
            if fb is not None:
                found.append(
                    {"lat": fb.lat, "lon": fb.lon, "when": fb.gps_time, "source": "the collector's file today"}
                )
        for per_route in self.idle.values():
            r = per_route.get(key)
            if r is not None and r.lat is not None and r.lon is not None:
                when = self.clock() - timedelta(seconds=r.gps_age) if r.gps_age is not None else None
                found.append({"lat": r.lat, "lon": r.lon, "when": when, "source": "a check of this bus"})
        if self.fleet is not None:
            tf = self.fleet.last_trip(regno)
            if tf is not None:
                try:
                    when = datetime.fromisoformat(tf.gps_time)
                except ValueError:
                    when = None
                found.append({"lat": tf.lat, "lon": tf.lon, "when": when, "source": "the last time a route listed it"})
        if not found:
            return None
        oldest = datetime.min.replace(tzinfo=IST)
        return max(found, key=lambda f: f["when"] or oldest)

    def _bus_route(self, regno: str, trip: BusTrip | None) -> tuple[str, str]:
        """(route number, why we think so). The trip's own route when there is one, else the saved history."""
        if trip is not None and trip.has_trip and trip.route_no:
            return base_route_no(trip.route_no), "its active trip"
        if self.fleet is not None:
            tf = self.fleet.last_trip(regno)
            if tf is not None and tf.route_no:
                return base_route_no(
                    tf.route_no
                ), f"the last route that listed it with a trip ({tf.gps_time[:16].replace('T', ' ')})"
            seen = sorted(self.fleet.routes_of(regno), key=lambda x: x.last_seen, reverse=True)
            if seen:
                return seen[0].route_no, f"the route it was seen on last ({seen[0].last_seen[:16].replace('T', ' ')})"
        if self.feed is not None:
            fb = self.feed.buses.get(plate_key(regno))
            if fb is not None and (fb.route or fb.last_route):
                return base_route_no(fb.route or fb.last_route), "the collector's file today"
        return "", ""

    def open_bus_map(self) -> None:
        """m on a bus screen: the route line with its stops, and this bus where it is (or was last seen)."""
        st = self.view.state
        regno, vid = st["regno"], st["vehicle_id"]
        live = self._live()
        trip = live.view if live and isinstance(live.view, BusTrip) else None
        spot = self._bus_spot(regno, vid)
        if spot is None:
            self.say("no position is known for this bus yet")
            return
        base, why = self._bus_route(regno, trip)
        if not base:
            self.say("no route is known for this bus (never listed with a trip, never seen on a route)")
            return
        group = next((g for g in build_groups(self.masters.rows("routes")) if g.base == base), None)
        if group is None:
            self.say(f"route {base} is not in the saved route list")
            return
        focus = {"regno": regno, "has_trip": bool(trip and trip.has_trip), "spot": spot, "why": why}
        self.go(
            "map", route_id=group.route_id, title=group.route_no, dir_idx=0, sel=0, vp=None, focus=focus, pick_dir=True
        )

    def _key_map(self, k: int) -> bool:
        """Map keys. Returns True when the key was used here."""
        st = self.view.state
        vp = st.get("vp")
        live = self._live()
        if vp is None or not live or not isinstance(live.view, RouteLive):
            return False
        w, h = st.get("size", (80, 20))
        d = live.view.directions[st["dir_idx"] % len(live.view.directions)]
        leg = self.legs.get(d.route_id)
        dx, dy = max(2, w // 4), max(1, h // 4)
        moves = {curses.KEY_LEFT: (-dx, 0), ord("h"): (-dx, 0), curses.KEY_RIGHT: (dx, 0), ord("l"): (dx, 0),
                 curses.KEY_UP: (0, dy), ord("k"): (0, dy), curses.KEY_DOWN: (0, -dy), ord("j"): (0, -dy)}  # fmt: skip
        if k in moves:
            st["vp"] = mapview.pan(vp, *moves[k])
        elif k in (ord("+"), ord("=")):
            st["vp"] = mapview.zoom(vp, 1 / 1.5)
        elif k in (ord("-"), ord("_")):
            st["vp"] = mapview.zoom(vp, 1.5)
        elif k == ord("0"):
            st["vp"] = None  # refit on the next draw
        elif k in (ord("d"), 9):
            st["dir_idx"] = (st["dir_idx"] + 1) % len(live.view.directions)
            st["sel"], st["vp"] = 0, None
        elif k == ord("c") and st.get("focus_xy") and leg is not None and leg.ok:
            st["vp"] = mapview.centred_on(leg, *st["focus_xy"], vp)
        elif k in (ord("b"), ord("c")) and d.buses:
            if k == ord("b"):
                st["sel"] = (st["sel"] + 1) % len(d.buses)
            bus = d.buses[st["sel"] % len(d.buses)]
            if leg is not None and leg.ok and bus.lat is not None and bus.lon is not None:
                st["vp"] = mapview.centred_on(leg, bus.lat, bus.lon, vp)
        elif k == ord("i"):
            self.start_idle_check()
        else:
            return False
        return True

    def _key_fleet(self, k: int) -> bool:
        st = self.view.state
        if k == ord("s"):
            st["sort"] = (st.get("sort", 0) + 1) % len(FLEET_SORTS)
        elif k == ord("x"):
            st["hide_stale"] = not st.get("hide_stale")
            self.view.cursor = 0
        else:
            return False
        return True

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
        elif mode == "fleet":
            buses = self.fleet_buses()
            if buses:
                b = buses[min(v.cursor, len(buses) - 1)]
                self._open_bus(b.vehicle_id or self._vehicle_id_for(b.regno), b.regno)
        elif mode == "route":
            rows = self.route_rows()
            if rows:
                row = rows[min(v.cursor, len(rows) - 1)]
                self._open_bus(row.vehicle_id, row.regno)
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
        if self.view.mode == "map":
            self._header(scr, w)
            self._draw_map(scr, h, w)
            self._footer(scr, h, w)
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
            "map": "map",
            "fleet": "fleet (collector data)",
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
            "home": "r route  v bus  / stop  F fleet  f download lists  t status  ? help  q quit",
            "search": "type to filter  Up/Down choose  Enter open  Esc cancel",
            "route": "Up/Down choose  Enter open bus  m map  i check missing buses  f refresh  Esc back",
            "map": "arrows pan  +/- zoom  0 fit  b next bus  c centre  d direction  i check missing  Esc back",
            "fleet": "Up/Down choose  Enter open bus  s sort  x hide old fixes  f reread  Esc back",
            "bus": "Up/Down scroll  m map  f refresh  Esc back",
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
        lines += [
            Line(""),
            Line(
                "r find a route    v find a bus    / find a stop    F buses saved by the collector    t endpoint status    ? help"
            ),
        ]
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

    def _leg_for(self, d: Any) -> Leg | None:
        return self.legs.get(d.route_id) if d.route_id is not None else None

    def _progress_text(self, d: Any, b: Any) -> tuple[str, str]:
        """(percent column, next stop text) for one bus, worked out from GPS and the route shape."""
        leg = self._leg_for(d)
        if leg is None or b.lat is None or b.lon is None:
            return "-", ""
        p = leg.progress(b.lat, b.lon)
        if p is None:
            return "-", ""
        if p.state == "off route":
            return f"off {mapview.metres_label(p.off_m)}", ""
        if p.state == "arrived":
            return "ARRIVED", f"at {d.to}"
        if p.state == "at start":
            return "at start", f"next {p.next_stop}" if p.next_stop else ""
        nxt = f"next {p.next_stop} ({mapview.metres_label(p.to_next_m)})" if p.next_stop else ""
        return f"{p.pct:3.0f}%", nxt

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
            leg = self._leg_for(d)
            why = ""
            if d.route_id in self.leg_errors:
                why = f"   (no progress: {self.leg_errors[d.route_id][1]})"
            elif leg is not None and not leg.ok:
                why = f"   (no progress: {leg.note})"
            elif leg is None and d.stops:
                why = "   (route line loading...)"
            lines.append(Line(""))
            lines.append(Line(f"{d.frm} -> {d.to}    {d.stop_count} stops, {len(d.buses)} buses{why}", "cyan"))
            if d.buses:
                lines.append(Line("    Bus         Type    Trip   GPS age    Progress  Next stop", "dim"))
            else:
                lines.append(Line("    no buses on this direction right now", "dim"))
            for b in d.buses:
                age = age_seconds(b.last_refresh)
                pct, nxt = self._progress_text(d, b)
                flag = " stale" if age is not None and age > GPS_STALE_S else ""
                lines.append(
                    Line(
                        f"    {fit(b.number, 11)} {fit(b.service, 7)} {fit(b.trip_start, 6)} "
                        f"{fit(short_age(age) + flag, 10)} {fit(pct, 9)} {nxt}",
                        gps_style(age),
                        i,
                    )
                )
                i += 1
        route_no = base_route_no(view.route_no)
        missing = self.missing.get(route_no, [])
        if missing:
            lines.append(Line(""))
            lines.append(
                Line(
                    f"Seen on this route before, not in the live list now ({len(missing)})   "
                    f"press i to check them all now",
                    "cyan",
                )
            )
            lines.append(Line(f"    {self.auto_text(route_no)}", "dim"))
            if self.idle_running or self.idle_note:
                lines.append(Line(f"    {self.idle_note}", "warn" if self.idle_running else "dim"))
            results = self.idle.get(route_no, {})
            for s_ in missing:
                r = results.get(plate_key(s_.regno))
                lines.append(Line(f"    {fit(s_.regno, 11)} {self._idle_text(s_, r)}", "dim" if r is None else "", i))
                i += 1
                for extra in (self._idle_detail(r), self._last_trip_text(s_.regno, route_no)):
                    if extra:
                        lines.append(Line(f"                {extra}", "dim"))
        elif self.fleet is not None and self.fleet.error:
            lines.append(Line(""))
            lines.append(Line(f"bus registry problem: {self.fleet.error}", "warn"))
        return lines, min(self.view.cursor, max(0, i - 1)) if i else None

    def _idle_text(self, sighting: Any, r: IdleResult | None) -> str:
        if r is None:
            old = self.fleet.assumed_for(sighting.regno) if self.fleet else None
            last = sighting.last_seen[:16].replace("T", " ")
            text = f"last seen on this route {last}, {sighting.times_seen}x"
            if old:
                to = f" towards {old.to_name}" if old.to_name else ""
                text += f" | earlier guess (ASSUMED {old.assigned_at[11:16]}): {old.state}{to}"
            return text
        if r.error:
            return f"check failed: {r.error}"
        tag = "[ASSUMED] " if r.assumed else ""
        note = f"{r.note}: " if r.note else ""
        return f"GPS {short_age(r.gps_age)} ago | {note}{tag}{r.verdict}"

    @staticmethod
    def _idle_detail(r: IdleResult | None) -> str:
        """Second line under a checked bus: route ends it is at, and its address."""
        if r is None or r.error:
            return ""
        where = r.location[:70] if r.location else (f"{r.lat:.4f}, {r.lon:.4f}" if r.lat is not None else "")
        detail = r.assess.detail if r.assess else ""
        return " | ".join(x for x in (detail, where) if x)

    def _last_trip_text(self, regno: str, route_no: str) -> str:
        """Where the bus was the last time route tracking listed it (a fact, not a guess)."""
        lt = self.fleet.last_trip(regno) if self.fleet else None
        if lt is None:
            return ""
        when = lt.gps_time[11:16]
        leg = self.legs.get(lt.route_id) if lt.route_id is not None else None
        p = leg.progress(lt.lat, lt.lon) if leg else None
        if p is not None and lt.route_no == route_no:
            what = {"arrived": f"arrived at {lt.to_name}", "at start": "at the start", "off route": "off route"}.get(
                p.state, f"{p.pct:.0f}% of the way to {lt.to_name}"
            )
            return f"last listed with a trip at {when}: {what}"
        return f"last listed with a trip at {when} on {lt.route_no}"

    def _feed_status(self, now: datetime) -> tuple[str, str]:
        """(text, style) saying where the data comes from and how fresh the file is."""
        f = self.feed
        if f is None:
            return "no data folder", "warn"
        if f.error:
            return f"{f.path.name if f.path else ''}: {f.error}", "warn"
        if f.mtime == 0.0:
            return f"no file for today yet ({f.path}). Run: uv run amts collect", "warn"
        age = f.file_age_s() or 0.0
        text = f"{f.path.name if f.path else ''}: {len(f.buses)} buses, {f.rows_read} rows read, file written {short_age(age)} ago"
        if f.collector_seems_stopped():
            return text + "  (the collector seems to be stopped, so this is old)", "warn"
        return text, "dim"

    def _draw_fleet(self, w: int) -> tuple[list[Line], int | None]:
        st = self.view.state
        now = self.clock()
        buses = self.fleet_buses()
        text, style = self._feed_status(now)
        sort = FLEET_SORTS[st.get("sort", 0) % len(FLEET_SORTS)]
        on_trip = sum(1 for b in buses if b.has_trip)
        lines = [
            Line(
                "Buses saved by the collector today (the explorer asks the server for nothing here)", "bold", pin=True
            ),
            Line(text, style, pin=True),
            Line(
                f"{len(buses)} shown, {on_trip} with a trip, {len(buses) - on_trip} without   sorted by {sort}"
                + ("   old fixes hidden" if st.get("hide_stale") else ""),
                "dim",
                pin=True,
            ),
            Line(f"{'bus':<11}{'route':<9}{'to':<22}{'GPS age':>8}  {'trip':<5}{'source':<8}flag", "cyan", pin=True),
        ]
        if not buses:
            lines.append(
                Line(
                    "Nothing to show yet. Start the collector in another terminal: uv run amts collect --only 71/1sh",
                    "dim",
                )
            )
            return lines, None
        for n, b in enumerate(buses):
            age = b.age(now)
            row = (
                f"{b.regno:<11}{(b.route or '-'):<9}{b.to[:20]:<22}{short_age(age):>8}  "
                f"{('yes' if b.has_trip else 'no'):<5}{b.source:<8}{b.flag}"
            )
            lines.append(Line(row, gps_style(age), item=n))
        return lines, min(self.view.cursor, len(buses) - 1)

    def _pick_direction(self, view: RouteLive, focus: dict[str, Any]) -> bool:
        """Choose the direction for a focused bus: the one that lists it now, else the one whose line it is nearest to.
        Returns False while a route line is still loading (try again at the next draw)."""
        key = plate_key(focus["regno"])
        spot = focus["spot"]
        best: tuple[float, int] | None = None
        ready = True
        for i, d in enumerate(view.directions):
            if any(plate_key(b.number) == key for b in d.buses):
                best = (-1.0, i)
                break
            leg = self._leg_for(d)
            if leg is None or not leg.ok:
                if d.route_id is not None and d.route_id not in self.leg_errors and self.shapes is not None:
                    ready = False
                continue
            p = leg.progress(spot["lat"], spot["lon"])
            score = p.off_m if p is not None else 1e12
            if best is None or score < best[0]:
                best = (score, i)
        st = self.view.state
        if best is not None and best[1] != st["dir_idx"]:
            st["dir_idx"], st["vp"], st["sel"] = best[1], None, 0
        return ready

    def _draw_map(self, scr: Any, h: int, w: int) -> None:
        st = self.view.state
        live = self._live()
        view = live.view if live else None
        top, bottom = 1, h - 1  # header row 0, footer row h-1
        if not isinstance(view, RouteLive) or not view.directions:
            scr.put(top + 1, 1, "loading...", "dim")
            return
        focus = st.get("focus")
        if focus and st.get("pick_dir") and self._pick_direction(view, focus):
            st["pick_dir"] = False
        d = view.directions[st["dir_idx"] % len(view.directions)]
        leg = self._leg_for(d)
        title = f"Map {st.get('title', '')}   {d.frm} -> {d.to}   (d = other direction)"
        scr.put(top, 0, fit(title, w), "bold")
        if leg is None or not leg.ok:
            reason = (
                leg.note
                if leg is not None
                else (
                    self.leg_errors[d.route_id][1] if d.route_id in self.leg_errors else "route line is still loading"
                )
            )
            scr.put(top + 2, 1, fit(f"no map for this direction: {reason}", w - 2), "warn")
            return
        info_rows = 3
        mh = bottom - (top + 1) - info_rows
        if mh < 4 or w < 30:
            scr.put(top + 2, 1, "terminal too small for the map", "warn")
            return
        st["size"] = (w, mh)
        spot = focus["spot"] if focus else None
        if st.get("vp") is None:
            st["vp"] = mapview.fit(leg, w, mh, [(spot["lat"], spot["lon"])] if spot else None)
        vp = st["vp"]
        fkey = plate_key(focus["regno"]) if focus else None
        if fkey and not st.get("focus_done"):  # a bus listed with a trip: start with it selected
            idx = next((n for n, b in enumerate(d.buses) if plate_key(b.number) == fkey), None)
            if idx is not None:
                st["sel"] = idx
            st["focus_done"] = True
        sel = st["sel"] % len(d.buses) if d.buses else 0
        buses = []
        for n, b in enumerate(d.buses):
            if b.lat is None or b.lon is None:
                continue
            age = age_seconds(b.last_refresh)
            buses.append(
                mapview.MapBus(mapview.short_label(b.number), b.lat, b.lon, b.heading, gps_style(age), n == sel)
            )
        route_no = base_route_no(view.route_no)
        for s_ in self.missing.get(route_no, []):
            if plate_key(s_.regno) == fkey:
                continue  # drawn below as the chosen bus
            r = self.idle.get(route_no, {}).get(plate_key(s_.regno))
            if r and r.lat is not None and r.lon is not None:
                away = r.assess is not None and not r.assess.on_line
                if r.assess is not None and r.assess.on_line:
                    if r.direction is not None:
                        show = r.direction is d  # we think we know its direction
                    else:
                        p = leg.progress(r.lat, r.lon)
                        show = p is not None and p.off_m <= ON_ROUTE_M  # halted at a route end: shown on both
                else:
                    show = True  # away from the line (or not judged): still shown, with a "!"
                if show:
                    halted = r.state in ("halted", "stopped", "gps silent")
                    buses.append(
                        mapview.MapBus(
                            mapview.short_label(s_.regno),
                            r.lat,
                            r.lon,
                            None if halted else r.heading,
                            "dim",
                            idle=True,
                            halted=halted,
                            away=away,
                        )
                    )
        # the bus the person came for, when the route's own list does not have it
        extra = None
        if focus and not any(plate_key(b.number) == fkey for b in d.buses):
            p = leg.progress(spot["lat"], spot["lon"])
            age = (self.clock() - spot["when"]).total_seconds() if spot["when"] else None
            away = p is None or p.off_m > ON_ROUTE_M
            buses.append(
                mapview.MapBus(
                    mapview.short_label(focus["regno"]), spot["lat"], spot["lon"], None,
                    gps_style(age) or "dim", True, idle=not focus["has_trip"], away=away,
                )
            )  # fmt: skip
            extra = (p, age, spot)
            st["focus_xy"] = (spot["lat"], spot["lon"])
        else:
            st["focus_xy"] = None
        stop_hl = None
        if d.buses and extra is None:
            p = self._bus_progress(d, d.buses[sel])
            stop_hl = p.next_stop if p else None
        elif extra is not None and extra[0] is not None:
            stop_hl = extra[0].next_stop
        canvas = mapview.render(w, mh, vp, leg, buses, highlight_stop=stop_hl)
        mapview.draw(scr, top + 1, canvas)
        y = top + 1 + mh
        if extra is not None:
            p, age, sp = extra
            if p is None:
                where = "not placed on this direction's line"
            elif p.off_m > ON_ROUTE_M:
                where = f"{mapview.metres_label(p.off_m)} away from the route line (nearest point {p.pct:.0f}% of the way to {d.to})"
            elif p.state == "en route":
                where = f"on the route line, {p.pct:.0f}% of the way to {d.to}; next stop {p.next_stop or '-'}"
            else:
                where = f"{p.state}; next stop {p.next_stop or '-'}"
            trip_text = "has a trip" if focus["has_trip"] else "no active trip"
            scr.put(y, 0, fit(f"{focus['regno']}   {trip_text}   position from {sp['source']}, {short_age(age)} ago", w),
                    gps_style(age) or "bold")  # fmt: skip
            scr.put(y + 1, 0, fit(where, w), "")
            extra_note = f"route chosen from: {focus['why']}.   ? = no trip, ! = away from the route line"
        elif d.buses:
            b = d.buses[sel]
            p = self._bus_progress(d, b)
            age = age_seconds(b.last_refresh)
            if p is not None:
                head = f"{b.number}  {p.state if p.state != 'en route' else f'{p.pct:.0f}% of the way'}"
                tail = f"next stop: {p.next_stop or '-'} ({mapview.metres_label(p.to_next_m)})   after: {p.prev_stop or '-'}"
            else:
                head, tail = b.number, "no progress for this bus"
            scr.put(
                y,
                0,
                fit(f"{head}   GPS {short_age(age)} ago   heading {b.heading if b.heading is not None else '-'}", w),
                gps_style(age) or "bold",
            )
            scr.put(y + 1, 0, fit(tail, w), "")
        else:
            scr.put(y, 0, "no buses on this direction right now", "dim")
        note = (
            f"{len(d.buses)} buses | arrow = heading | 66? = no trip (guess) | (66) = halted (guess) | ! = away from the line "
            "| + for stop names"
        )
        if extra is not None:
            note = extra_note
        scr.put(y + 2, 0, fit(note, w), "dim")

    def _bus_progress(self, d: Any, b: Any) -> Any:
        leg = self._leg_for(d)
        if leg is None or b.lat is None or b.lon is None:
            return None
        return leg.progress(b.lat, b.lon)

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
            lines += self._bus_history(st["regno"])
            lines.append(Line("m  show this bus on the map of its last route (or where it is now)", "dim"))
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

    def _bus_history(self, regno: str) -> list[Line]:
        """What is saved about a bus: where it was listed, its last trip position, our guess, the collector's last fix."""
        lines = [Line(""), Line("Saved about this bus", "bold")]
        n0 = len(lines)
        stamp = lambda iso: iso[:16].replace("T", " ")  # noqa: E731
        if self.fleet is not None:
            for x in sorted(self.fleet.routes_of(regno), key=lambda x: x.last_seen, reverse=True)[:4]:
                lines.append(
                    Line(
                        f"  seen on route {x.route_no}: last {stamp(x.last_seen)}, {x.times_seen} times, first {stamp(x.first_seen)}"
                    )
                )
            tf = self.fleet.last_trip(regno)
            if tf is not None:
                lines.append(
                    Line(
                        f"  last listed with a trip: route {tf.route_no} to {tf.to_name or '?'} at {stamp(tf.gps_time)}, position {tf.lat:.5f}, {tf.lon:.5f}"
                    )
                )
            a = self.fleet.assumed_for(regno)
            if a is not None:
                to = f" towards {a.to_name}" if a.to_name else ""
                lines.append(
                    Line(
                        f"  OUR GUESS (not AMC data): route {a.route_no}{to}, {a.state}, made {stamp(a.assigned_at)}",
                        "warn",
                    )
                )
        if self.feed is not None:
            fb = self.feed.buses.get(plate_key(regno))
            if fb is not None:
                age = fb.age(self.clock())
                trip = f"trip on route {fb.route}" if fb.has_trip else f"no trip (last route {fb.last_route or '?'})"
                lines.append(
                    Line(
                        f"  collector file today: {trip}, GPS {short_age(age)} ago at {fb.lat:.5f}, {fb.lon:.5f}",
                        gps_style(age),
                    )
                )
        if len(lines) == n0:
            lines.append(
                Line(
                    "  nothing saved yet (the collector and the route screens fill this in as they see the bus)", "dim"
                )
            )
        return lines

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


def _print_fleet(fleet: Fleet, route: str | None, csv_path: str | None) -> int:
    if csv_path:
        n = fleet.export_csv(Path(csv_path))
        print(f"wrote {n} rows to {csv_path}")
        return 0
    rows = fleet.buses_of(route) if route else fleet.all()
    if fleet.error:
        print(f"could not read the bus registry: {fleet.error}")
        return 1
    if not rows:
        print("nothing recorded yet: open a route in the screen first")
        return 0
    by_route: dict[str, list[Any]] = {}
    for r in rows:
        by_route.setdefault(r.route_no, []).append(r)
    for route_no, items in by_route.items():
        print(f"{route_no}  ({len(items)} buses)")
        for r in items:
            others = [x.route_no for x in fleet.routes_of(r.regno) if x.route_no != route_no]
            more = f"   also seen on: {', '.join(others)}" if others else ""
            print(f"    {r.regno:<12} first {r.first_seen[:16]}  last {r.last_seen[:16]}  {r.times_seen}x{more}")
            guess = fleet.assumed_for(r.regno)
            if guess and guess.route_no == route_no:
                to = f" towards {guess.to_name}" if guess.to_name else ""
                print(f"        ASSUMED (our guess, {guess.assigned_at[:16]}): {guess.state}{to}")
    return 0


def main(argv: list[str] | None = None, *, client: AmtsClient | None = None, masters: Masters | None = None) -> int:
    parser = argparse.ArgumentParser(prog="amts", description="AMTS Ahmedabad live bus explorer")
    parser.add_argument(
        "command",
        nargs="?",
        choices=["refresh", "status", "fleet", "collect", "web", "user", "limits"],
        help="refresh: download saved lists; status: check endpoints; fleet: print the buses seen on each route; "
        "collect: visit every route and save positions (see amts collect --help); "
        "web: the web dashboard and API (see amts web --help); "
        "user: accounts for the dashboard login (amts user add NAME / list / passwd / role / disable / enable / "
        "signout / remove / unlock); limits: list the request limits of the dashboard",
    )
    parser.add_argument(
        "rest", nargs="*", help="with 'user': the action and the account name, for example: add rishabh"
    )
    parser.add_argument("--role", choices=["admin", "viewer"], help="with 'user add': the role (default viewer)")
    parser.add_argument(
        "--require-login",
        action="store_true",
        help="with 'web': ask for a sign-in even when no account exists yet (then nobody gets in until one is made)",
    )
    parser.add_argument("--host", default="127.0.0.1", help="with 'web': address to listen on (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8000, help="with 'web': port (default 8000)")
    parser.add_argument(
        "--reload", action="store_true", help="with 'web': restart when a source file changes (for development)"
    )
    parser.add_argument("--plain", action="store_true", help="with 'collect': text lines instead of the screen")
    parser.add_argument(
        "--once",
        action="store_true",
        help="with 'collect': ask about every route once, then exit (buses without a trip only with --idle-max)",
    )
    parser.add_argument("--limit", type=int, default=0, help="with 'collect': only the first N routes (a trial run)")
    parser.add_argument(
        "--only", help="with 'collect': only these route numbers, comma separated, for example 71/1sh,101sh"
    )
    parser.add_argument(
        "--gap", type=float, default=4.0, help="with 'collect': seconds to wait after each request (min 2)"
    )
    parser.add_argument(
        "--every",
        type=float,
        default=0.0,
        help="with 'collect': seconds before a route that has buses is asked again "
        "(default 60 with --only, else 180; minimum 10)",
    )
    parser.add_argument(
        "--no-idle", action="store_true", help="with 'collect': do not ask about buses that have no trip"
    )
    parser.add_argument(
        "--idle-max",
        type=int,
        default=None,
        help="with 'collect': most buses without a trip to look after (the most recently listed ones; default 60). "
        "With --once the buses are only asked when this is given",
    )
    parser.add_argument("--csv", metavar="FILE", help="with 'fleet': write the list to this CSV file")
    parser.add_argument("--route", help="with 'fleet': only this route number, for example 71/1sh")
    parser.add_argument(
        "--no-refresh", action="store_true", help="do not download saved lists at start (also with 'web')"
    )
    parser.add_argument(
        "--max-age", type=float, default=6.0, help="hours before saved lists are downloaded again (0 = every start)"
    )
    parser.add_argument("--interval", type=float, default=15.0, help="seconds between live refreshes (minimum 10)")
    parser.add_argument(
        "--auto-idle",
        type=float,
        default=AUTO_IDLE_S,
        metavar="SECONDS",
        help="seconds between two automatic checks of buses that are missing from the route on screen "
        "(10 to 120, default 20; 0 = off). Press a on a route to switch, [ ] to change",
    )
    args = parser.parse_args(argv)

    if args.command == "web":
        from amts.web.run import run_web

        return run_web(args)
    if args.command == "user":
        from amts.web.users_cli import run_user

        return run_user(args.rest, args.role)
    if args.command == "limits":
        from amts.web.users_cli import run_limits

        return run_limits()

    own_client = client is None
    # The collector backs off by itself, so its client must not retry on top of that (3 requests per failure).
    client = client or AmtsClient(max_retries=0 if args.command == "collect" else MAX_RETRIES)
    masters = masters or Masters().load()
    try:
        if args.command == "refresh":
            results = masters.refresh_all(
                client,
                force=True,
                on_result=lambda r: print(f"{r.name:<16}{r.status:<10}{r.rows or '-':>6}  {r.message}"),
            )
            return 0 if all(r.status == "updated" for r in results) else 1
        if args.command == "collect":
            from amts.collect_ui import run_collect

            return run_collect(client, masters, args)
        if args.command == "fleet":
            return _print_fleet(Fleet(masters.root.parent / "fleet.db"), args.route, args.csv)
        if args.command == "status":
            checks = check_all(client, masters, on_check=lambda c: print(format_check(c), flush=True))
            return 1 if any(c.state == "FAIL" for c in checks) else 0

        root = masters.root.parent  # the data directory
        app = App(
            client,
            masters,
            interval=args.interval,
            max_age_s=args.max_age * 3600,
            fleet=Fleet(root / "fleet.db"),
            shapes=Shapes(root),
            log_dir=root / "logs",
            auto_idle_s=args.auto_idle,
            positions_dir=root / "positions",
        )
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
