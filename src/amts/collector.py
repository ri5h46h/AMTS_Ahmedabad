"""The collector: visit every route one by one, keep a picture of all running buses, save positions to CSV.

No screen code here, so the explorer and the collector screen can both use it.

How it works
  * Route list -> groups. Routes come in variants ("71/1sh-D", "71/1sh-D-GV", "71/1sh-U", "71/1sh-U-VG").
    We ask about ONE route per group (the plain -D, else the plain -U, else any variant), because one
    answer lists the buses of both directions. Whether it also lists buses on the short variants is still
    being checked on the real server.
  * One request at a time, with a pause (gap) after each one. Which route is next: the one that has been
    due the longest. A route that has buses is visited every ACTIVE_S; a route with none is visited less
    and less often (5, 10, 20 minutes), so empty routes cost little.
  * Failures: back off for that route (1, 2, 4 ... 15 min). After BREAKER_AFTER failures in a row the whole
    collector rests (5 min, then longer). If the server answers 401, 403 or 429 the collector STOPS and
    waits for a person to resume it. It never tries another way in.
  * Every new GPS fix of every bus goes into data/positions/<date>.csv (Indian date). Same fix twice is
    saved once. data/health/<date>.csv has one line per request.
  * Buses seen are also written to the registry (fleet.db), so it fills up for all routes by itself.

Nothing here talks to the server except AmtsClient.route_tracking, one call per request.
"""

from __future__ import annotations

import csv
import os
import re
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from amts.api import IST, AmtsClient, ApiError, RouteLive, age_seconds, parse_route_live
from amts.fleet import Fleet, base_route_no, plate_key, record_live_route
from amts.geo import distance_m

# ---- settings (all provisional; the server's own limits are not known) ----
DEFAULT_GAP_S = 4.0  # pause after each request, before the next one starts
MIN_GAP_S, MAX_GAP_S = 2.0, 120.0
ACTIVE_S = 180.0  # visit a route that has buses this often (if the queue can keep up)
MIN_ACTIVE_S = 10.0
QUIET_START_S, QUIET_MAX_S = 300.0, 1200.0  # a route with no buses: 5, 10, 20 min
FAIL_START_S, FAIL_MAX_S = 60.0, 900.0  # one route failing: 1, 2, 4 ... 15 min
BREAKER_AFTER = 5  # failures in a row, over all routes
BREAKER_START_S, BREAKER_MAX_S = 300.0, 1800.0
STOP_STATUSES = {401, 403, 429}  # the server said no: stop and wait for a person
FRESH_S, STALE_S = 120, 600  # GPS age for "fresh" and "stale" (same as the explorer)
JUMP_KMH, JUMP_MIN_M = 100.0, 200.0  # a fix this far / this fast from the last one is flagged, not dropped
BBOX = (22.5, 23.8, 72.0, 73.2)  # lat min, lat max, lon min, lon max: only removes 0,0 and far-off positions

POSITION_COLUMNS = [
    "fetched_at", "gps_time", "regno", "vehicle_id", "route", "route_id", "from", "to", "trip_start", "service",
    "lat", "lon", "heading", "age_s", "dt_s", "moved_m", "speed_calc_kmh", "flag",
]  # fmt: skip
HEALTH_COLUMNS = [
    "fetched_at", "route", "route_id", "route_no", "result", "seconds", "bytes", "buses", "saved", "duplicate",
    "stale", "bad_position", "outside_area", "gps_jump", "next_in_s", "error",
]  # fmt: skip


# --------------------------------------------------------------------------
# Route groups
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RouteGroup:
    base: str  # "71/1sh"
    route_id: int  # the route we ask about
    route_no: str  # its name, for example "71/1sh-D"
    variants: int  # how many route records share this base


def natural_key(text: str) -> list[Any]:
    return [(0, int(p)) if p.isdigit() else (1, p.lower()) for p in re.split(r"(\d+)", text) if p]


def build_groups(rows: list[dict[str, Any]]) -> list[RouteGroup]:
    """One group per base route number, in natural order. Rows without a usable ID are skipped."""
    by_base: dict[str, list[tuple[str, int]]] = {}
    for r in rows:
        no = str(r.get("strRouteNo") or "").strip()
        try:
            rid = int(r.get("strRouteId"))
        except (TypeError, ValueError):
            continue
        if no:
            by_base.setdefault(base_route_no(no), []).append((no, rid))
    groups = []
    for base in sorted(by_base, key=natural_key):
        items = sorted(by_base[base], key=lambda t: natural_key(t[0]))
        plain = {no.upper(): (no, rid) for no, rid in items}
        pick = plain.get(f"{base}-D".upper()) or plain.get(f"{base}-U".upper()) or items[0]
        groups.append(RouteGroup(base, pick[1], pick[0], len(items)))
    return groups


def order_groups(groups: list[RouteGroup], fleet: Fleet | None, now: float) -> list[RouteGroup]:
    """Routes where buses were seen in the last 36 hours go first, so the first pass finds the live ones sooner."""
    if fleet is None:
        return groups
    since = datetime.fromtimestamp(now - 36 * 3600, IST).isoformat(timespec="seconds")
    recent = fleet.recent_routes(since)
    return sorted(groups, key=lambda g: g.base not in recent)  # stable: keeps natural order inside each half


# --------------------------------------------------------------------------
# State
# --------------------------------------------------------------------------


@dataclass(slots=True)
class LiveBus:
    regno: str
    vehicle_id: int | None
    route: str
    route_id: int | None
    frm: str
    to: str
    lat: float | None
    lon: float | None
    heading: float | None
    gps_time: datetime | None
    trip_start: str
    service: str


@dataclass(slots=True)
class RouteState:
    group: RouteGroup
    next_due: float
    interval: float = 0.0
    quiet_s: float = 0.0
    last_fetch: float | None = None
    last_seconds: float | None = None
    last_bytes: int | None = None
    buses: list[LiveBus] = field(default_factory=list)
    attempts: int = 0
    failures: int = 0  # in a row
    last_error: str = ""
    manual: bool = False


@dataclass(slots=True)
class Totals:
    ok: int = 0
    failed: int = 0
    seconds: float = 0.0  # sum of the request times
    saved: int = 0
    duplicate: int = 0
    stale: int = 0
    bad_position: int = 0
    outside_area: int = 0
    gps_jump: int = 0


@dataclass(slots=True)
class Stats:
    """A copy of everything a screen needs, taken under the lock."""

    now: float
    started: float
    paused: bool
    stop_reason: str
    breaker_until: float
    current: str
    current_since: float
    gap_s: float
    active_s: float
    routes: list[RouteState]
    totals: Totals
    bytes_in: int
    requests_sent: int
    recent_requests: int  # in the last 5 minutes
    rows_today: int
    file_bytes: int
    buses_seen: int
    events: list[tuple[float, str]]
    files: str


def ist_day(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, IST).strftime("%Y-%m-%d")


# --------------------------------------------------------------------------
# CSV files
# --------------------------------------------------------------------------


class DayFiles:
    """data/positions/<date>.csv and data/health/<date>.csv, one file per Indian day.

    A file with other columns (an older version) is renamed to <name>_old.csv, never mixed or deleted.
    """

    def __init__(self, root: Path) -> None:
        self.root = root

    def path(self, kind: str, day: str) -> Path:
        return self.root / kind / f"{day}.csv"

    def _ready(self, path: Path, columns: list[str]) -> bool:
        """True if the file is new (needs a header)."""
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > 0:
            with path.open(encoding="utf-8", newline="") as f:
                first = f.readline().strip()
            if first == ",".join(columns):
                return False
            old, n = path.with_name(path.stem + "_old.csv"), 1
            while old.exists():
                n += 1
                old = path.with_name(f"{path.stem}_old{n}.csv")
            path.rename(old)
        return True

    def append(self, kind: str, day: str, columns: list[str], rows: list[list[Any]]) -> None:
        if not rows:
            return
        path = self.path(kind, day)
        new = self._ready(path, columns)
        with path.open("a", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            if new:
                w.writerow(columns)
            w.writerows(rows)

    def size(self, kind: str, day: str) -> int:
        try:
            return self.path(kind, day).stat().st_size
        except OSError:
            return 0

    def last_fixes(self, day: str) -> tuple[dict[str, tuple[datetime, float, float]], int]:
        """Last saved fix per bus from today's file (so a restart does not save the same fix twice), and the row count."""
        path = self.path("positions", day)
        last: dict[str, tuple[datetime, float, float]] = {}
        count = 0
        try:
            with path.open(encoding="utf-8", newline="") as f:
                for row in csv.DictReader(f):
                    count += 1
                    try:
                        last[plate_key(row["regno"])] = (
                            datetime.fromisoformat(row["gps_time"]),
                            float(row["lat"]),
                            float(row["lon"]),
                        )
                    except (KeyError, ValueError):
                        continue
        except OSError:
            pass
        return last, count


# --------------------------------------------------------------------------
# One collector at a time
# --------------------------------------------------------------------------


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def acquire_lock(root: Path) -> str | None:
    """Create data/.collector.lock. Returns an error text if another collector is running, else None."""
    path = root / ".collector.lock"
    root.mkdir(parents=True, exist_ok=True)
    try:
        other = int(path.read_text().strip())
    except (OSError, ValueError):
        other = 0
    if other and other != os.getpid() and _pid_alive(other):
        return f"another collector is already running (process {other}); two collectors would double the load on the server"
    path.write_text(str(os.getpid()))
    return None


def release_lock(root: Path) -> None:
    path = root / ".collector.lock"
    try:
        if path.read_text().strip() == str(os.getpid()):
            path.unlink()
    except OSError:
        pass


# --------------------------------------------------------------------------
# The collector
# --------------------------------------------------------------------------


class Collector:
    def __init__(
        self,
        client: AmtsClient,
        groups: list[RouteGroup],
        root: Path,
        *,
        fleet: Fleet | None = None,
        gap_s: float = DEFAULT_GAP_S,
        active_s: float = ACTIVE_S,
        clock: Callable[[], float] = time.time,
        on_event: Callable[[str], None] | None = None,
    ) -> None:
        self.client = client
        self.root = root
        self.fleet = fleet
        self.clock = clock
        self.on_event = on_event
        self.files = DayFiles(root)
        self.gap_s = min(max(gap_s, MIN_GAP_S), MAX_GAP_S)
        self.active_s = max(active_s, MIN_ACTIVE_S)  # how often a route that has buses is asked again
        self.lock = threading.RLock()
        self.started = clock()
        self.routes: dict[str, RouteState] = {
            g.base: RouteState(g, next_due=self.started + i * 1e-6) for i, g in enumerate(groups)
        }
        self.totals = Totals()
        self.paused = False
        self.stop_reason = ""
        self.breaker_until = 0.0
        self.breaker_s = BREAKER_START_S
        self.consecutive_failures = 0
        self.next_request_at = 0.0
        self.current = ""
        self.current_since = 0.0
        self.events: deque[tuple[float, str]] = deque(maxlen=200)
        self.request_times: deque[float] = deque(maxlen=2000)
        self.buses_seen: set[str] = set()
        self.last_saved, self.rows_today_base = self.files.last_fixes(ist_day(self.started))
        self.session_rows = 0
        self.bytes_in = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.event(
            f"started with {len(groups)} routes, gap {self.gap_s:g} s, routes with buses every {self.active_s:g} s, data in {root}"
        )
        if self.last_saved:
            self.event(f"continuing today's file: {len(self.last_saved)} buses known, {self.rows_today_base} rows")

    # ---- small helpers ----

    def event(self, text: str) -> None:
        with self.lock:
            self.events.append((self.clock(), text))
        if self.on_event:
            self.on_event(text)

    # ---- controls (called from the screen) ----

    def pause(self, reason: str = "") -> None:
        with self.lock:
            self.paused = True
            if reason:
                self.stop_reason = reason
        self.event(f"paused{': ' + reason if reason else ''}")

    def resume(self) -> None:
        with self.lock:
            self.paused = False
            self.stop_reason = ""
            self.consecutive_failures = 0
            self.breaker_until = 0.0
        self.event("resumed")

    def set_gap(self, seconds: float) -> None:
        with self.lock:
            self.gap_s = min(max(seconds, MIN_GAP_S), MAX_GAP_S)
        self.event(f"gap between requests is now {self.gap_s:g} s")

    def fetch_now(self, base: str) -> bool:
        """Make this route the next one asked about (it still waits for the gap)."""
        with self.lock:
            st = self.routes.get(base)
            if st is None:
                return False
            st.manual = True
        return True

    # ---- choosing and doing one request ----

    def _pick(self, now: float) -> RouteState | None:
        manual = [s for s in self.routes.values() if s.manual]
        if manual:
            return manual[0]
        due = [s for s in self.routes.values() if s.next_due <= now]
        return min(due, key=lambda s: s.next_due) if due else None

    def step(self) -> bool:
        """Make at most one request, if one is allowed right now. True if a request was made."""
        now = self.clock()
        with self.lock:
            if self.paused or now < self.next_request_at or now < self.breaker_until:
                return False
            st = self._pick(now)
            if st is None:
                return False
            st.manual = False
            self.current, self.current_since = st.group.base, now
            group = st.group
        started = self.clock()
        outcome: tuple[str, Any] = ("error", "")
        try:
            outcome = ("ok", parse_route_live(self.client.route_tracking(group.route_id).require_ok()))
        except ApiError as exc:
            outcome = ("error", exc)
        except Exception as exc:  # a strange answer must not stop the collector
            outcome = ("error", ApiError(f"unexpected answer: {exc!r}"))
        finished = self.clock()
        seconds = max(finished - started, getattr(self.client, "last_seconds", 0.0) or 0.0)
        nbytes = getattr(self.client, "last_bytes", 0) or 0
        with self.lock:
            self.request_times.append(finished)
            self.totals.seconds += seconds
            if outcome[0] == "ok":
                self._succeeded(st, outcome[1], finished, seconds, nbytes)
            else:
                self._failed(st, outcome[1], finished, seconds)
            self.current = ""
            self.next_request_at = self.clock() + self.gap_s
        return True

    # ---- results ----

    def _succeeded(self, st: RouteState, view: RouteLive, now: float, seconds: float, nbytes: int) -> None:
        self.totals.ok += 1
        self.bytes_in += nbytes
        self.consecutive_failures = 0
        self.breaker_s = BREAKER_START_S
        st.attempts += 1
        st.failures, st.last_error = 0, ""
        st.last_fetch, st.last_seconds, st.last_bytes = now, seconds, nbytes

        counts = {"saved": 0, "duplicate": 0, "stale": 0, "bad_position": 0, "outside_area": 0, "gps_jump": 0}
        fetched = datetime.fromtimestamp(now, IST)
        rows: list[list[Any]] = []
        buses: list[LiveBus] = []
        for d in view.directions:
            for b in d.buses:
                buses.append(
                    LiveBus(
                        b.number,
                        b.vehicle_id,
                        st.group.base,
                        d.route_id,
                        d.frm,
                        d.to,
                        b.lat,
                        b.lon,
                        b.heading,
                        b.last_refresh,
                        b.trip_start,
                        b.service,
                    )  # fmt: skip
                )
                self.buses_seen.add(plate_key(b.number))
                row = self._position_row(st, d, b, fetched, counts)
                if row:
                    rows.append(row)
        st.buses = buses
        counts["saved"] = len(rows)

        if buses:
            st.quiet_s, st.interval = 0.0, self.active_s
        else:
            st.quiet_s = QUIET_START_S if not st.quiet_s else min(st.quiet_s * 2, QUIET_MAX_S)
            st.interval = st.quiet_s
        st.next_due = now + st.interval

        day = ist_day(now)
        try:
            self.files.append("positions", day, POSITION_COLUMNS, rows)
            self.session_rows += len(rows)
        except OSError as exc:
            self.event(f"could not write positions: {exc}")
        self._health(st, fetched, "ok", seconds, nbytes, len(buses), counts, "")
        for k, v in counts.items():
            setattr(self.totals, k, getattr(self.totals, k) + v)
        if self.fleet is not None:
            try:
                record_live_route(self.fleet, view, "collect")
            except Exception as exc:
                self.event(f"registry problem: {exc!r}")
        self.event(
            f"{st.group.base}: {len(buses)} buses, {len(rows)} saved"
            + (f", {counts['duplicate']} repeated" if counts["duplicate"] else "")
            + f", {seconds:.1f} s, {nbytes / 1024:.0f} KB"
        )

    def _position_row(
        self, st: RouteState, d: Any, b: Any, fetched: datetime, counts: dict[str, int]
    ) -> list[Any] | None:
        if b.lat is None or b.lon is None or (b.lat == 0 and b.lon == 0) or b.last_refresh is None:
            counts["bad_position"] += 1
            return None
        if not (BBOX[0] <= b.lat <= BBOX[1] and BBOX[2] <= b.lon <= BBOX[3]):
            counts["outside_area"] += 1
            return None
        key = plate_key(b.number)
        last = self.last_saved.get(key)
        if last and b.last_refresh <= last[0]:
            counts["duplicate"] += 1
            return None
        flags = []
        age = (fetched - b.last_refresh).total_seconds()
        if age > STALE_S:
            flags.append("stale")
            counts["stale"] += 1
        dt = moved = speed = ""
        if last:
            dt_s = (b.last_refresh - last[0]).total_seconds()
            m = distance_m(last[1], last[2], b.lat, b.lon)
            dt, moved = round(dt_s), round(m)
            speed = round(m / dt_s * 3.6, 1) if dt_s > 0 else ""
            if m >= JUMP_MIN_M and speed != "" and speed > JUMP_KMH:
                flags.append("gps_jump")
                counts["gps_jump"] += 1
        self.last_saved[key] = (b.last_refresh, b.lat, b.lon)
        return [
            fetched.isoformat(timespec="seconds"), b.last_refresh.isoformat(timespec="seconds"), b.number,
            b.vehicle_id if b.vehicle_id is not None else "", st.group.base, d.route_id or "", d.frm, d.to,
            b.trip_start, b.service, f"{b.lat:.6f}", f"{b.lon:.6f}",
            "" if b.heading is None else round(b.heading), round(age), dt, moved, speed, ";".join(flags),
        ]  # fmt: skip

    def _failed(self, st: RouteState, exc: ApiError, now: float, seconds: float) -> None:
        self.totals.failed += 1
        self.consecutive_failures += 1
        st.attempts += 1
        st.failures += 1
        st.last_error = str(exc)[:120]
        backoff = min(FAIL_START_S * 2 ** (st.failures - 1), FAIL_MAX_S)
        st.next_due = now + backoff
        self._health(st, datetime.fromtimestamp(now, IST), "error", seconds, 0, 0, {}, st.last_error, backoff)
        self.event(f"{st.group.base}: FAILED, {st.last_error}; this route waits {backoff / 60:.0f} min")
        status = getattr(exc, "status_code", None)
        if status in STOP_STATUSES:
            self.paused = True
            self.stop_reason = f"server answered HTTP {status}; collection stopped, press p only after checking"
            self.event(self.stop_reason)
        elif self.consecutive_failures >= BREAKER_AFTER:
            self.breaker_until = now + self.breaker_s
            self.event(f"{self.consecutive_failures} failures in a row: resting {self.breaker_s / 60:.0f} min")
            self.breaker_s = min(self.breaker_s * 2, BREAKER_MAX_S)
            self.consecutive_failures = 0

    def _health(self, st, fetched, result, seconds, nbytes, buses, counts, error, next_in=None) -> None:
        try:
            self.files.append(
                "health",
                ist_day(fetched.timestamp()),
                HEALTH_COLUMNS,
                [[
                    fetched.isoformat(timespec="seconds"), st.group.base, st.group.route_id, st.group.route_no, result,
                    round(seconds, 2), nbytes, buses, counts.get("saved", ""), counts.get("duplicate", ""),
                    counts.get("stale", ""), counts.get("bad_position", ""), counts.get("outside_area", ""),
                    counts.get("gps_jump", ""), round(st.interval if next_in is None else next_in), error,
                ]],
            )  # fmt: skip
        except OSError as exc:
            self.event(f"could not write health: {exc}")

    # ---- running ----

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="collector", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                did = self.step()
            except Exception as exc:  # never let the thread die
                self.event(f"unexpected problem: {exc!r}")
                did = False
            if not did:
                self._stop.wait(0.5)

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)
        self.event("stopped")

    def run_once(self, on_wait: Callable[[], None] | None = None) -> None:
        """Ask about every route once (failed routes are not retried), then return."""
        while not self._stop.is_set():
            with self.lock:
                left = [s for s in self.routes.values() if s.attempts == 0]
                halted = self.paused
            if not left or halted or self.breaker_until > self.clock():
                return
            if not self.step():
                (on_wait or (lambda: time.sleep(0.2)))()

    # ---- what the screens read ----

    def view(self) -> Stats:
        with self.lock:
            now = self.clock()
            day = ist_day(now)
            routes = [
                RouteState(**{f: getattr(s, f) for f in RouteState.__slots__}) for s in self.routes.values()
            ]  # copies; the bus lists are replaced, not changed, so sharing them is safe
            return Stats(
                now=now,
                started=self.started,
                paused=self.paused,
                stop_reason=self.stop_reason,
                breaker_until=self.breaker_until,
                current=self.current,
                current_since=self.current_since,
                gap_s=self.gap_s,
                active_s=self.active_s,
                routes=routes,
                totals=Totals(**{f: getattr(self.totals, f) for f in Totals.__slots__}),
                bytes_in=self.bytes_in,
                requests_sent=getattr(self.client, "requests_sent", 0),
                recent_requests=sum(1 for t in self.request_times if now - t <= 300),
                rows_today=self.rows_today_base + self.session_rows,
                file_bytes=self.files.size("positions", day),
                buses_seen=len(self.buses_seen),
                events=list(self.events)[-60:],
                files=str(self.files.path("positions", day)),
            )


def running_buses(routes: list[RouteState], now: float) -> list[LiveBus]:
    """Every bus listed by any route, once per plate (the newest GPS time wins)."""
    best: dict[str, LiveBus] = {}
    for st in routes:
        for b in st.buses:
            key = plate_key(b.regno)
            old = best.get(key)
            if old is None or (b.gps_time and (old.gps_time is None or b.gps_time > old.gps_time)):
                best[key] = b
    return list(best.values())


def gps_age(b: LiveBus, now: float) -> float | None:
    return age_seconds(b.gps_time, datetime.fromtimestamp(now, IST))


__all__ = [
    "ACTIVE_S", "MIN_ACTIVE_S", "Collector", "RouteGroup", "RouteState", "Stats", "build_groups", "gps_age", "order_groups",
    "running_buses",
]  # fmt: skip
