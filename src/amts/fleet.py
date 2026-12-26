"""Which buses have ever been seen on which route.

AMC gives no list of the buses of a route; route tracking shows only buses that
have an active trip right now. So we build the list ourselves: every time a
screen shows a bus on a route we note it here. Nothing extra is requested from
the server for this.

One row per (route, bus). A bus seen on a second route just gets a second row, so
nothing is lost and nothing is guessed: ``routes_of`` shows where a bus has been
and when. "Seen" is a sighting, not proof that the bus belongs to the route.

The route is the base number AMC shows in route tracking and on the stop board
("71/1sh"). Plates are matched without dashes and case ("ABAC-66" = "abac66").

Stored in ``data/fleet.db`` (SQLite, part of Python). ``amts fleet`` prints it,
``amts fleet --csv file.csv`` exports it.
"""

from __future__ import annotations

import csv
import re
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from amts.api import IST

SCHEMA = """
CREATE TABLE IF NOT EXISTS sightings (
    route_no   TEXT NOT NULL,
    regno_key  TEXT NOT NULL,
    regno      TEXT NOT NULL,
    vehicle_id INTEGER,
    first_seen TEXT NOT NULL,
    last_seen  TEXT NOT NULL,
    times_seen INTEGER NOT NULL DEFAULT 1,
    source     TEXT NOT NULL,
    PRIMARY KEY (route_no, regno_key)
);
CREATE TABLE IF NOT EXISTS fixes (          -- GPS positions of buses we asked about one by one, to tell moving from parked
    regno_key TEXT NOT NULL,
    gps_time  TEXT NOT NULL,
    lat       REAL NOT NULL,
    lon       REAL NOT NULL,
    PRIMARY KEY (regno_key, gps_time)
);
CREATE TABLE IF NOT EXISTS last_trip (      -- the last position a bus had WHILE listed in route tracking
    regno_key TEXT PRIMARY KEY,
    regno     TEXT NOT NULL,
    route_no  TEXT NOT NULL,
    route_id  INTEGER,
    to_name   TEXT NOT NULL,
    lat       REAL NOT NULL,
    lon       REAL NOT NULL,
    gps_time  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS assumed (        -- OUR guess of a route and direction for a bus that has no trip; never real data
    regno_key   TEXT PRIMARY KEY,
    regno       TEXT NOT NULL,
    route_no    TEXT NOT NULL,
    route_id    INTEGER,
    to_name     TEXT NOT NULL,
    state       TEXT NOT NULL,
    basis       TEXT NOT NULL,
    pct         REAL,
    gps_time    TEXT NOT NULL,
    assigned_at TEXT NOT NULL
)
"""


def plate_key(regno: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", regno.lower())


def base_route_no(route_no: str) -> str:
    """'71/1sh-D' -> '71/1sh', '103-U-GS' -> '103'. Already-base numbers are unchanged."""
    return re.sub(r"-(D|U)(-.*)?$", "", route_no.strip(), flags=re.IGNORECASE)


@dataclass(slots=True)
class Sighting:
    route_no: str
    regno: str
    vehicle_id: int | None
    first_seen: str
    last_seen: str
    times_seen: int
    source: str


@dataclass(slots=True)
class TripFix:
    regno: str
    route_no: str
    route_id: int | None
    to_name: str
    lat: float
    lon: float
    gps_time: str


@dataclass(slots=True)
class Assumed:
    regno: str
    route_no: str
    route_id: int | None
    to_name: str  # "" when the direction is not known
    state: str
    basis: str
    pct: float | None
    gps_time: str
    assigned_at: str


def _now() -> str:
    return datetime.now(IST).isoformat(timespec="seconds")


class Fleet:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.error: str | None = None  # set if the file can not be used; the screen keeps working

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(self.path, timeout=5)
        con.executescript(SCHEMA)
        return con

    def record(self, sightings: Iterable[tuple[str, str, int | None]], source: str, when: str | None = None) -> None:
        """sightings: (route number, plate, vehicle id or None). Never raises."""
        when = when or _now()
        rows = [(base_route_no(r), plate_key(p), p.strip(), v) for r, p, v in sightings if r.strip() and plate_key(p)]
        if not rows:
            return
        try:
            with self._connect() as con:
                con.executemany(
                    """INSERT INTO sightings (route_no, regno_key, regno, vehicle_id, first_seen, last_seen, times_seen, source)
                       VALUES (?, ?, ?, ?, ?, ?, 1, ?)
                       ON CONFLICT(route_no, regno_key) DO UPDATE SET
                           regno = excluded.regno,
                           vehicle_id = COALESCE(excluded.vehicle_id, vehicle_id),
                           last_seen = excluded.last_seen,
                           times_seen = times_seen + 1,
                           source = excluded.source""",
                    [(r, k, p, v, when, when, source) for r, k, p, v in rows],
                )
            self.error = None
        except sqlite3.Error as exc:
            self.error = str(exc)

    def _query(self, sql: str, args: tuple = ()) -> list[Sighting]:
        try:
            with self._connect() as con:
                rows = con.execute(sql, args).fetchall()
            self.error = None
        except sqlite3.Error as exc:
            self.error = str(exc)
            return []
        return [Sighting(*r) for r in rows]

    _COLS = "route_no, regno, vehicle_id, first_seen, last_seen, times_seen, source"

    def buses_of(self, route_no: str) -> list[Sighting]:
        return self._query(
            f"SELECT {self._COLS} FROM sightings WHERE route_no = ? ORDER BY regno_key", (base_route_no(route_no),)
        )

    def routes_of(self, regno: str) -> list[Sighting]:
        """Every route this bus has been seen on, most recent first."""
        return self._query(
            f"SELECT {self._COLS} FROM sightings WHERE regno_key = ? ORDER BY last_seen DESC", (plate_key(regno),)
        )

    def all(self) -> list[Sighting]:
        return self._query(f"SELECT {self._COLS} FROM sightings ORDER BY route_no, regno_key")

    # ---- positions, last trip, assumptions (all best-effort: a broken file never stops the screen) ----

    def _run(self, fn):
        try:
            with self._connect() as con:
                out = fn(con)
            self.error = None
            return out
        except sqlite3.Error as exc:
            self.error = str(exc)
            return None

    def record_fix(self, regno: str, gps_time: str, lat: float, lon: float) -> None:
        key = plate_key(regno)
        if not key:
            return

        def go(con):
            con.execute("INSERT OR IGNORE INTO fixes VALUES (?, ?, ?, ?)", (key, gps_time, lat, lon))
            con.execute(  # keep the newest 50 per bus
                "DELETE FROM fixes WHERE regno_key = ? AND gps_time < "
                "(SELECT gps_time FROM fixes WHERE regno_key = ? ORDER BY gps_time DESC LIMIT 1 OFFSET 49)",
                (key, key),
            )

        self._run(go)

    def fixes_before(self, regno: str, gps_time: str, limit: int = 12) -> list[tuple[str, float, float]]:
        """Earlier positions of this bus, newest first: (gps time, lat, lon)."""
        rows = self._run(
            lambda con: con.execute(
                "SELECT gps_time, lat, lon FROM fixes WHERE regno_key = ? AND gps_time < ? ORDER BY gps_time DESC LIMIT ?",
                (plate_key(regno), gps_time, limit),
            ).fetchall()
        )
        return list(rows or [])

    def record_trip_fixes(self, fixes: Iterable[TripFix]) -> None:
        rows = [
            (plate_key(f.regno), f.regno, base_route_no(f.route_no), f.route_id, f.to_name, f.lat, f.lon, f.gps_time)
            for f in fixes
        ]
        rows = [r for r in rows if r[0]]
        if not rows:
            return

        def go(con):
            con.executemany(
                """INSERT INTO last_trip VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(regno_key) DO UPDATE SET regno=excluded.regno, route_no=excluded.route_no,
                       route_id=excluded.route_id, to_name=excluded.to_name, lat=excluded.lat, lon=excluded.lon,
                       gps_time=excluded.gps_time
                   WHERE excluded.gps_time >= last_trip.gps_time""",
                rows,
            )

        self._run(go)

    def last_trip(self, regno: str) -> TripFix | None:
        row = self._run(
            lambda con: con.execute(
                "SELECT regno, route_no, route_id, to_name, lat, lon, gps_time FROM last_trip WHERE regno_key = ?",
                (plate_key(regno),),
            ).fetchone()
        )
        return TripFix(*row) if row else None

    def set_assumed(self, a: Assumed) -> None:
        self._run(
            lambda con: con.execute(
                "INSERT OR REPLACE INTO assumed VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (plate_key(a.regno), a.regno, base_route_no(a.route_no), a.route_id, a.to_name, a.state, a.basis,
                 a.pct, a.gps_time, a.assigned_at),
            )
        )  # fmt: skip

    def assumed_for(self, regno: str) -> Assumed | None:
        row = self._run(
            lambda con: con.execute(
                "SELECT regno, route_no, route_id, to_name, state, basis, pct, gps_time, assigned_at "
                "FROM assumed WHERE regno_key = ?",
                (plate_key(regno),),
            ).fetchone()
        )
        return Assumed(*row) if row else None

    def clear_assumed(self, regnos: Iterable[str]) -> None:
        keys = [(plate_key(r),) for r in regnos if plate_key(r)]
        if keys:
            self._run(lambda con: con.executemany("DELETE FROM assumed WHERE regno_key = ?", keys))

    def recent_routes(self, since_iso: str) -> set[str]:
        """Route numbers with a sighting at or after this time (ISO text, Indian time)."""
        rows = self._run(
            lambda con: con.execute(
                "SELECT DISTINCT route_no FROM sightings WHERE last_seen >= ?", (since_iso,)
            ).fetchall()
        )
        return {r[0] for r in rows or []}

    def export_csv(self, path: Path) -> int:
        rows = self.all()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["route_no", "regno", "vehicle_id", "first_seen", "last_seen", "times_seen", "source"])
            for s in rows:
                w.writerow([s.route_no, s.regno, s.vehicle_id or "", s.first_seen, s.last_seen, s.times_seen, s.source])
        return len(rows)


def record_live_route(fleet: Fleet, view, source: str = "route") -> set[str]:
    """Remember every bus a route answer lists (registry, last listed position) and drop guesses about them.

    Returns the plate keys of the listed buses. Used by the explorer and by the collector.
    """
    listed = [(d, b) for d in view.directions for b in d.buses]
    keys = {plate_key(b.number) for _, b in listed}
    if not view.route_no or not listed:
        return keys
    fleet.record([(view.route_no, b.number, b.vehicle_id) for _, b in listed], source)
    fleet.record_trip_fixes(
        TripFix(b.number, view.route_no, d.route_id, d.to, b.lat, b.lon, b.last_refresh.isoformat(timespec="seconds"))
        for d, b in listed
        if b.lat is not None and b.lon is not None and b.last_refresh is not None
    )
    fleet.clear_assumed([b.number for _, b in listed])  # real data wins over our guesses
    return keys


IDLE_LOG_HEADER = [
    "checked_at", "route_no", "regno", "has_trip", "trip_route_no", "gps_time", "lat", "lon", "heading",
    "state", "motion", "moved_m", "assumed", "assumed_to", "basis", "off_route_m", "progress_pct", "text", "location",
]  # fmt: skip


def log_idle(path: Path, row: list) -> None:
    """Append one line to the idle-check log (for later study). Never raises.

    An older log with different columns is moved to ``<name>_old.csv`` first, so columns never mix.
    """
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            with path.open(encoding="utf-8", newline="") as f:
                first = f.readline().strip()
            if first != ",".join(IDLE_LOG_HEADER):
                old = path.with_name(path.stem + "_old" + path.suffix)
                n = 1
                while old.exists():
                    n += 1
                    old = path.with_name(f"{path.stem}_old{n}{path.suffix}")
                path.rename(old)
        new = not path.exists()
        with path.open("a", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            if new:
                w.writerow(IDLE_LOG_HEADER)
            w.writerow(row)
    except OSError:
        pass
