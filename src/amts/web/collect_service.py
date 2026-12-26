"""The collector inside the web dashboard: a switch that is OFF every time the dashboard starts.

It is the SAME Collector class as `uv run amts collect` (same route queue, same idle-bus lane, same rules for what is
saved, same gzip files in data/positions and data/health). This file only starts it in a background thread, stops it,
and turns its numbers into JSON for the collector page.

  * One collector at a time: the same lock file (data/.collector.lock, the process number) the terminal collector uses.
    A second one, in a terminal or in another dashboard, is refused and told who is running.
  * It asks the server through the dashboard's own client, so the page and the collector together keep to
    "one request at a time, 2 s apart".
  * Every route answer is also given to the dashboard (remember_route), so the page can show a route the collector
    asked a few seconds ago without asking the server again.
  * Recording is done by the server process, not by the browser tab: closing the tab does not stop it, stopping the
    dashboard does (the waiting rows are written first).
"""

from __future__ import annotations

import atexit
import threading
from datetime import datetime
from typing import TYPE_CHECKING, Any

from amts.api import IST
from amts.collector import (
    ACTIVE_S,
    DEFAULT_GAP_S,
    MAX_GAP_S,
    MIN_ACTIVE_S,
    MIN_GAP_S,
    Collector,
    _pid_alive,
    acquire_lock,
    build_groups,
    ist_day,
    order_groups,
    release_lock,
)
from amts.fleet import plate_key
from amts.lane import IDLE_MAX_BUSES
from amts.web.service import BadRequest, Conflict

if TYPE_CHECKING:
    from amts.web.service import Backend

ONLY_EVERY_S = 60.0  # a few chosen routes are asked every minute (the same as `amts collect --only`)


def clock_text(epoch: float | None) -> str:
    return "" if epoch is None else datetime.fromtimestamp(epoch, IST).strftime("%H:%M:%S")


class CollectorService:
    def __init__(self, backend: Backend) -> None:
        self.b = backend
        self.col: Collector | None = None
        self.on = False
        self.error = ""
        self.settings: dict[str, Any] = {}
        self._lock = threading.RLock()
        self._atexit = False

    # ------------------------------------------------------------ the switch

    def is_on(self) -> bool:
        return self.col is not None and self.on

    def start(
        self,
        routes: list[str] | None = None,
        *,
        all_routes: bool = False,
        gap_s: float = DEFAULT_GAP_S,
        every_s: float | None = None,
        idle: bool = True,
        idle_max: int = IDLE_MAX_BUSES,
    ) -> dict[str, Any]:
        routes = [r.strip() for r in (routes or []) if r and r.strip()]
        with self._lock:
            if self.is_on():
                raise Conflict("the collector is already on")
            rows = self.b.masters.rows("routes")
            if not rows:
                raise BadRequest("no saved route list yet: refresh the saved lists first")
            groups = order_groups(build_groups(rows), self.b.fleet, self.b.clock())
            if routes:
                wanted = {r.lower() for r in routes}
                known = {g.base.lower() for g in groups}
                missing = [r for r in routes if r.lower() not in known]
                if missing:
                    raise BadRequest(f"not in the saved route list: {', '.join(missing)}")
                groups = [g for g in groups if g.base.lower() in wanted]
            elif not all_routes:
                raise BadRequest("choose at least one route, or tick 'all routes'")
            problem = acquire_lock(self.b.root)
            if problem:
                self.error = problem
                raise Conflict(problem)
            if not self._atexit:
                atexit.register(release_lock, self.b.root)
                self._atexit = True
            every = every_s if every_s else (ONLY_EVERY_S if routes else ACTIVE_S)
            try:
                col = Collector(
                    self.b.client,
                    groups,
                    self.b.root,
                    fleet=self.b.fleet,
                    gap_s=gap_s,
                    active_s=every,
                    idle=idle,
                    idle_max=max(1, int(idle_max)),
                    on_route=self.b.remember_route,
                )
                col.start()
            except Exception:
                release_lock(self.b.root)
                raise
            self.col, self.on, self.error = col, True, ""
            self.settings = {
                "routes": [g.base for g in groups] if routes else [],
                "all_routes": not routes,
                "route_count": len(groups),
                "gap_s": col.gap_s,
                "every_s": col.active_s,
                "idle": col.idle_on,
                "idle_max": max(1, int(idle_max)),
            }
            return self.state()

    def stop(self) -> dict[str, Any]:
        with self._lock:
            col = self.col
            if col is None or not self.on:
                return self.state()
            self.on = False
            col.stop(wait_s=30.0)  # a request on its way is allowed to finish, and its rows are saved
            col.flush()
            release_lock(self.b.root)
            return self.state()

    # ------------------------------------------------------------ controls while it runs

    def _need(self) -> Collector:
        if self.col is None or not self.on:
            raise Conflict("the collector is off")
        return self.col

    def pause(self, paused: bool) -> dict[str, Any]:
        col = self._need()
        col.pause("paused from the web page") if paused else col.resume()
        return self.state()

    def set_gap(self, seconds: float) -> dict[str, Any]:
        self._need().set_gap(seconds)
        self.settings["gap_s"] = self.col.gap_s if self.col else seconds
        return self.state()

    def set_every(self, seconds: float) -> dict[str, Any]:
        col = self._need()
        with col.lock:
            col.active_s = max(seconds, MIN_ACTIVE_S)
        col.event(f"routes with buses are now asked every {col.active_s:g} s")
        self.settings["every_s"] = col.active_s
        return self.state()

    def set_idle(self, on: bool) -> dict[str, Any]:
        col = self._need()
        col.set_idle(on)
        self.settings["idle"] = col.idle_on
        return self.state()

    def fetch_now(self, route: str) -> dict[str, Any]:
        col = self._need()
        base = next((k for k in col.routes if k.lower() == route.lower()), None)
        if base is None or not col.fetch_now(base):
            raise BadRequest(f"route {route!r} is not one of the collector's routes")
        return self.state()

    def ask_bus_now(self, regno: str) -> dict[str, Any]:
        col = self._need()
        if not col.ask_bus_now(plate_key(regno)):
            raise BadRequest(f"{regno} is not in the idle-bus lane, or a route request lists it right now")
        return self.state()

    def flush(self) -> dict[str, Any]:
        if self.col is not None:
            self.col.flush()
        return self.state()

    # ------------------------------------------------------------ what the pages read

    def brief(self) -> dict[str, Any]:
        c = self.col
        if c is None:
            return {"on": False, "paused": False, "rows_today": 0, "routes": 0, "state": "off"}
        with c.lock:
            paused = c.paused
            halted = c.breaker_until > c.clock()
            rows = c.rows_today_base + c.session_rows
            n = len(c.routes)
        state = "off" if not self.on else ("paused" if paused else ("resting" if halted else "recording"))
        return {"on": self.on, "paused": paused, "rows_today": rows, "routes": n, "state": state}

    def files(self) -> dict[str, Any]:
        day = ist_day(self.b.clock())
        out: dict[str, Any] = {"day": day}
        for kind in ("positions", "health"):
            p = self.b.history.path(kind, day)
            try:
                st = p.stat()
                out[kind] = {
                    "path": f"{p.parent.name}/{p.name}",
                    "mb": round(st.st_size / 1e6, 3),
                    "modified": clock_text(st.st_mtime),
                }
            except OSError:
                out[kind] = None
        out["waiting_rows"] = self.col.files.waiting_rows() if self.col else 0
        return out

    def lock_info(self) -> dict[str, Any] | None:
        try:
            pid = int((self.b.root / ".collector.lock").read_text().strip())
        except (OSError, ValueError):
            return None
        import os

        return {"pid": pid, "alive": _pid_alive(pid), "this_server": pid == os.getpid()}

    def state(self) -> dict[str, Any]:
        groups = self.b.groups()
        out: dict[str, Any] = {
            "on": self.on,
            "error": self.error,
            "settings": self.settings,
            "limits": {
                "gap_s": [MIN_GAP_S, MAX_GAP_S, DEFAULT_GAP_S],
                "every_s": [MIN_ACTIVE_S, 3600.0, ACTIVE_S],
                "every_only_s": ONLY_EVERY_S,
                "idle_max": IDLE_MAX_BUSES,
            },
            "routes_known": len(groups),
            "files": self.files(),
            "lock": self.lock_info(),
            "run": None,
            "routes": [],
            "lane": None,
            "events": [],
        }
        c = self.col
        if c is None:
            return out
        st = c.view()
        t = st.totals
        requests = t.ok + t.failed
        out["run"] = {
            "state": self.brief()["state"],
            "started": clock_text(st.started),
            "running_s": round(max(0.0, st.now - st.started)),
            "paused": st.paused,
            "stop_reason": st.stop_reason,
            "resting_s": max(0, round(st.breaker_until - st.now)),
            "current": st.current,
            "current_for_s": round(max(0.0, st.now - st.current_since)) if st.current else 0,
            "gap_s": st.gap_s,
            "every_s": st.active_s,
            "requests_sent": st.requests_sent,
            "requests_5min": st.recent_requests,
            "mb_in": round(st.bytes_in / 1e6, 2),
            "rows_today": st.rows_today,
            "waiting_rows": st.waiting_rows,
            "file_mb": round(st.file_bytes / 1e6, 3),
            "buses_seen": st.buses_seen,
            "avg_seconds": round(t.seconds / requests, 2) if requests else None,
            "totals": {
                "ok": t.ok, "failed": t.failed, "saved": t.saved, "duplicate": t.duplicate, "stale": t.stale,
                "bad_position": t.bad_position, "outside_area": t.outside_area, "gps_jump": t.gps_jump,
            },
        }  # fmt: skip
        rows = []
        for r in st.routes:
            rows.append(
                {
                    "route": r.group.base,
                    "route_no": r.group.route_no,
                    "route_id": r.group.route_id,
                    "variants": r.group.variants,
                    "buses": len(r.buses),
                    "asked_s_ago": None if r.last_fetch is None else round(max(0.0, st.now - r.last_fetch)),
                    "next_in_s": max(0, round(r.next_due - st.now)),
                    "due": r.next_due <= st.now,
                    "interval_s": round(r.interval),
                    "attempts": r.attempts,
                    "failures": r.failures,
                    "error": r.last_error,
                    "last_seconds": None if r.last_seconds is None else round(r.last_seconds, 2),
                    "kb": None if r.last_bytes is None else round(r.last_bytes / 1024),
                    "manual": r.manual,
                }
            )
        rows.sort(key=lambda x: (-x["buses"], x["route"]))
        out["routes"] = rows[:300]
        lane = st.lane
        counts: dict[str, int] = {}
        for s in lane.slots:
            if not s.listed_now:
                counts[s.state] = counts.get(s.state, 0) + 1
        out["lane"] = {
            "enabled": lane.enabled,
            "fleet": len(lane.slots),
            "in_registry": lane.in_registry,
            "listed": lane.listed,
            "due": lane.due,
            "asked": lane.probes,
            "rows_saved": lane.rows,
            "trips_found": lane.trips_found,
            "states": counts,
            "buses": [
                {
                    "regno": s.regno,
                    "route": s.route,
                    "state": "listed" if s.listed_now else s.state,
                    "gps_age_s": None if s.gps_time is None else round(max(0.0, st.now - s.gps_time.timestamp())),
                    "asked_s_ago": None if s.last_probe is None else round(max(0.0, st.now - s.last_probe)),
                    "next_in_s": None if s.listed_now else max(0, round(s.next_due - st.now)),
                    "note": s.last_error
                    or (
                        f"trip on {s.trip_route}"
                        if s.trip_route
                        else (f"moved {s.moved_m:.0f} m" if s.moved_m is not None else "")
                    ),
                    "lat": s.lat,
                    "lon": s.lon,
                }
                for s in sorted(lane.slots, key=lambda s: (s.listed_now, s.next_due))[:120]
            ],
        }
        out["events"] = [{"time": clock_text(ts), "text": text} for ts, text in reversed(st.events[-40:])]
        return out
