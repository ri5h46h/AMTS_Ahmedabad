"""The idle-bus lane: buses of the chosen routes that route tracking does not list right now.

Route tracking lists only buses that have an active trip. A bus of the fleet can be

  * waiting at a route end or in a depot (no trip yet),
  * driving with its GPS on but without a trip (seen on 25 Dec 2026: ABAC-66),
  * on a trip on a route we do not ask about,
  * switched off.

The only way to see these buses is to ask about each one (the per-bus endpoint still returns the GPS
position when there is no trip). That costs one request per bus, so this lane is the SLOW part of the
collector: a route request always goes first, and a bus is asked again only when its turn comes.

Who is in the lane: every bus the registry (fleet.db) has seen on one of the chosen routes, most recently
listed first, at most ``max_buses``. Who leaves it while it is listed: a bus that a recent route answer lists
is skipped (the route request already gets its position). The moment a route answer no longer lists it, it
is due again.

How often one bus is asked (all numbers provisional):

  moving, no trip             45 s     it may be a running bus that lost its trip
  first look                  60 s     one fix says nothing about movement; a second fix tells
  not moving, listed < 2 h    2 min    probably between two trips at a route end
  not moving, listed < 12 h   5 min
  not moving, older           15 min   probably parked at a depot
  GPS silent over 10 min      10 min
  has a trip on a chosen route 1 min   the route request should list it soon
  has a trip elsewhere        10 min
  no GPS in the answer        15 min

No shapes are needed: "moving" comes from the distance between two GPS fixes of the bus, nothing else.
This module only decides WHO and WHEN; the collector makes the request and writes the rows.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from amts.fleet import Fleet, plate_key
from amts.idle import STALE_S, judge_motion

IDLE_MAX_BUSES = 60
SYNC_EVERY_S = 60.0

FIRST_S = 60.0
MOVING_S = 45.0
STILL_RECENT_S, STILL_MID_S, STILL_OLD_S = 120.0, 300.0, 900.0
RECENT_H, MID_H = 2.0, 12.0
SILENT_S = 600.0
TRIP_HERE_S = 60.0
TRIP_ELSEWHERE_S = 600.0
NO_GPS_S = 900.0
ERROR_START_S, ERROR_MAX_S = 120.0, 900.0


@dataclass(slots=True)
class BusSlot:
    key: str  # plate without dashes, lower case
    regno: str
    vehicle_id: int
    route: str  # the chosen route this bus belongs to (the one where the registry saw it last)
    last_listed: float  # epoch seconds: when route tracking last listed it (registry)
    next_due: float = 0.0
    interval: float = 0.0
    state: str = (
        "new"  # new | first look | moving | still | gps silent | has trip | elsewhere | no gps | error | listed
    )
    last_probe: float | None = None
    probes: int = 0
    errors: int = 0  # in a row
    last_error: str = ""
    gps_time: datetime | None = None
    lat: float | None = None
    lon: float | None = None
    moved_m: float | None = None
    trip_route: str = ""
    trips_found: int = 0
    listed_now: bool = False


@dataclass(slots=True)
class LaneStats:
    enabled: bool = False
    slots: list[BusSlot] = field(default_factory=list)
    due: int = 0
    listed: int = 0
    probes: int = 0
    rows: int = 0
    trips_found: int = 0
    in_registry: int = 0  # buses of the chosen routes in the registry (more than max_buses are left out)


def decide(
    *,
    now: float,
    last_listed: float,
    has_trip: bool,
    trip_on_chosen: bool,
    has_position: bool,
    gps_age: float | None,
    motion: str,
    probes_before: int,
) -> tuple[str, float]:
    """(state, seconds until this bus is asked again)."""
    if not has_position:
        return "no gps", NO_GPS_S
    if has_trip:
        return ("has trip", TRIP_HERE_S) if trip_on_chosen else ("elsewhere", TRIP_ELSEWHERE_S)
    if gps_age is not None and gps_age > STALE_S:
        return "gps silent", SILENT_S
    if motion == "moving":
        return "moving", MOVING_S
    if motion == "unknown" and probes_before == 0:
        return "first look", FIRST_S
    # still, or "unknown" after a look already (GPS jitter of a parked bus): slow, by how recently it ran
    hours = max(0.0, (now - last_listed) / 3600)
    if hours <= RECENT_H:
        return "still", STILL_RECENT_S
    return "still", STILL_MID_S if hours <= MID_H else STILL_OLD_S


class IdleLane:
    def __init__(self, max_buses: int = IDLE_MAX_BUSES) -> None:
        self.max_buses = max(1, max_buses)
        self.slots: dict[str, BusSlot] = {}
        self.probes = 0
        self.rows = 0
        self.trips_found = 0
        self.in_registry = 0
        self._synced_at = -1e18

    # ---- who is in the lane ----

    def sync(self, fleet: Fleet, bases: list[str], now: float, force: bool = False) -> None:
        """Rebuild the member list from the registry (at most once a minute). Known buses keep their state."""
        if not force and now - self._synced_at < SYNC_EVERY_S:
            return
        self._synced_at = now
        best: dict[str, tuple[str, str, int, str]] = {}  # key -> (route, regno, vehicle_id, last_seen)
        for base in bases:
            for s in fleet.buses_of(base):
                if s.vehicle_id is None:
                    continue
                key = plate_key(s.regno)
                old = best.get(key)
                if old is None or s.last_seen > old[3]:
                    best[key] = (base, s.regno, int(s.vehicle_id), s.last_seen)
        self.in_registry = len(best)
        newest = sorted(best.items(), key=lambda kv: kv[1][3], reverse=True)[: self.max_buses]
        fresh: dict[str, BusSlot] = {}
        for i, (key, (base, regno, vid, seen)) in enumerate(newest):
            when = _epoch(seen, now)
            slot = self.slots.get(key)
            if slot is None:
                slot = BusSlot(
                    key, regno, vid, base, when, next_due=now - (len(newest) - i) * 1e-3
                )  # due now, newest first
            else:
                slot.route, slot.vehicle_id, slot.last_listed = base, vid, max(slot.last_listed, when)
            fresh[key] = slot
        self.slots = fresh

    def mark_listed(self, listed: set[str]) -> None:
        for slot in self.slots.values():
            slot.listed_now = slot.key in listed

    def pick(self, now: float, listed: set[str], exclude: frozenset[str] | set[str] = frozenset()) -> BusSlot | None:
        """The bus that has waited longest past its time, among buses no route answer lists right now.

        `exclude` holds buses to leave out (the one-pass mode asks each bus once)."""
        self.mark_listed(listed)
        due = [s for s in self.slots.values() if not s.listed_now and s.next_due <= now and s.key not in exclude]
        return min(due, key=lambda s: s.next_due) if due else None

    # ---- what a request told us ----

    def answered(
        self,
        slot: BusSlot,
        *,
        now: float,
        fleet: Fleet | None,
        has_trip: bool,
        trip_route: str,
        trip_on_chosen: bool,
        lat: float | None,
        lon: float | None,
        gps_time: datetime | None,
        gps_age: float | None,
    ) -> None:
        motion, moved = "unknown", None
        if lat is not None and lon is not None and gps_time is not None and fleet is not None:
            earlier = [
                (datetime.fromisoformat(t), a, o)
                for t, a, o in fleet.fixes_before(slot.regno, gps_time.isoformat(timespec="seconds"))
            ]
            motion, moved, *_ = judge_motion(gps_time, lat, lon, earlier)
        state, interval = decide(
            now=now,
            last_listed=slot.last_listed,
            has_trip=has_trip,
            trip_on_chosen=trip_on_chosen,
            has_position=lat is not None and lon is not None,
            gps_age=gps_age,
            motion=motion,
            probes_before=slot.probes,
        )
        slot.probes += 1
        self.probes += 1
        slot.errors, slot.last_error = 0, ""
        slot.last_probe, slot.state, slot.interval, slot.next_due = now, state, interval, now + interval
        slot.lat, slot.lon, slot.gps_time, slot.moved_m = lat, lon, gps_time, moved
        slot.trip_route = trip_route if has_trip else ""
        if has_trip:
            slot.trips_found += 1
            self.trips_found += 1
            slot.last_listed = now  # it has a trip: it is a running bus again

    def failed(self, slot: BusSlot, message: str, now: float) -> float:
        slot.errors += 1
        slot.last_error = message[:120]
        wait = min(ERROR_START_S * 2 ** (slot.errors - 1), ERROR_MAX_S)
        slot.state, slot.interval, slot.next_due, slot.last_probe = "error", wait, now + wait, now
        return wait

    # ---- for the screens ----

    def stats(self, now: float, listed: set[str], enabled: bool = True) -> LaneStats:
        self.mark_listed(listed)
        slots = [BusSlot(**{f: getattr(s, f) for f in BusSlot.__slots__}) for s in self.slots.values()]
        return LaneStats(
            enabled=enabled,
            slots=slots,
            due=sum(1 for s in slots if not s.listed_now and s.next_due <= now),
            listed=sum(1 for s in slots if s.listed_now),
            probes=self.probes,
            rows=self.rows,
            trips_found=self.trips_found,
            in_registry=self.in_registry,
        )


def _epoch(iso: str, default: float) -> float:
    try:
        return datetime.fromisoformat(iso).timestamp()
    except (TypeError, ValueError):
        return default


__all__ = ["IDLE_MAX_BUSES", "BusSlot", "IdleLane", "LaneStats", "decide"]
