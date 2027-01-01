"""Buses that are on the road but not in route tracking.

Route tracking lists only buses that have an active TRIP on that route. A bus can
be driving the route with its GPS on and still have no trip (seen on 25 Dec 2026:
ABAC-66 on Air Force Road, Lapkaman Gam, GPS 23 s old, "No data found" for the
trip). Other such buses are waiting at a route end or in a depot.

We can find these buses only by asking about them one by one: the per-bus
endpoint still returns the GPS position when there is no trip. So the route screen
lists the buses ever seen on the route (fleet registry) that are missing from the
live list, and the key ``i`` checks them, one request each (at most MAX_CHECK).
It is on demand on purpose: it must not run in the background for a whole fleet.

What we work out for each bus (everything here is OUR GUESS, shown as such):

  * moving or parked: one GPS fix says nothing about speed (the API has no speed), so we
    compare with earlier fixes of the same bus (kept in fleet.db). Moved 80 m or more
    within 30 s to 30 min = moving. Within 30 m over at least 2 min = still. Else unknown.
  * where: is it on the line of one of the two directions (within 100 m)?
  * direction: from the movement along the line when we have two fixes; otherwise from
    the GPS heading (weaker, said so on screen).
  * halted: close to the first or last stop of a direction and not moving, or GPS silent
    for over 10 minutes.
  * route: the route where the bus was last seen (registry). Only when that is the route
    on screen do we write an ASSUMED route and direction for it.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from amts.api import IST, AmtsClient, Direction, TooBusy, age_seconds, parse_bus_trip
from amts.fleet import Assumed, Fleet, log_idle
from amts.geo import ON_ROUTE_M, Leg, Progress, distance_m

MAX_CHECK = 15
STALE_S = 600  # GPS older than this: the device is off or the bus is parked somewhere without signal
MOVE_M, STILL_M = 80.0, 30.0
MIN_DT_MOVE, MIN_DT_STILL, MAX_DT = 30.0, 120.0, 1800.0


@dataclass(slots=True)
class Assessment:
    state: str  # moving | halted | stopped | on route | gps silent | parked | off route | unclear | no line
    text: str
    motion: str = "unknown"  # moving | still | unknown
    moved_m: float | None = None
    window_s: float | None = None
    direction: Direction | None = None  # only when we think we know which way
    progress: Progress | None = None
    basis: str = ""
    on_line: bool = False  # within 100 m of a direction's line
    ends: list[str] = field(default_factory=list)
    detail: str = ""  # second line on screen, for example which route ends the bus is at


@dataclass(slots=True)
class IdleResult:
    regno: str
    checked_at: float  # time.time()
    error: str | None = None
    has_trip: bool = False
    trip_route_no: str = ""
    gps_age: float | None = None
    lat: float | None = None
    lon: float | None = None
    heading: float | None = None
    location: str = ""
    assess: Assessment | None = None
    assumed: bool = False  # we wrote an assumed route (and maybe direction) for this bus
    note: str = ""  # for example "last seen on 101sh more recently"

    @property
    def verdict(self) -> str:
        return self.assess.text if self.assess else ""

    @property
    def state(self) -> str:
        return self.assess.state if self.assess else ""

    @property
    def direction(self) -> Direction | None:
        return self.assess.direction if self.assess else None

    @property
    def progress(self) -> Progress | None:
        return self.assess.progress if self.assess else None


def judge_motion(
    cur_time: datetime, lat: float, lon: float, earlier: list[tuple[datetime, float, float]]
) -> tuple[str, float | None, float | None, tuple[float, float] | None]:
    """(moving | still | unknown, metres moved, seconds between the two fixes, the earlier position).

    ``earlier`` is newest first. We take the newest earlier fix that proves something.
    """
    for t, la, lo in earlier:
        dt = (cur_time - t).total_seconds()
        if dt > MAX_DT:
            break
        if dt < MIN_DT_MOVE:
            continue
        moved = distance_m(la, lo, lat, lon)
        if moved >= MOVE_M:
            return "moving", moved, dt, (la, lo)
        if moved <= STILL_M and dt >= MIN_DT_STILL:
            return "still", moved, dt, (la, lo)
    return "unknown", None, None, None


def _km(m: float) -> str:
    return f"{m / 1000:.1f} km" if m >= 1000 else f"{round(m, -1):.0f} m"


def _mins(seconds: float | None) -> str:
    if seconds is None:
        return "?"
    return f"{seconds / 60:.0f} min" if seconds < 5400 else f"{seconds / 3600:.1f} h"


def assess(
    lat: float,
    lon: float,
    heading: float | None,
    gps_age: float | None,
    motion: tuple[str, float | None, float | None, tuple[float, float] | None],
    legs: list[tuple[Direction, Leg | None]],
) -> Assessment:
    kind, moved, window, prev_pos = motion
    stale = gps_age is not None and gps_age > STALE_S
    base = {"motion": kind, "moved_m": moved, "window_s": window}

    cands = []
    for d, leg in legs:
        p = leg.progress(lat, lon) if leg else None
        if p is not None and leg is not None:
            cands.append((d, leg, p))
    if not cands:
        return Assessment("no line", "no route line to compare with", **base)

    near = [c for c in cands if c[2].off_m <= ON_ROUTE_M]
    if not near:
        d, leg, p = min(cands, key=lambda c: c[2].off_m)
        away = f"{_km(p.off_m)} from the route line"
        if stale:
            return Assessment(
                "gps silent", f"GPS silent for {_mins(gps_age)}, last position {away}", progress=p, **base
            )
        if kind == "still":
            return Assessment("parked", f"not moving, {away} (depot or parking?)", progress=p, **base)
        if kind == "moving":
            return Assessment("off route", f"moving, {away}", progress=p, **base)
        return Assessment(
            "unclear", f"{away}; moving or not is not known yet (check again in a few minutes)", progress=p, **base
        )

    ends = []
    for d, _leg, p in near:
        if p.state == "at start":
            ends.append(f"start of {d.frm} -> {d.to}")
        elif p.state == "arrived":
            ends.append(f"end of {d.frm} -> {d.to}")

    # direction from movement along the line: the leg on which the bus moved forward
    chosen = None
    basis = ""
    if kind == "moving" and prev_pos:
        best = None
        for d, leg, p in near:
            off0, arc0, _ = leg.snap(*prev_pos)
            delta = p.arc_m - arc0
            if off0 <= ON_ROUTE_M + 20 and delta > 30 and (best is None or delta > best[0]):
                best = (delta, d, p)
        if best:
            chosen, basis = (best[1], best[2]), "movement along the line"
    if chosen is None and heading is not None:
        fitting = [(d, p) for d, leg, p in near if leg.heading_fits(p, heading)]
        if fitting:
            chosen, basis = min(fitting, key=lambda c: c[1].off_m), "GPS heading only (weaker)"

    where = ""
    if chosen:
        d, p = chosen
        where = f"{p.pct:.0f}% of the way to {d.to}"

    if ends and kind != "moving":
        stop = near[0][1].stops[0][0] if ends[0].startswith("start") else near[0][1].stops[-1][0]
        extra = f"; GPS silent for {_mins(gps_age)}" if stale else ""
        return Assessment(
            "halted", f"HALTED at {stop}{extra}",
            progress=near[0][2], on_line=True, ends=ends, basis="position at a route end",
            detail=" / ".join(ends), **base,
        )  # fmt: skip
    if stale:
        d, p = chosen if chosen else (near[0][0], near[0][2])
        return Assessment(
            "gps silent", f"GPS silent for {_mins(gps_age)}; last position on the route, {p.pct:.0f}% of the way to {d.to}",
            direction=d if chosen else None, progress=p, on_line=True, basis=basis, **base,
        )  # fmt: skip
    if kind == "moving":
        if chosen:
            return Assessment(
                "moving", f"MOVING, {where} ({basis})",
                direction=chosen[0], progress=chosen[1], on_line=True, ends=ends, basis=basis, **base,
            )  # fmt: skip
        return Assessment(
            "moving", "moving along the route, direction not clear", progress=near[0][2], on_line=True, **base
        )
    if chosen:
        state = "stopped" if kind == "still" else "on route"
        label = "STOPPED on the route" if kind == "still" else "on the route"
        tail = "" if kind == "still" else "; moving or not is not known yet"
        return Assessment(
            state, f"{label}, {where} ({basis}){tail}",
            direction=chosen[0], progress=chosen[1], on_line=True, basis=basis, **base,
        )  # fmt: skip
    return Assessment("on route", "on the route line, direction not clear", progress=near[0][2], on_line=True, **base)


def check_bus(
    client: AmtsClient,
    regno: str,
    vehicle_id: int | None,
    route_no: str,
    legs: list[tuple[Direction, Leg | None]],
    log_path: Path | None = None,
    *,
    fleet: Fleet | None = None,
    last_route: str | None = None,
    now: datetime | None = None,
) -> IdleResult:
    """Ask the server about one bus and say what we think it is doing.

    route_no: the route on screen. last_route: the route where the registry saw this bus most recently.
    """
    started = time.time()
    if vehicle_id is None:
        return IdleResult(regno, started, error="no vehicle ID known for this plate")
    try:
        trip = parse_bus_trip(client.vehicle_trip(vehicle_id, regno).require_ok())
    except TooBusy:
        raise  # not asked at all (the dashboard's shared budget is used up): that is not "this bus gave a bad answer"
    except Exception as exc:  # one bad answer must not stop the rest of the checks
        return IdleResult(regno, started, error=str(exc))
    now = now or datetime.now(IST)
    result = IdleResult(
        regno, started, has_trip=trip.has_trip, trip_route_no=trip.route_no, gps_age=age_seconds(trip.updated, now),
        lat=trip.lat, lon=trip.lon, heading=trip.heading, location=trip.location,
    )  # fmt: skip
    gps_iso = trip.updated.isoformat(timespec="seconds") if trip.updated else ""

    if trip.lat is None or trip.lon is None:
        result.assess = Assessment("no gps", "no GPS position")
    elif trip.has_trip:
        result.assess = Assessment("on trip", f"has a trip now: {trip.route_no or 'route not named'}")
        if fleet and trip.route_no:
            fleet.record([(trip.route_no, regno, vehicle_id)], "check", when=now.isoformat(timespec="seconds"))
        if fleet:
            fleet.clear_assumed([regno])
    else:
        earlier = []
        if fleet and trip.updated:
            for t, la, lo in fleet.fixes_before(regno, gps_iso):
                earlier.append((datetime.fromisoformat(t), la, lo))
        motion = (
            judge_motion(trip.updated, trip.lat, trip.lon, earlier) if trip.updated else ("unknown", None, None, None)
        )
        result.assess = assess(trip.lat, trip.lon, trip.heading, result.gps_age, motion, legs)
        _maybe_assume(result, fleet, route_no, last_route, vehicle_id, gps_iso, now)
    if fleet and trip.lat is not None and trip.lon is not None and gps_iso:
        fleet.record_fix(regno, gps_iso, trip.lat, trip.lon)

    if log_path is not None:
        a, p = result.assess, result.progress
        log_idle(
            log_path,
            [
                now.strftime("%Y-%m-%d %H:%M:%S"), route_no, regno, result.has_trip, trip.route_no, gps_iso,
                trip.lat, trip.lon, trip.heading, a.state if a else "", a.motion if a else "",
                round(a.moved_m) if a and a.moved_m is not None else "",
                result.assumed, a.direction.to if a and a.direction else "", a.basis if a else "",
                round(p.off_m) if p else "", round(p.pct, 1) if p else "", (a.text if a else "") + (f" [{result.note}]" if result.note else ""),
                trip.location,
            ],
        )  # fmt: skip
    return result


# States for which we are willing to write "this bus belongs to route X": it is on the route line.
ASSIGNABLE = {"moving", "halted", "stopped", "on route", "gps silent"}


def _maybe_assume(
    result: IdleResult,
    fleet: Fleet | None,
    route_no: str,
    last_route: str | None,
    vehicle_id: int | None,
    gps_iso: str,
    now: datetime,
) -> None:
    a = result.assess
    assert a is not None
    if fleet is None:
        return
    if not (a.state in ASSIGNABLE and a.on_line):
        fleet.clear_assumed([result.regno])  # an old guess no longer fits what we see
        return
    if last_route and last_route != route_no:
        result.note = f"last seen on {last_route} more recently, not assigned here"
        return
    d = a.direction
    fleet.set_assumed(
        Assumed(
            result.regno,
            route_no,
            d.route_id if d else None,
            d.to if d else "",
            a.state,
            a.basis,
            a.progress.pct if a.progress and d else None,
            gps_iso,
            now.isoformat(timespec="seconds"),
        )  # fmt: skip
    )
    result.assumed = True
