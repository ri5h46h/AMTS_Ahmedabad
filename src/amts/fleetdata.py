"""The latest position of every bus, read from the collector's CSV of today (data/positions/<date>.csv.gz).

The explorer does not ask the server for the whole fleet (there is no such call). It shows what the
collector has saved. This file only READS. It never writes and never asks the server for anything.

The file only grows by whole gzip blocks, so we remember how many bytes we used and decode just the new complete
blocks each time. A block still being written (or cut by a crash) is left until it is complete.
"""

from __future__ import annotations

import csv
import io
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from amts import gzcsv
from amts.api import IST
from amts.fleet import plate_key

MIN_READ_GAP_S = 2.0
COLLECTOR_STOPPED_S = 180  # the file has not grown for this long: the collector is probably not running


@dataclass(slots=True)
class FleetBus:
    regno: str
    vehicle_id: int | None
    route: str  # route of the trip; "" when the bus has no trip
    last_route: str  # where the registry saw it last
    to: str  # direction: the final stop
    lat: float
    lon: float
    heading: float | None
    gps_time: datetime
    fetched_at: datetime
    source: str  # "route" (listed by route tracking) or "vehicle" (asked about by itself)
    has_trip: bool
    flag: str
    service: str

    def age(self, now: datetime) -> float:
        return (now - self.gps_time).total_seconds()


def _float(text: str | None) -> float | None:
    try:
        return float(text) if text not in (None, "") else None
    except ValueError:
        return None


class PositionFeed:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.buses: dict[str, FleetBus] = {}
        self.day = ""
        self.rows_read = 0
        self.error = ""
        self.path: Path | None = None
        self.mtime = 0.0
        self._offset = 0
        self._header: list[str] | None = None
        self._last_read = 0.0

    def refresh(self, now: datetime | None = None, force: bool = False) -> None:
        """Read the lines added since last time (at most every couple of seconds). Never raises."""
        t = time.time()
        if not force and t - self._last_read < MIN_READ_GAP_S:
            return
        self._last_read = t
        now = now or datetime.now(IST)
        day = now.strftime("%Y-%m-%d")
        if day != self.day:
            self.day, self.buses, self.rows_read, self._offset, self._header, self.error = day, {}, 0, 0, None, ""
        self.path = self.directory / f"{day}.csv.gz"
        try:
            stat = self.path.stat()
        except OSError:
            self.mtime = 0.0
            return
        self.mtime = stat.st_mtime
        if stat.st_size < self._offset:  # the file was replaced (for example moved aside): start again
            self.buses, self.rows_read, self._offset, self._header = {}, 0, 0, None
        if stat.st_size == self._offset:
            return
        try:
            with self.path.open("rb") as f:
                f.seek(self._offset)
                chunk = f.read()
        except OSError as exc:
            self.error = str(exc)
            return
        blocks, used, damaged = gzcsv.split_blocks(chunk)
        if damaged:
            self.error = "the file is not readable gzip (the collector moves a damaged file aside when it restarts)"
            return
        self._offset += used
        rows = csv.reader(io.StringIO(b"".join(blocks).decode("utf-8", errors="replace"), newline=""))
        for row in rows:
            if not row:
                continue
            if self._header is None:
                self._header = row
                continue
            self._take(dict(zip(self._header, row, strict=False)))
        self.error = ""

    def _take(self, r: dict[str, str]) -> None:
        lat, lon = _float(r.get("lat")), _float(r.get("lon"))
        try:
            gps = datetime.fromisoformat(r["gps_time"])
            fetched = datetime.fromisoformat(r["fetched_at"])
        except (KeyError, ValueError):
            return
        regno = r.get("regno", "").strip()
        if lat is None or lon is None or not regno:
            return
        self.rows_read += 1
        key = plate_key(regno)
        old = self.buses.get(key)
        if old is not None and gps < old.gps_time:
            return
        try:
            vid = int(r["vehicle_id"]) if r.get("vehicle_id") else None
        except ValueError:
            vid = None
        has_trip = r.get("has_trip", "1") != "0"  # files from before this column existed were all route rows
        self.buses[key] = FleetBus(
            regno=regno, vehicle_id=vid, route=r.get("route", ""), last_route=r.get("last_route", "") or r.get("route", ""),
            to=r.get("to", ""), lat=lat, lon=lon, heading=_float(r.get("heading")), gps_time=gps, fetched_at=fetched,
            source=r.get("source", "route") or "route", has_trip=has_trip, flag=r.get("flag", ""), service=r.get("service", ""),
        )  # fmt: skip

    # ---- what the screens ask ----

    def snapshot(self) -> list[FleetBus]:
        return list(self.buses.values())

    def file_age_s(self) -> float | None:
        """Seconds since the file last grew, or None when there is no file today."""
        return None if not self.mtime else max(0.0, time.time() - self.mtime)

    def collector_seems_stopped(self) -> bool:
        age = self.file_age_s()
        return age is not None and age > COLLECTOR_STOPPED_S


__all__ = ["COLLECTOR_STOPPED_S", "FleetBus", "PositionFeed"]
