"""The web dashboard's brain: plain Python, no web framework in here (so it can be tested without a server).

Every method returns plain dicts and lists that FastAPI turns into JSON (app.py only wires them to URLs).
It reuses what the explorer and the collector already have: the saved lists (masters), the bus registry (fleet.db),
route shapes, the collector's position files, and the one AmtsClient. There is ONE client for everything, so the
rule "one request at a time, at least 2 s apart" holds for the page and the collector together.

What it never does: ask the server for more than the page needs, ask again while a recent answer is still good
(see ROUTE_FRESH_S), or write anything except the registry (fleet.db) and the saved lists, like the explorer does.
"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from amts.api import (
    IST,
    AmtsClient,
    ApiError,
    BusTrip,
    Direction,
    RouteLive,
    TooBusy,
    age_seconds,
    parse_board,
    parse_bus_trip,
    parse_route_live,
)
from amts.collector import RouteGroup, build_groups, natural_key
from amts.fleet import Fleet, base_route_no, plate_key, record_live_route
from amts.fleetdata import COLLECTOR_STOPPED_S, FleetBus, PositionFeed
from amts.geo import ON_ROUTE_M, Leg, Progress
from amts.idle import MAX_CHECK, STALE_S, Assessment, IdleResult, assess, check_bus, judge_motion
from amts.masters import MASTER_CALLS, Masters, Shapes, age_text
from amts.status import Check, check_all
from amts.web.history import History

ROUTE_FRESH_S = 10.0  # a route answer this young is reused (two browser tabs must not double the load)
ROUTE_FOR_BUS_S = 300.0  # for drawing a bus on its route, an answer this old is good enough
ASSUME_FRESH_S = 300.0  # a check this young may put a moving bus into a direction list (as `assumed`)
BOARD_FRESH_S = 15.0
LEG_RETRY_S = 300.0  # after a failed shape download, wait this long before asking again


class WebError(Exception):
    status = 400


class BadRequest(WebError):
    status = 400


class NotFound(WebError):
    status = 404


class Conflict(WebError):
    status = 409


class Upstream(WebError):
    """The AMC server did not answer well."""

    status = 502


def iso(dt: datetime | None) -> str | None:
    return dt.isoformat(timespec="seconds") if dt else None


@dataclass(slots=True)
class CachedView:
    view: RouteLive
    at: float
    source: str  # "server" | "collector"


class Backend:
    def __init__(
        self,
        root: Path | None = None,
        *,
        client: AmtsClient | None = None,
        masters: Masters | None = None,
        clock: Callable[[], float] = time.time,
        auto_refresh: bool = True,
        max_age_h: float = 6.0,
    ) -> None:
        # The collector backs off by itself, so the client must not retry on top of that.
        self.client = client or AmtsClient(max_retries=0)
        self.masters = masters or Masters(root).load()
        self.root = self.masters.root.parent  # the data directory
        self.clock = clock
        self.max_age_s = max_age_h * 3600
        self.fleet = Fleet(self.root / "fleet.db")
        self.shapes = Shapes(self.root)
        self.feed = PositionFeed(self.root / "positions")
        self.history = History(self.root)
        self.started = clock()

        self.legs: dict[int, Leg] = {}
        self.leg_errors: dict[int, tuple[float, str]] = {}
        self.checks: dict[str, dict[str, Any]] = {}  # plate key -> the last check of that bus (this run only)
        self._views: dict[str, CachedView] = {}
        self._route_locks: dict[str, threading.Lock] = {}
        self._boards: dict[int, tuple[float, dict[str, Any]]] = {}
        self._shared: dict[tuple[Any, ...], tuple[float, dict[str, Any]]] = {}  # answers viewers share (see limits.py)
        self.limiter: Any = None  # set by the web app when login is on (amts/web/limits.py); None = no limits
        self._lock = threading.RLock()
        self._feed_lock = threading.Lock()
        self._groups_for: list[dict[str, Any]] | None = None
        self._groups: dict[str, RouteGroup] = {}
        self._variants: dict[str, list[dict[str, Any]]] = {}

        self.refreshing = False
        self.refresh_note = ""
        self.api_check: dict[str, Any] = {"running": False, "started": None, "results": [], "note": ""}

        from amts.web.collect_service import CollectorService  # here to keep the import order simple

        self.collector = CollectorService(self)
        if auto_refresh:
            self.refresh_masters(force=False)

    def now(self) -> datetime:
        return datetime.fromtimestamp(self.clock(), IST)

    # ------------------------------------------------------------------ saved lists

    def refresh_masters(self, *, force: bool) -> dict[str, Any]:
        with self._lock:
            if self.refreshing:
                return self.masters_info()
            self.refreshing = True
        threading.Thread(target=self._refresh_worker, args=(force,), daemon=True).start()
        return self.masters_info()

    def _refresh_worker(self, force: bool) -> None:
        done: list[str] = []

        def progress(r: Any) -> None:
            done.append(r.name)
            self.refresh_note = f"saved lists: {len(done)}/{len(MASTER_CALLS)} checked ({r.name}: {r.status})"

        try:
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

    def masters_info(self) -> dict[str, Any]:
        lists = {}
        for name in MASTER_CALLS:
            age = self.masters.age_seconds(name)
            meta = self.masters.meta.get(name, {})
            lists[name] = {
                "rows": self.masters.count(name),
                "age_s": None if age is None else round(age),
                "age": age_text(age),
                "fetched_at": meta.get("fetched_at"),
                "last_error": meta.get("last_error"),
            }
        return {
            "lists": lists,
            "refreshing": self.refreshing,
            "note": self.refresh_note,
            "max_age_h": self.max_age_s / 3600,
        }

    # ------------------------------------------------------------------ routes

    def _load_groups(self) -> None:
        rows = self.masters.rows("routes")
        if self._groups_for is rows:
            return
        groups = {g.base: g for g in build_groups(rows)}
        variants: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            no = str(r.get("strRouteNo") or "").strip()
            try:
                rid = int(r.get("strRouteId"))
            except (TypeError, ValueError):
                continue
            if no:
                variants.setdefault(base_route_no(no), []).append(
                    {
                        "route_id": rid,
                        "route_no": no,
                        "from": str(r.get("strFromStation") or ""),
                        "to": str(r.get("strToStation") or ""),
                    }
                )
        for items in variants.values():
            items.sort(key=lambda v: natural_key(v["route_no"]))
        self._groups, self._variants, self._groups_for = groups, variants, rows

    def group(self, base: str) -> RouteGroup:
        self._load_groups()
        g = self._groups.get(base)
        if g is None:  # the page may send "71/1SH" or "71/1sh-D"
            want = base_route_no(base.strip()).lower()
            g = next((x for k, x in self._groups.items() if k.lower() == want), None)
        if g is None:
            if not self._groups:
                raise NotFound("no saved route list yet: use 'Refresh saved lists' (or run: amts refresh)")
            raise NotFound(f"route {base!r} is not in the saved route list")
        return g

    def groups(self) -> dict[str, RouteGroup]:
        self._load_groups()
        return self._groups

    def search_routes(self, q: str, limit: int = 12) -> list[dict[str, Any]]:
        self._load_groups()
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for row in self.masters.search_routes(q, limit=400):
            base = base_route_no(str(row.get("strRouteNo") or ""))
            if not base or base in seen or base not in self._groups:
                continue
            seen.add(base)
            g, vs = self._groups[base], self._variants.get(base, [])
            first = next((v for v in vs if v["route_id"] == g.route_id), vs[0] if vs else {})
            out.append(
                {
                    "route": base,
                    "route_id": g.route_id,
                    "route_no": g.route_no,
                    "from": first.get("from", ""),
                    "to": first.get("to", ""),
                    "variants": g.variants,
                }
            )
            if len(out) >= limit:
                break
        return out

    def route_variants(self, base: str) -> dict[str, Any]:
        g = self.group(base)
        return {
            "route": g.base,
            "asked_route_id": g.route_id,
            "asked_route_no": g.route_no,
            "variants": self._variants.get(g.base, []),
        }

    # ---- live route answer, shared by the page and the collector ----

    def remember_route(self, group: RouteGroup, view: RouteLive, at: float) -> None:
        """Called by the collector with every route answer, so the page can reuse it instead of asking again."""
        with self._lock:
            self._views[group.base] = CachedView(view, at, "collector")

    def _route_lock(self, base: str) -> threading.Lock:
        with self._lock:
            return self._route_locks.setdefault(base, threading.Lock())

    def live_view(self, base: str, max_age_s: float = ROUTE_FRESH_S) -> CachedView:
        g = self.group(base)
        with self._route_lock(g.base):  # two tabs asking at once make one request
            hit = self._views.get(g.base)
            if hit is not None and self.clock() - hit.at <= max_age_s:
                return hit
            try:
                view = parse_route_live(self.client.route_tracking(g.route_id).require_ok())
            except TooBusy:
                if hit is not None:
                    return hit  # the shared budget is used up: the last answer, with its age, beats an error
                raise
            except ApiError as exc:
                raise Upstream(str(exc)) from exc
            except Exception as exc:
                raise Upstream(f"unexpected answer: {exc!r}") from exc
            try:
                if view.route_no:
                    record_live_route(self.fleet, view)
            except Exception:  # the registry is an extra; it must not make the answer fail
                pass
            cached = CachedView(view, self.clock(), "server")
            with self._lock:
                self._views[g.base] = cached
            return cached

    def ensure_legs(self, view: RouteLive) -> None:
        for d in view.directions:
            rid = d.route_id
            if rid is None or not d.stops or rid in self.legs:
                continue
            failed = self.leg_errors.get(rid)
            if failed and self.clock() - failed[0] < LEG_RETRY_S:
                continue
            try:
                leg = Leg.build(self.shapes.get(self.client, rid), d.stops)
                with self._lock:
                    self.legs[rid] = leg
                    self.leg_errors.pop(rid, None)
            except TooBusy:
                continue  # not asked (busy): try again next time, do not remember it as a failure
            except Exception as exc:
                with self._lock:
                    self.leg_errors[rid] = (self.clock(), str(exc))

    def _leg_of(self, d: Direction) -> Leg | None:
        return self.legs.get(d.route_id) if d.route_id is not None else None

    def route_live(
        self, base: str, *, max_age_s: float = ROUTE_FRESH_S, shapes: bool = True, line: bool = False
    ) -> dict[str, Any]:
        cached = self.live_view(base, max_age_s)
        view, now = cached.view, self.clock()
        if shapes:
            self.ensure_legs(view)
        g = self.group(base)
        live_keys = {plate_key(b.number) for d in view.directions for b in d.buses}
        directions = [self._direction_json(i, d, shapes, line) for i, d in enumerate(view.directions)]
        missing = []
        if view.route_no:
            for s in self.fleet.buses_of(view.route_no):
                if plate_key(s.regno) in live_keys:
                    continue
                missing.append(self._missing_json(s))
        missing.sort(key=lambda m: m["last_seen"] or "", reverse=True)
        missing = self._promote_moving(directions, missing, now)
        watch = self._watch_list(directions, missing)
        return {
            "route": g.base,
            "route_no": view.route_no or g.route_no,
            "fetched_at": iso(datetime.fromtimestamp(cached.at, IST)),
            "age_s": round(max(0.0, now - cached.at), 1),
            "source": cached.source,
            "empty": not view.directions,
            "directions": directions,
            "missing": missing[: max(MAX_CHECK * 4, 60)],
            "missing_total": len(missing),
            "check_limit": MAX_CHECK,
            "watch": watch,
        }

    def _promote_moving(
        self, directions: list[dict[str, Any]], missing: list[dict[str, Any]], now: float
    ) -> list[dict[str, Any]]:
        """A bus that the route does not list, but that a recent check found MOVING along this route's line in a known
        direction, goes into that direction's bus list, marked `assumed`. Everything else stays in `missing`: buses
        moving away from the line, parked buses, buses halted at a route end (their trip is over), silent GPS."""
        by_id = {d["route_id"]: d for d in directions if d["route_id"] is not None}
        by_name = {}
        for rid in by_id:  # "71/1sh-D" -> that direction, to match a trip that names its route
            row = self.masters.find_route(rid)
            if row and row.get("strRouteNo"):
                by_name[_rn(row["strRouteNo"])] = by_id[rid]
        rest = []
        for m in missing:
            c = m.get("checked")
            if c and self._promote_on_trip(m, c, by_name, now):
                continue
            a = c.get("assessment") if c else None
            d = by_id.get(a.get("direction_route_id")) if a else None
            fresh = False
            if c and d is not None:
                try:
                    fresh = now - datetime.fromisoformat(c["checked_at"]).timestamp() <= ASSUME_FRESH_S
                except (KeyError, ValueError, TypeError):
                    fresh = False
            if not (
                fresh and a and a["state"] == "moving" and a["on_line"] and not c["has_trip"]
                and not c["error"] and c["lat"] is not None and c["lon"] is not None and a["progress"]
            ):  # fmt: skip
                rest.append(m)
                continue
            age = c["gps_age_s"]
            if c.get("gps_time"):
                try:
                    age = round(max(0.0, now - datetime.fromisoformat(c["gps_time"]).timestamp()))
                except ValueError:
                    pass
            d["buses"].append(
                {
                    "regno": m["regno"], "vehicle_id": m["vehicle_id"], "lat": c["lat"], "lon": c["lon"],
                    "heading": c["heading"], "gps_time": c.get("gps_time"), "age_s": age, "service": "",
                    "trip_start": None, "progress": a["progress"], "heading_fits": None, "assumed": True,
                    "assumed_basis": a["basis"], "checked_at": c["checked_at"],
                }
            )  # fmt: skip
        for d in directions:
            d["buses"].sort(
                key=lambda x: (x["progress"] is None, x["progress"]["arc_m"] if x["progress"] else 0, x["regno"])
            )
        return rest

    def _promote_on_trip(
        self, m: dict[str, Any], c: dict[str, Any], by_name: dict[str, dict[str, Any]], now: float
    ) -> bool:
        """A recent check said this bus HAS A TRIP on one of this route's directions (for example "71/1sh-D"), although
        the route list does not show it (the two AMC answers do not always agree at the same moment). That is AMC's own
        statement, not our guess, so the bus goes into that direction's list, marked `via_check` (not `assumed`)."""
        if not c.get("has_trip") or c.get("error") or c.get("lat") is None or c.get("lon") is None:
            return False
        d, exact = _match_trip_route(c.get("trip_route_no"), by_name)
        if d is None:
            return False  # a trip on some other route: it stays in "seen before", where the row says so
        try:
            if now - datetime.fromisoformat(c["checked_at"]).timestamp() > ASSUME_FRESH_S:
                return False
        except (KeyError, ValueError, TypeError):
            return False
        age = c["gps_age_s"]
        if c.get("gps_time"):
            try:
                age = round(max(0.0, now - datetime.fromisoformat(c["gps_time"]).timestamp()))
            except ValueError:
                pass
        leg = self.legs.get(d["route_id"])
        p = leg.progress(c["lat"], c["lon"]) if leg is not None and leg.ok else None
        d["buses"].append(
            {
                "regno": m["regno"], "vehicle_id": m["vehicle_id"], "lat": c["lat"], "lon": c["lon"],
                "heading": c["heading"], "gps_time": c.get("gps_time"), "age_s": age, "service": "",
                "trip_start": None, "progress": progress_json(p), "heading_fits": leg.heading_fits(p, c["heading"]) if p is not None and leg is not None else None,
                "assumed": False, "via_check": True, "trip_route_no": c["trip_route_no"], "checked_at": c["checked_at"],
                "short_trip": "" if exact else self._variant_to(c["trip_route_no"]),
            }
        )  # fmt: skip
        return True

    def _variant_to(self, trip_route_no: str) -> str:
        """Where a route variant ends, for example 71/1sh-D-GV -> "Vadaj" (from the saved route list)."""
        self._load_groups()
        want = _rn(trip_route_no)
        for items in self._variants.values():
            for v in items:
                if _rn(v["route_no"]) == want:
                    return v["to"]
        return ""

    def _watch_list(self, directions: list[dict[str, Any]], missing: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """The buses the page's automatic check looks after (same idea as the explorer): the assumed ones first, then
        the buses seen here most recently. At most MAX_CHECK. `checked_at` lets the page pick who is due."""
        out = []
        for d in directions:
            for b in d["buses"]:
                if b.get("assumed") or b.get(
                    "via_check"
                ):  # both are looked at again after a minute (the page's `assumed` flag)
                    out.append(
                        {
                            "regno": b["regno"],
                            "vehicle_id": b["vehicle_id"],
                            "assumed": True,
                            "checked_at": b["checked_at"],
                        }
                    )
        for m in missing:
            if m["vehicle_id"]:
                c = m.get("checked")
                out.append(
                    {
                        "regno": m["regno"],
                        "vehicle_id": m["vehicle_id"],
                        "assumed": False,
                        "checked_at": c["checked_at"] if c else None,
                    }
                )
        return out[:MAX_CHECK]

    def _direction_json(self, i: int, d: Direction, shapes: bool, line: bool) -> dict[str, Any]:
        leg = self._leg_of(d)
        err = self.leg_errors.get(d.route_id) if d.route_id is not None else None
        ok = bool(leg and leg.ok)
        leg_info = {
            "ok": ok,
            "note": "" if ok else (leg.note if leg else (err[1] if err else ("" if shapes else "not loaded yet"))),
            "length_m": round(leg.length_m) if leg and ok else None,
        }
        buses = []
        now = self.now()
        for b in d.buses:
            p = leg.progress(b.lat, b.lon) if leg and ok and b.lat is not None and b.lon is not None else None
            buses.append(
                {
                    "regno": b.number,
                    "vehicle_id": b.vehicle_id,
                    "lat": b.lat,
                    "lon": b.lon,
                    "heading": b.heading,
                    "gps_time": iso(b.last_refresh),
                    "age_s": None if b.last_refresh is None else round(age_seconds(b.last_refresh, now) or 0),
                    "service": b.service,
                    "trip_start": b.trip_start,
                    "progress": progress_json(p),
                    "heading_fits": leg.heading_fits(p, b.heading) if leg and p is not None else None,
                }
            )
        buses.sort(key=lambda x: (x["progress"] is None, x["progress"]["arc_m"] if x["progress"] else 0, x["regno"]))
        out: dict[str, Any] = {
            "index": i,
            "route_id": d.route_id,
            "from": d.frm,
            "to": d.to,
            "stop_count": d.stop_count,
            "leg": leg_info,
            "stops": [{"name": s.name, "lat": s.lat, "lon": s.lon, "km": s.km} for s in d.stops],
            "buses": buses,
        }
        if line and ok and leg is not None:
            out["line"] = [[round(a, 5), round(b, 5)] for a, b in leg.latlon]
        return out

    def _missing_json(self, s: Any) -> dict[str, Any]:
        key = plate_key(s.regno)
        tf = self.fleet.last_trip(s.regno)
        spot = self.bus_spot(s.regno)
        a = self.fleet.assumed_for(s.regno)
        return {
            "regno": s.regno,
            "vehicle_id": s.vehicle_id or self.vehicle_id_for(s.regno),
            "last_seen": s.last_seen,
            "times_seen": s.times_seen,
            "last_trip": None
            if tf is None
            else {"route": tf.route_no, "to": tf.to_name, "gps_time": tf.gps_time, "lat": tf.lat, "lon": tf.lon},
            "assumed": None
            if a is None
            else {"route": a.route_no, "to": a.to_name, "state": a.state, "made": a.assigned_at, "pct": a.pct},
            "spot": spot,
            "checked": self.checks.get(key),
        }

    # ---- checking one bus that the route does not list (the explorer's key i) ----

    def _share_s(self, what: str) -> float:
        lim = self.limiter
        return lim.share_s(what) if lim is not None else 0.0

    def _shared_answer(self, key: tuple[Any, ...], what: str, make: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        """Viewers who ask about the same bus within a few seconds get one answer (the limit is in limits.py).
        Admins and the collector are never served a shared answer: they always get a fresh one."""
        ttl = self._share_s(what)
        if ttl <= 0:
            return make()
        with self._lock:
            hit = self._shared.get(key)
        if hit is not None and self.clock() - hit[0] <= ttl:
            return hit[1]
        out = make()
        with self._lock:
            self._shared[key] = (self.clock(), out)
            if len(self._shared) > 400:
                for k in sorted(self._shared, key=lambda k: self._shared[k][0])[:200]:
                    del self._shared[k]
        return out

    def check_missing(self, base: str, regno: str) -> dict[str, Any]:
        return self._shared_answer(("check", base, plate_key(regno)), "bus", lambda: self._check_missing(base, regno))

    def _check_missing(self, base: str, regno: str) -> dict[str, Any]:
        """Ask about ONE bus of this route that route tracking does not list, say what it seems to be doing."""
        cached = self.live_view(base, ROUTE_FOR_BUS_S)
        view = cached.view
        self.ensure_legs(view)
        vid = self.vehicle_id_for(regno)
        latest = self.fleet.routes_of(regno)
        result = check_bus(
            self.client, regno, vid, base_route_no(view.route_no or base),
            [(d, self._leg_of(d)) for d in view.directions], None,
            fleet=self.fleet, last_route=latest[0].route_no if latest else None,
            now=self.now(),
        )  # fmt: skip
        out = idle_json(result)
        with self._lock:
            self.checks[plate_key(regno)] = out
        return out

    # ------------------------------------------------------------------ buses

    def vehicle_id_for(self, regno: str) -> int | None:
        row = self.masters.find_vehicle(regno)
        if row is not None:
            try:
                return int(row["vehicleid"])
            except (KeyError, TypeError, ValueError):
                pass
        for s in self.fleet.routes_of(regno):
            if s.vehicle_id:
                return int(s.vehicle_id)
        fb = self._feed_bus(regno)
        return fb.vehicle_id if fb else None

    def _refresh_feed(self) -> None:
        with self._feed_lock:
            try:
                self.feed.refresh(datetime.fromtimestamp(self.clock(), IST), force=True)
            except Exception:  # extras never stop the page
                pass

    def _feed_bus(self, regno: str) -> FleetBus | None:
        self._refresh_feed()
        return self.feed.buses.get(plate_key(regno))

    def search_buses(self, q: str, limit: int = 10) -> list[dict[str, Any]]:
        self._refresh_feed()
        out = []
        for row in self.masters.search_vehicles(q, limit=limit):
            regno = str(row.get("vehicleregno") or "")
            fb = self.feed.buses.get(plate_key(regno))
            seen = self.fleet.routes_of(regno)
            out.append(
                {
                    "regno": regno,
                    "vehicle_id": row.get("vehicleid"),
                    "last_route": seen[0].route_no if seen else (fb.last_route if fb else ""),
                    "in_today_file": fb is not None,
                }
            )
        return out

    def bus_spot(self, regno: str, trip: BusTrip | None = None) -> dict[str, Any] | None:
        """Where a bus is now or was last seen. The newest of: this request, today's collector file, a check, the registry."""
        found: list[tuple[datetime | None, dict[str, Any]]] = []
        if trip is not None and trip.lat is not None and trip.lon is not None:
            found.append(
                (trip.updated, {"lat": trip.lat, "lon": trip.lon, "source": "the answer of the server just now"})
            )
        fb = self._feed_bus(regno)
        if fb is not None:
            found.append((fb.gps_time, {"lat": fb.lat, "lon": fb.lon, "source": "the collector's file today"}))
        chk = self.checks.get(plate_key(regno))
        if chk and chk.get("lat") is not None and chk.get("lon") is not None:
            when = None
            if chk.get("gps_time"):
                try:
                    when = datetime.fromisoformat(chk["gps_time"])
                except ValueError:
                    when = None
            found.append((when, {"lat": chk["lat"], "lon": chk["lon"], "source": "a check of this bus"}))
        tf = self.fleet.last_trip(regno)
        if tf is not None:
            try:
                when = datetime.fromisoformat(tf.gps_time)
            except ValueError:
                when = None
            found.append((when, {"lat": tf.lat, "lon": tf.lon, "source": "the last time a route listed it"}))
        if not found:
            return None
        oldest = datetime.min.replace(tzinfo=IST)
        when, spot = max(found, key=lambda f: f[0] or oldest)
        spot = dict(spot)
        spot["when"] = iso(when)
        spot["age_s"] = None if when is None else round(max(0.0, age_seconds(when, self.now()) or 0))
        return spot

    def bus_route(self, regno: str, trip: BusTrip | None) -> tuple[str, str]:
        """(route number, why we think so). The trip's own route when there is one, else the saved history."""
        if trip is not None and trip.has_trip and trip.route_no:
            return base_route_no(trip.route_no), "its active trip"
        tf = self.fleet.last_trip(regno)
        if tf is not None and tf.route_no:
            return base_route_no(
                tf.route_no
            ), f"the last route that listed it with a trip ({tf.gps_time[:16].replace('T', ' ')})"
        seen = sorted(self.fleet.routes_of(regno), key=lambda x: x.last_seen, reverse=True)
        if seen:
            return seen[0].route_no, f"the route it was seen on last ({seen[0].last_seen[:16].replace('T', ' ')})"
        fb = self._feed_bus(regno)
        if fb is not None and (fb.route or fb.last_route):
            return base_route_no(fb.route or fb.last_route), "the collector's file today"
        return "", ""

    def bus_saved(self, regno: str) -> dict[str, Any]:
        """Everything we saved about this bus. No request to the server."""
        key = plate_key(regno)
        seen = [
            {
                "route": x.route_no,
                "first_seen": x.first_seen,
                "last_seen": x.last_seen,
                "times_seen": x.times_seen,
                "source": x.source,
            }
            for x in sorted(self.fleet.routes_of(regno), key=lambda x: x.last_seen, reverse=True)
        ]
        tf = self.fleet.last_trip(regno)
        a = self.fleet.assumed_for(regno)
        fb = self._feed_bus(regno)
        now = self.now()
        today = None
        if fb is not None:
            today = {
                "route": fb.route, "last_route": fb.last_route, "has_trip": fb.has_trip, "to": fb.to, "lat": fb.lat,
                "lon": fb.lon, "gps_time": iso(fb.gps_time), "age_s": round(max(0.0, fb.age(now))), "flag": fb.flag,
                "source": fb.source,
            }  # fmt: skip
        return {
            "regno": regno,
            "vehicle_id": self.vehicle_id_for(regno),
            "seen_on": seen,
            "last_trip": None
            if tf is None
            else {"route": tf.route_no, "to": tf.to_name, "gps_time": tf.gps_time, "lat": tf.lat, "lon": tf.lon},
            "our_guess": None
            if a is None
            else {
                "route": a.route_no,
                "to": a.to_name,
                "state": a.state,
                "basis": a.basis,
                "made": a.assigned_at,
                "pct": a.pct,
            },
            "today": today,
            "check": self.checks.get(key),
            "spot": self.bus_spot(regno),
        }

    def bus(self, regno: str, vehicle_id: int | None = None, *, ask: bool = True) -> dict[str, Any]:
        if not ask:
            return self._bus(regno, vehicle_id, ask=False)
        return self._shared_answer(
            ("bus", plate_key(regno.strip()), vehicle_id), "bus", lambda: self._bus(regno, vehicle_id, ask=True)
        )

    def _bus(self, regno: str, vehicle_id: int | None = None, *, ask: bool = True) -> dict[str, Any]:
        """One bus: what the server says now (one request) plus everything saved about it, and where to draw it."""
        regno = regno.strip()
        if not regno:
            raise BadRequest("give a number plate")
        vid = vehicle_id or self.vehicle_id_for(regno)
        trip: BusTrip | None = None
        problem = ""
        if ask and vid is not None:
            try:
                trip = parse_bus_trip(self.client.vehicle_trip(vid, regno).require_ok())
            except TooBusy:
                raise
            except ApiError as exc:
                problem = str(exc)
            except Exception as exc:
                problem = f"unexpected answer: {exc!r}"
            if trip is not None:
                self._record_trip(trip, vid, regno)
        elif ask:
            problem = "no vehicle ID is known for this plate (it is not in the saved vehicle list)"

        saved = self.bus_saved(regno)
        spot = self.bus_spot(regno, trip)
        base, why = self.bus_route(regno, trip)
        route: dict[str, Any] | None = None
        assessment: dict[str, Any] | None = None
        if base:
            route = {"route": base, "why": why, "direction_route_id": None, "along": None, "note": ""}
            try:
                self.group(base)
                cached = self.live_view(base, ROUTE_FOR_BUS_S)
                self.ensure_legs(cached.view)
                if spot is not None:
                    idx, basis = self._pick_direction(
                        cached.view, regno, spot, trip.route_no if trip is not None and trip.has_trip else ""
                    )
                    if idx is not None:
                        d = cached.view.directions[idx]
                        route["direction_route_id"] = d.route_id
                        route["direction_to"] = d.to
                        route["direction_basis"] = basis
                        if trip is not None and trip.has_trip and "short trip" in basis:
                            route["short_trip_to"] = self._variant_to(trip.route_no)
                        leg = self._leg_of(d)
                        p = leg.progress(spot["lat"], spot["lon"]) if leg else None
                        if p is not None:
                            route["along"] = progress_json(p)
                    if (
                        trip is not None
                        and not trip.has_trip
                        and trip.lat is not None
                        and trip.lon is not None
                        and trip.updated
                    ):
                        assessment = self._assess(trip, regno, cached.view)
            except (WebError, TooBusy) as exc:
                route["note"] = f"route line not available: {exc}"
        if trip is not None:
            self._note_check(trip, regno, assessment)
        return {
            "regno": (trip.number if trip and trip.number else regno),
            "vehicle_id": vid,
            "asked": ask,
            "problem": problem,
            "fetched_at": iso(datetime.fromtimestamp(self.clock(), IST)) if trip else None,
            "trip": trip_json(trip, self.now()),
            "spot": spot,
            "route": route,
            "assessment": assessment,
            "saved": saved,
        }

    def _note_check(self, trip: BusTrip, regno: str, assessment: dict[str, Any] | None) -> None:
        """A bus page that has just asked AMC about a bus is also a check of that bus. Without this the route list
        ("seen before") goes on showing the older position and age of an earlier check, and the map bubble jumps back."""
        if trip.lat is None or trip.lon is None:
            return
        gps_age = age_seconds(trip.updated, self.now())
        if trip.has_trip:
            assessment = assessment_json(Assessment("on trip", f"has a trip now: {trip.route_no or 'route not named'}"))
        out = {
            "regno": trip.number or regno,
            "error": "",
            "has_trip": trip.has_trip,
            "trip_route_no": trip.route_no,
            "gps_age_s": None if gps_age is None else round(gps_age),
            "gps_time": iso(trip.updated) if trip.updated else None,
            "lat": trip.lat,
            "lon": trip.lon,
            "heading": trip.heading,
            "location": trip.location,
            "assumed": None,
            "note": "",
            "checked_at": iso(datetime.fromtimestamp(time.time(), IST)),
            "assessment": assessment,
        }
        with self._lock:
            self.checks[plate_key(regno)] = out

    def _record_trip(self, trip: BusTrip, vid: int, regno: str) -> None:
        try:
            if trip.has_trip:
                self.fleet.record([(trip.route_no, trip.number, vid)], "bus")
            if trip.updated and trip.lat is not None and trip.lon is not None:
                self.fleet.record_fix(
                    trip.number or regno, trip.updated.isoformat(timespec="seconds"), trip.lat, trip.lon
                )
        except Exception:
            pass

    def _assess(self, trip: BusTrip, regno: str, view: RouteLive) -> dict[str, Any] | None:
        """For a bus with no trip: moving or parked, on the line or not (our guess, same rules as the explorer)."""
        assert trip.lat is not None and trip.lon is not None and trip.updated is not None
        gps_iso = trip.updated.isoformat(timespec="seconds")
        earlier = []
        for t, la, lo in self.fleet.fixes_before(regno, gps_iso):
            try:
                earlier.append((datetime.fromisoformat(t), la, lo))
            except ValueError:
                continue
        motion = judge_motion(trip.updated, trip.lat, trip.lon, earlier)
        a = assess(
            trip.lat, trip.lon, trip.heading, age_seconds(trip.updated, self.now()), motion,
            [(d, self._leg_of(d)) for d in view.directions],
        )  # fmt: skip
        return assessment_json(a)

    def _pick_direction(
        self, view: RouteLive, regno: str, spot: dict[str, Any], trip_route_no: str = ""
    ) -> tuple[int | None, str]:
        """(direction index, why). The direction that lists this bus now; else the one that the bus's own trip names
        (its route number, for example 71/1sh-D: the two directions run along the same road, so the nearest line
        cannot tell them apart); else the one whose line it is nearest to."""
        key = plate_key(regno)
        for i, d in enumerate(view.directions):
            if any(plate_key(b.number) == key for b in d.buses):
                return i, "the route list"
        if trip_route_no:
            names: dict[str, int] = {}
            for i, d in enumerate(view.directions):
                row = self.masters.find_route(d.route_id) if d.route_id is not None else None
                if row and row.get("strRouteNo"):
                    names[_rn(row["strRouteNo"])] = i
            hit, exact = _match_trip_route(trip_route_no, names)
            if hit is not None:
                if exact:
                    return hit, f"the route of its trip ({trip_route_no})"
                to = self._variant_to(trip_route_no)
                return hit, f"its trip {trip_route_no}, a short trip{' to ' + to if to else ''} on this direction"
        best: tuple[float, int] | None = None
        for i, d in enumerate(view.directions):
            leg = self._leg_of(d)
            if leg is None or not leg.ok:
                continue
            p = leg.progress(spot["lat"], spot["lon"])
            score = p.off_m if p is not None else 1e12
            if best is None or score < best[0]:
                best = (score, i)
        if best:
            return best[1], "the line it is nearest to (a guess)"
        return (0, "no line to compare: the first direction") if view.directions else (None, "")

    # ------------------------------------------------------------------ stops

    def search_stops(self, q: str, limit: int = 10) -> list[dict[str, Any]]:
        return [stop_json(r) for r in self.masters.search_stations(q, limit=limit)]

    def stops_in(self, south: float, west: float, north: float, east: float, limit: int = 1500) -> list[dict[str, Any]]:
        out = []
        for r in self.masters.rows("stations"):
            lat, lon = r.get("lattitude"), r.get("longitude")
            if (
                isinstance(lat, (int, float))
                and isinstance(lon, (int, float))
                and south <= lat <= north
                and west <= lon <= east
            ):
                out.append(stop_json(r))
                if len(out) >= limit:
                    break
        return out

    def stop_board(self, station_id: int) -> dict[str, Any]:
        hit = self._boards.get(station_id)
        fresh = max(BOARD_FRESH_S, self._share_s("board"))
        if hit and self.clock() - hit[0] <= fresh:
            return hit[1]
        try:
            board = parse_board(self.client.station_eta(station_id).require_ok())
        except TooBusy:
            if hit:
                return hit[1]  # busy: the last board we have (its fetched_at tells how old)
            raise
        except ApiError as exc:
            raise Upstream(str(exc)) from exc
        try:
            self.fleet.record([(r.route_no, r.bus, None) for r in board.rows], "board")
        except Exception:
            pass
        out = {
            "station_id": station_id,
            "stop": board.stop_name,
            "fetched_at": iso(datetime.fromtimestamp(self.clock(), IST)),
            "rows": [
                {"route": r.route_no, "towards": r.towards, "bus": r.bus, "service": r.service,
                 "estimate": r.estimate, "minutes": r.minutes}
                for r in board.rows
            ],
        }  # fmt: skip
        self._boards[station_id] = (self.clock(), out)
        return out

    # ------------------------------------------------------------------ fleet file (what the collector saved today)

    def fleet_today(self, *, max_age_s: float | None = None, route: str = "", q: str = "") -> dict[str, Any]:
        self._refresh_feed()
        now = self.now()
        buses = []
        want = base_route_no(route).lower() if route else ""
        needle = plate_key(q) if q else ""
        for b in sorted(self.feed.snapshot(), key=lambda x: x.gps_time, reverse=True):
            age = b.age(now)
            if max_age_s is not None and age > max_age_s:
                continue
            if want and base_route_no(b.route or b.last_route).lower() != want:
                continue
            if needle and needle not in plate_key(b.regno):
                continue
            buses.append(
                {
                    "regno": b.regno, "vehicle_id": b.vehicle_id, "route": b.route, "last_route": b.last_route,
                    "to": b.to, "lat": b.lat, "lon": b.lon, "heading": b.heading, "gps_time": iso(b.gps_time),
                    "age_s": round(max(0.0, age)), "has_trip": b.has_trip, "source": b.source, "flag": b.flag,
                    "service": b.service,
                }
            )  # fmt: skip
        return {"buses": buses, "feed": self.feed_info(), "total_in_file": len(self.feed.buses)}

    def feed_info(self) -> dict[str, Any]:
        age = self.feed.file_age_s()
        return {
            "day": self.feed.day,
            "file": str(self.feed.path) if self.feed.path else "",
            "exists": bool(self.feed.mtime),
            "rows_read": self.feed.rows_read,
            "buses": len(self.feed.buses),
            "file_age_s": None if age is None else round(age),
            "collector_seems_stopped": self.feed.collector_seems_stopped(),
            "stopped_after_s": COLLECTOR_STOPPED_S,
            "error": self.feed.error,
        }

    # ------------------------------------------------------------------ status and API check

    def status(self) -> dict[str, Any]:
        self._refresh_feed()
        ages = [a for a in (self.masters.age_seconds(n) for n in ("routes", "stations", "vehicles")) if a is not None]
        counts = {n: self.masters.count(n) for n in ("routes", "stations", "vehicles")}
        c = self.collector.brief()
        return {
            "time": iso(datetime.fromtimestamp(self.clock(), IST)),
            "uptime_s": round(self.clock() - self.started),
            "masters": {
                "counts": counts,
                "ready": all(counts.values()),
                "oldest_age_s": round(max(ages)) if ages else None,
                "refreshing": self.refreshing,
                "note": self.refresh_note,
            },
            "feed": self.feed_info(),
            "collector": c,
            "requests_sent": getattr(self.client, "requests_sent", 0),
        }

    def start_api_check(self) -> dict[str, Any]:
        with self._lock:
            if self.api_check["running"]:
                return self.api_check_state()
            if self.collector.is_on():
                raise Conflict(
                    "turn the collector off first: the check asks about 15 things, and the collector is already asking"
                )
            self.api_check = {
                "running": True,
                "started": iso(datetime.fromtimestamp(self.clock(), IST)),
                "results": [],
                "note": "",
            }
        threading.Thread(target=self._check_worker, daemon=True).start()
        return self.api_check_state()

    def _check_worker(self) -> None:
        def add(c: Check) -> None:
            self.api_check["results"].append(
                {"name": c.name, "where": c.where, "state": c.state, "seconds": round(c.seconds, 1), "note": c.note}
            )

        try:
            check_all(self.client, self.masters, on_check=add)
            states = [r["state"] for r in self.api_check["results"]]
            self.api_check["note"] = (
                "problems found" if "FAIL" in states else ("some warnings" if "WARN" in states else "all answering")
            )
        except Exception as exc:
            self.api_check["note"] = f"the check stopped: {exc!r}"
        finally:
            self.api_check["running"] = False

    def api_check_state(self) -> dict[str, Any]:
        return {**self.api_check, "results": list(self.api_check["results"])}

    # ------------------------------------------------------------------ closing

    def close(self) -> None:
        try:
            self.collector.stop()
        finally:
            self.client.close()


# ---------------------------------------------------------------------- JSON helpers


def progress_json(p: Progress | None) -> dict[str, Any] | None:
    if p is None:
        return None
    return {
        "pct": round(p.pct, 1),
        "state": p.state,
        "prev_stop": p.prev_stop,
        "next_stop": p.next_stop,
        "to_next_m": None if p.to_next_m is None else round(p.to_next_m),
        "off_m": round(p.off_m),
        "arc_m": round(p.arc_m),
        "on_route": p.off_m <= ON_ROUTE_M,
    }


def _rn(route_no: Any) -> str:
    """A route number compared without case and spaces."""
    return str(route_no or "").lower().replace(" ", "")


def _match_trip_route(trip_route_no: Any, by_name: dict[str, Any]) -> tuple[Any, bool]:
    """(item, exact). The trip's own route number first ("71/1sh-D"); else a short-working variant of the same base
    and letter ("71/1sh-D-GV", Gandhinagar University to Vadaj) goes with the plain direction of that letter."""
    name = _rn(trip_route_no)
    if name in by_name:
        return by_name[name], True
    m = re.match(r"^(.*?)-([du])(?:-.+)?$", name)
    if m and f"{m.group(1)}-{m.group(2)}" in by_name:
        return by_name[f"{m.group(1)}-{m.group(2)}"], False
    return None, False


def trip_json(t: BusTrip | None, now: datetime) -> dict[str, Any] | None:
    if t is None:
        return None
    return {
        "has_trip": t.has_trip,
        "route_no": t.route_no,
        "route_name": t.route_name,
        "status": t.trip_status,
        "service": t.service,
        "updated": iso(t.updated),
        "age_s": None if t.updated is None else round(max(0.0, age_seconds(t.updated, now) or 0)),
        "stale": bool(t.updated and (age_seconds(t.updated, now) or 0) > STALE_S),
        "lat": t.lat,
        "lon": t.lon,
        "heading": t.heading,
        "location": t.location,
        "prev_stop": t.prev_stop,
        "next_stop": t.next_stop,
        "stops": [
            {"name": s.name, "scheduled": s.scheduled, "eta": s.eta, "actual": s.actual, "status": s.status}
            for s in t.stops
        ],
    }


def assessment_json(a: Any) -> dict[str, Any]:
    return {
        "state": a.state,
        "text": a.text,
        "detail": a.detail,
        "motion": a.motion,
        "moved_m": None if a.moved_m is None else round(a.moved_m),
        "basis": a.basis,
        "on_line": a.on_line,
        "progress": progress_json(a.progress),
        "direction_to": a.direction.to if a.direction else "",
        "direction_route_id": a.direction.route_id if a.direction else None,
        "note": "OUR GUESS from GPS positions, not AMC data",
    }


def idle_json(r: IdleResult) -> dict[str, Any]:
    out = {
        "regno": r.regno,
        "error": r.error,
        "has_trip": r.has_trip,
        "trip_route_no": r.trip_route_no,
        "gps_age_s": None if r.gps_age is None else round(r.gps_age),
        "gps_time": None,
        "lat": r.lat,
        "lon": r.lon,
        "heading": r.heading,
        "location": r.location,
        "assumed": r.assumed,
        "note": r.note,
        "checked_at": iso(datetime.fromtimestamp(r.checked_at, IST)),
        "assessment": assessment_json(r.assess) if r.assess else None,
    }
    if r.gps_age is not None:
        out["gps_time"] = iso(datetime.fromtimestamp(r.checked_at - r.gps_age, IST))
    return out


def stop_json(r: dict[str, Any]) -> dict[str, Any]:
    return {
        "station_id": r.get("stationid"),
        "name": r.get("displaysationname") or r.get("sationname") or "",
        "code": r.get("stationCode") or "",
        "lat": r.get("lattitude"),
        "lon": r.get("longitude"),
    }
