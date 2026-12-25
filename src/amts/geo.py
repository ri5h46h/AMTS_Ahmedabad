"""Route geometry: where is a bus on its route, in percent, and which stop is next?

The API's own "next stop" fields are empty or late, so we work it out ourselves
from the GPS position and the route shape.

What the shape file is: for the routes checked so far it is a closed loop (the
way there and the way back, about 53 km for route 71/1sh), not one direction.
So for each direction we cut out its LEG: the stretch of the loop that runs from
the vertex nearest the first stop to the vertex nearest the last stop, going
forward along the loop. This needs no route-specific rule. The stop list comes
from route tracking, so stops and buses are in the same ID system.

Checks before a leg is trusted (otherwise progress is simply not shown):
  * every stop is within 150 m of the leg,
  * stops follow each other along the leg (no jumping backwards),
  * the leg is 0.85 to 1.35 times the distance AMC states for the route
    (on 71/1sh the shape is about 5 % longer).

Observed on 71/1sh: stops and buses sit 40 to 70 m beside the line, on one side,
so "on the route" means within 100 m.
"""

from __future__ import annotations

import bisect
import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

EARTH_M = 6371008.8
ON_ROUTE_M = 100.0  # a bus farther than this from the leg is "off route"
END_ZONE_M = 150.0  # within this of the first/last stop counts as at the start / arrived
MAX_STOP_OFFSET_M = 150.0


def _xy(lat: float, lon: float, lat0: float) -> tuple[float, float]:
    """Flat map coordinates in metres, good for a city-sized area."""
    return math.radians(lon) * EARTH_M * math.cos(math.radians(lat0)), math.radians(lat) * EARTH_M


def distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Straight-line distance between two GPS points in metres."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 2 * EARTH_M * math.asin(math.sqrt(a))


def _angle_diff(a: float, b: float) -> float:
    d = abs(a - b) % 360
    return 360 - d if d > 180 else d


@dataclass(slots=True)
class Progress:
    pct: float  # 0 to 100, along the leg
    arc_m: float  # metres from the start of the leg
    off_m: float  # metres from the leg line
    state: str  # "at start" | "en route" | "arrived" | "off route"
    prev_stop: str | None
    next_stop: str | None
    to_next_m: float | None
    bearing: float  # direction of the route at the bus, degrees from north


class Leg:
    """One direction of a route as a line, with its stops placed along it."""

    def __init__(self) -> None:
        self.ok = False
        self.note = ""
        self.length_m = 0.0
        self.latlon: list[tuple[float, float]] = []  # the leg's points, for drawing
        self.stops: list[tuple[str, float, float, float]] = []  # name, lat, lon, arc_m
        self._lat0 = 0.0
        self._pts: list[tuple[float, float]] = []
        self._cum: list[float] = []
        self._cache: dict[tuple[float, float], Progress] = {}

    # ---- building ----

    @classmethod
    def bad(cls, note: str) -> Leg:
        leg = cls()
        leg.note = note
        return leg

    @classmethod
    def build(cls, shape: Sequence[tuple[float, float]], stops: Sequence[Any]) -> Leg:
        """shape: (lat, lon) points. stops: objects with .name .lat .lon .km, in route order."""
        if len(shape) < 2 or len(stops) < 2:
            return cls.bad("not enough shape points or stops")
        lat0 = sum(s.lat for s in stops) / len(stops)
        pts = [_xy(la, lo, lat0) for la, lo in shape]
        first = _xy(stops[0].lat, stops[0].lon, lat0)
        last = _xy(stops[-1].lat, stops[-1].lon, lat0)

        def nearest(q: tuple[float, float]) -> int:
            return min(range(len(pts)), key=lambda i: (pts[i][0] - q[0]) ** 2 + (pts[i][1] - q[1]) ** 2)

        i0, i1 = nearest(first), nearest(last)
        if i0 == i1:
            return cls.bad("first and last stop are at the same point of the shape")
        closed = math.dist(pts[0], pts[-1]) < 100
        if i0 < i1:
            idx = list(range(i0, i1 + 1))
        elif closed:
            idx = list(range(i0, len(pts))) + list(range(1, i1 + 1))  # forward, around the loop
        else:
            return cls.bad("the shape runs the other way from the stops")

        leg = cls()
        leg._lat0 = lat0
        leg.latlon = [shape[i] for i in idx]
        leg._pts = [pts[i] for i in idx]
        cum = [0.0]
        for a, b in zip(leg._pts, leg._pts[1:], strict=False):
            cum.append(cum[-1] + math.dist(a, b))
        leg._cum = cum
        leg.length_m = cum[-1]
        if leg.length_m < 200:
            return cls.bad("leg is shorter than 200 m")

        arcs, offsets = [], []
        for s in stops:
            off, arc, _ = leg.snap(s.lat, s.lon)
            arcs.append(arc)
            offsets.append(off)
        leg.stops = [(s.name, s.lat, s.lon, a) for s, a in zip(stops, arcs, strict=True)]

        if max(offsets) > MAX_STOP_OFFSET_M:
            leg.note = f"stops are up to {max(offsets):.0f} m from the shape"
            return leg
        if any(b < a - 30 for a, b in zip(arcs, arcs[1:], strict=False)):
            leg.note = "stops do not follow each other along the shape"
            return leg
        km = stops[-1].km
        if km and not 0.85 <= leg.length_m / (km * 1000) <= 1.35:
            leg.note = f"shape length {leg.length_m / 1000:.1f} km does not fit AMC's {km} km"
            return leg
        leg.ok = True
        return leg

    # ---- using ----

    def to_xy(self, lat: float, lon: float) -> tuple[float, float]:
        """Metres east and north on the same flat map the leg uses (for drawing)."""
        return _xy(lat, lon, self._lat0)

    def bounds(self) -> tuple[float, float, float, float]:
        """(min x, min y, max x, max y) of the leg, in metres."""
        xs = [p[0] for p in self._pts]
        ys = [p[1] for p in self._pts]
        return min(xs), min(ys), max(xs), max(ys)

    def snap(self, lat: float, lon: float) -> tuple[float, float, float]:
        """(distance to the line in m, metres along the leg, route bearing there in degrees)."""
        qx, qy = _xy(lat, lon, self._lat0)
        best = (math.inf, 0.0, 0)
        pts = self._pts
        for i in range(len(pts) - 1):
            ax, ay = pts[i]
            dx, dy = pts[i + 1][0] - ax, pts[i + 1][1] - ay
            l2 = dx * dx + dy * dy
            t = 0.0 if l2 == 0 else max(0.0, min(1.0, ((qx - ax) * dx + (qy - ay) * dy) / l2))
            d = math.hypot(qx - (ax + t * dx), qy - (ay + t * dy))
            if d < best[0]:
                best = (d, self._cum[i] + t * math.sqrt(l2), i)
        i = best[2]
        dx, dy = pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1]
        return best[0], best[1], math.degrees(math.atan2(dx, dy)) % 360

    def progress(self, lat: float, lon: float) -> Progress | None:
        """None when this leg is not trusted."""
        if not self.ok:
            return None
        key = (round(lat, 5), round(lon, 5))
        hit = self._cache.get(key)
        if hit is not None:
            return hit
        off, arc, bearing = self.snap(lat, lon)
        if off > ON_ROUTE_M:
            state = "off route"
        elif arc <= END_ZONE_M:
            state = "at start"
        elif self.length_m - arc <= END_ZONE_M:
            state = "arrived"
        else:
            state = "en route"
        arcs = [s[3] for s in self.stops]
        k = bisect.bisect_right(arcs, arc)  # stops 0..k-1 are behind the bus
        result = Progress(
            pct=100 * arc / self.length_m,
            arc_m=arc,
            off_m=off,
            state=state,
            prev_stop=self.stops[k - 1][0] if k > 0 else None,
            next_stop=self.stops[k][0] if k < len(self.stops) else None,
            to_next_m=arcs[k] - arc if k < len(arcs) else None,
            bearing=bearing,
        )
        if len(self._cache) > 500:
            self._cache.clear()
        self._cache[key] = result
        return result

    def heading_fits(self, progress: Progress, heading: float | None) -> bool | None:
        """Does the bus point the way this leg runs? None when the GPS gives no heading."""
        if heading is None:
            return None
        return _angle_diff(heading, progress.bearing) <= 90
