"""The saved days: what the collector has written to data/positions/ and data/health/.

This file only READS. It never writes and never asks the server for anything. A day is summarised once and the
summary is remembered until the file changes (size or modification time), so the History tab stays quick even
with many days. Today's file grows all the time, so it is read again when it has grown.
"""

from __future__ import annotations

import re
import threading
from collections import Counter
from pathlib import Path
from typing import Any

from amts import gzcsv
from amts.fleet import plate_key

DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
FILE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.csv\.gz$")
TRAIL_MAX = 3000


def valid_day(day: str) -> bool:
    return bool(DAY_RE.match(day or ""))


def _float(text: str | None) -> float | None:
    try:
        return float(text) if text not in (None, "") else None
    except ValueError:
        return None


def _int(text: str | None) -> int:
    try:
        return int(float(text)) if text not in (None, "") else 0
    except ValueError:
        return 0


class History:
    def __init__(self, root: Path) -> None:
        self.root = root  # the data directory
        self._cache: dict[tuple[str, ...], tuple[tuple[int, float] | None, Any]] = {}
        self._lock = threading.Lock()

    # ---- files ----

    def path(self, kind: str, day: str) -> Path:
        return self.root / kind / f"{day}.csv.gz"

    def day_names(self) -> list[str]:
        """Days that have a positions file, newest first."""
        folder = self.root / "positions"
        try:
            names = [m.group(1) for p in folder.iterdir() if (m := FILE_RE.match(p.name))]
        except OSError:
            return []
        return sorted(names, reverse=True)

    def _stamp(self, path: Path) -> tuple[int, float] | None:
        try:
            st = path.stat()
        except OSError:
            return None
        return st.st_size, st.st_mtime

    def _read(self, kind: str, day: str) -> tuple[list[dict[str, str]], bool, int]:
        """(rows, cut, file size). Cached by the file's size and time."""
        path = self.path(kind, day)
        stamp = self._stamp(path)
        if stamp is None:
            return [], False, 0
        key = ("rows", kind, day)
        with self._lock:
            hit = self._cache.get(key)
            if hit and hit[0] == stamp:
                rows, cut = hit[1]
                return rows, cut, stamp[0]
        try:
            rows, cut = gzcsv.read_dicts(path.read_bytes())
        except OSError:
            return [], False, 0
        with self._lock:
            # keep only the two newest parsed files: raw rows are big, the summaries are small
            parsed = [k for k in self._cache if k[0] == "rows" and k != key]
            while len(parsed) >= 2:
                self._cache.pop(parsed.pop(0), None)
            self._cache[key] = (stamp, (rows, cut))
        return rows, cut, stamp[0]

    # ---- summaries ----

    def days(self) -> list[dict[str, Any]]:
        return [self.summary(d) for d in self.day_names()]

    def summary(self, day: str) -> dict[str, Any]:
        """Small numbers about one day (cheap enough for a list of days)."""
        stamp = self._stamp(self.path("positions", day))
        key = ("summary", day)
        with self._lock:
            hit = self._cache.get(key)
            if hit and hit[0] == stamp:
                return hit[1]
        rows, cut, size = self._read("positions", day)
        buses = {plate_key(r.get("regno", "")) for r in rows if r.get("regno")}
        routes = {r["route"] for r in rows if r.get("route")}
        fetched = sorted(r["fetched_at"] for r in rows if r.get("fetched_at"))
        out = {
            "day": day,
            "rows": len(rows),
            "buses": len(buses),
            "routes": len(routes),
            "idle_rows": sum(1 for r in rows if r.get("has_trip") == "0"),
            "flagged_rows": sum(1 for r in rows if r.get("flag")),
            "first": fetched[0][11:19] if fetched else "",
            "last": fetched[-1][11:19] if fetched else "",
            "size_bytes": size,
            "cut": cut,
            "has_health": self._stamp(self.path("health", day)) is not None,
        }
        with self._lock:
            self._cache[key] = (stamp, out)
        return out

    def day(self, day: str) -> dict[str, Any]:
        """Everything the History tab shows for one day."""
        rows, cut, size = self._read("positions", day)
        if not rows:
            return {"found": False, "day": day}
        hours = [0] * 24
        hour_buses: list[set[str]] = [set() for _ in range(24)]
        by_route: dict[str, dict[str, Any]] = {}
        flags: Counter[str] = Counter()
        sources: Counter[str] = Counter()
        for r in rows:
            fetched = r.get("fetched_at", "")
            hour = _int(fetched[11:13]) if len(fetched) >= 13 else 0
            key = plate_key(r.get("regno", ""))
            if 0 <= hour < 24:
                hours[hour] += 1
                hour_buses[hour].add(key)
            route = r.get("route") or ("(no trip)" if r.get("has_trip") == "0" else "(unknown)")
            slot = by_route.setdefault(route, {"route": route, "rows": 0, "buses": set(), "last": ""})
            slot["rows"] += 1
            slot["buses"].add(key)
            slot["last"] = max(slot["last"], fetched[11:19])
            if r.get("flag"):
                flags[r["flag"]] += 1
            sources[r.get("source") or "route"] += 1
        routes = sorted(
            ({**v, "buses": len(v["buses"])} for v in by_route.values()), key=lambda v: (-v["rows"], v["route"])
        )
        return {
            "found": True,
            "day": day,
            "rows": len(rows),
            "buses": len({plate_key(r.get("regno", "")) for r in rows}),
            "size_bytes": size,
            "cut": cut,
            "hours": [{"hour": h, "rows": hours[h], "buses": len(hour_buses[h])} for h in range(24)],
            "routes": routes,
            "flags": dict(flags),
            "sources": dict(sources),
            "health": self.health(day),
        }

    def health(self, day: str) -> dict[str, Any] | None:
        rows, _cut, _size = self._read("health", day)
        if not rows:
            return None
        results: Counter[str] = Counter(r.get("result", "") for r in rows)
        seconds = [s for r in rows if (s := _float(r.get("seconds"))) is not None]
        kinds: Counter[str] = Counter(r.get("kind") or "route" for r in rows)
        return {
            "requests": len(rows),
            "results": dict(results),
            "kinds": dict(kinds),
            "avg_seconds": round(sum(seconds) / len(seconds), 2) if seconds else None,
            "max_seconds": round(max(seconds), 2) if seconds else None,
            "megabytes": round(sum(_int(r.get("bytes")) for r in rows) / 1e6, 1),
            "saved": sum(_int(r.get("saved")) for r in rows),
            "duplicate": sum(_int(r.get("duplicate")) for r in rows),
            "stale": sum(_int(r.get("stale")) for r in rows),
            "gps_jump": sum(_int(r.get("gps_jump")) for r in rows),
        }

    def trail(self, regno: str, day: str) -> dict[str, Any]:
        """Every saved fix of one bus on one day, oldest first (at most the newest TRAIL_MAX)."""
        rows, _cut, _size = self._read("positions", day)
        key = plate_key(regno)
        pts = []
        for r in rows:
            if plate_key(r.get("regno", "")) != key:
                continue
            lat, lon = _float(r.get("lat")), _float(r.get("lon"))
            if lat is None or lon is None:
                continue
            pts.append(
                {
                    "gps_time": r.get("gps_time", ""),
                    "lat": lat,
                    "lon": lon,
                    "route": r.get("route", ""),
                    "to": r.get("to", ""),
                    "has_trip": r.get("has_trip") != "0",
                    "flag": r.get("flag", ""),
                    "source": r.get("source", ""),
                    "speed_kmh": _float(r.get("speed_calc_kmh")),
                }
            )
        pts.sort(key=lambda p: p["gps_time"])
        total = len(pts)
        return {"regno": regno, "day": day, "total": total, "cut": total > TRAIL_MAX, "points": pts[-TRAIL_MAX:]}
