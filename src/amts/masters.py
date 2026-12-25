"""The saved "master" lists: routes, stations, vehicles (and three small ones).

They change rarely, so we download them, keep a copy in ``data/masters/`` and
search that copy. The rules:

* A new download replaces the saved file ONLY if it looks sane
  (success flag true, a list, not empty, not less than half of the old size).
  If the server is down or sends rubbish, the old file stays and we say so.
* The files are written whole (temp file, then rename), so a crash can not leave
  half a file behind.
* ``meta.json`` remembers when each file was last fetched and the last error.
"""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from amts.api import IST, AmtsClient, ApiError, Envelope, parse_route_shape

# name -> how to download it. Every one of them keeps its list under "data".
MASTER_CALLS: dict[str, Callable[[AmtsClient], Envelope]] = {
    "routes": lambda c: c.routes(),
    "stations": lambda c: c.stations(),
    "vehicles": lambda c: c.vehicles(),
    "config": lambda c: c.config_list(),
    "schedule_types": lambda c: c.schedule_types(),
    "service_types": lambda c: c.service_types(),
}

SHRINK_LIMIT = 0.5  # a new list smaller than half the old one is rejected


def default_data_dir() -> Path:
    """AMTS_DATA_DIR if set, else <repo>/data, else ~/.amts (when not run from a repo)."""
    env = os.environ.get("AMTS_DATA_DIR")
    if env:
        return Path(env).expanduser()
    repo = Path(__file__).resolve().parents[2]
    if (repo / "pyproject.toml").exists():
        return repo / "data"
    return Path.home() / ".amts"


def _write_json(path: Path, body: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(body, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def norm(text: str) -> str:
    """Lowercase letters and digits only, so 'ABAC-64', 'abac 64' and 'ABAC64' all match."""
    return re.sub(r"[^a-z0-9]+", "", text.lower())


@dataclass(slots=True)
class RefreshResult:
    name: str
    status: str  # "updated" | "fresh" | "kept old" | "failed"
    rows: int | None
    message: str
    seconds: float = 0.0


class Masters:
    """The saved lists, loaded into memory."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = (root or default_data_dir()) / "masters"
        self._rows: dict[str, list[dict[str, Any]]] = {}
        self._route_index: list[tuple[str, str, str, dict[str, Any]]] = []
        self._station_index: list[tuple[str, str, str, dict[str, Any]]] = []
        self._vehicle_index: list[tuple[str, dict[str, Any]]] = []
        self.meta: dict[str, dict[str, Any]] = _read_json(self.root / "meta.json") or {}

    # ---- loading ----

    def load(self) -> Masters:
        for name in MASTER_CALLS:
            self._load_one(name)
        return self

    def _load_one(self, name: str) -> None:
        body = _read_json(self.root / f"{name}.json")
        rows = body.get("data") if isinstance(body, dict) else None
        # Keys are lowercase in the master files seen so far; fall back to any "data" spelling.
        if rows is None and isinstance(body, dict):
            rows = next((v for k, v in body.items() if k.lower() == "data"), None)
        self._rows[name] = [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []
        if name == "routes":
            self._route_index = [
                (
                    _s(r.get("strRouteNo")).lower().replace(" ", ""),
                    norm(_s(r.get("strRouteNo"))),
                    norm(f"{_s(r.get('strRouteName'))} {_s(r.get('strFromStation'))} {_s(r.get('strToStation'))}"),
                    r,
                )
                for r in self._rows[name]
            ]
        elif name == "stations":
            self._station_index = [
                (norm(_s(r.get("displaysationname"))), norm(_s(r.get("sationname"))), _s(r.get("stationCode")), r)
                for r in self._rows[name]
            ]
        elif name == "vehicles":
            self._vehicle_index = [(norm(_s(r.get("vehicleregno"))), r) for r in self._rows[name]]

    def rows(self, name: str) -> list[dict[str, Any]]:
        return self._rows.get(name, [])

    def count(self, name: str) -> int:
        return len(self.rows(name))

    # ---- age ----

    def fetched_at(self, name: str) -> datetime | None:
        text = self.meta.get(name, {}).get("fetched_at")
        try:
            return datetime.fromisoformat(text) if text else None
        except ValueError:
            return None

    def age_seconds(self, name: str) -> float | None:
        then = self.fetched_at(name)
        return None if then is None else (datetime.now(IST) - then).total_seconds()

    def is_stale(self, name: str, max_age_s: float) -> bool:
        age = self.age_seconds(name)
        return age is None or age > max_age_s or not self.rows(name)

    # ---- searching (used by the screen) ----

    def search_routes(self, query: str, limit: int = 300) -> list[dict[str, Any]]:
        raw = query.lower().replace(" ", "")
        q = norm(query)
        if not q:
            return []
        scored = []
        for raw_no, no, text, row in self._route_index:
            if raw_no.startswith(raw):
                score = 0
            elif no.startswith(q):
                score = 1
            elif q in no:
                score = 2
            elif q in text:
                score = 3
            else:
                continue
            scored.append((score, _natural(raw_no), row))
        scored.sort(key=lambda t: (t[0], t[1]))
        return [row for _, _, row in scored[:limit]]

    def search_stations(self, query: str, limit: int = 300) -> list[dict[str, Any]]:
        """Exact name or code first, then names that start with the text, then names containing it."""
        q = norm(query)
        if not q:
            return []
        scored = []
        for shown, alt, code, row in self._station_index:
            if q == str(row.get("stationid")) or q == norm(code) or q in (shown, alt):
                score = 0
            elif shown.startswith(q) or alt.startswith(q):
                score = 1
            elif q in shown or q in alt:
                score = 2
            else:
                continue
            scored.append((score, len(shown), shown, row))
        scored.sort(key=lambda t: t[:3])
        return [row for *_, row in scored[:limit]]

    def search_vehicles(self, query: str, limit: int = 300) -> list[dict[str, Any]]:
        q = norm(query)
        if not q:
            return []
        scored = []
        for reg, row in self._vehicle_index:
            if reg.startswith(q):
                score = 0
            elif q in reg:
                score = 1
            else:
                continue
            scored.append((score, reg, row))
        scored.sort(key=lambda t: (t[0], t[1]))
        return [row for _, _, row in scored[:limit]]

    def find_vehicle(self, regno: str) -> dict[str, Any] | None:
        q = norm(regno)
        return next((row for reg, row in self._vehicle_index if reg == q), None)

    def find_route(self, route_id: int | str) -> dict[str, Any] | None:
        return next((r for *_, r in self._route_index if str(r.get("strRouteId")) == str(route_id)), None)

    # ---- downloading ----

    def refresh_one(self, client: AmtsClient, name: str) -> RefreshResult:
        started = time.monotonic()
        old_count = self.count(name)
        had_old = old_count > 0
        attempt = datetime.now(IST).isoformat(timespec="seconds")
        try:
            env = MASTER_CALLS[name](client).require_ok()
            rows = env.rows("data")
            if not rows:
                raise ApiError("server sent an empty list")
            if old_count and len(rows) < old_count * SHRINK_LIMIT:
                raise ApiError(f"new list is much smaller ({len(rows)} rows, was {old_count})")
        except ApiError as exc:
            self._remember(name, attempt, error=str(exc))
            return RefreshResult(
                name,
                "kept old" if had_old else "failed",
                old_count or None,
                str(exc),
                time.monotonic() - started,
            )
        _write_json(self.root / f"{name}.json", env.raw)
        self._load_one(name)
        self._remember(name, attempt, rows=len(rows), fetched_at=attempt)
        return RefreshResult(name, "updated", len(rows), "ok", time.monotonic() - started)

    def refresh_all(
        self,
        client: AmtsClient,
        *,
        force: bool = False,
        max_age_s: float = 6 * 3600,
        on_result: Callable[[RefreshResult], None] | None = None,
    ) -> list[RefreshResult]:
        results = []
        for name in MASTER_CALLS:
            if not force and not self.is_stale(name, max_age_s):
                result = RefreshResult(name, "fresh", self.count(name), "recent enough")
            else:
                result = self.refresh_one(client, name)
            results.append(result)
            if on_result:
                on_result(result)
        return results

    def _remember(
        self,
        name: str,
        attempt: str,
        *,
        rows: int | None = None,
        fetched_at: str | None = None,
        error: str | None = None,
    ) -> None:
        entry = dict(self.meta.get(name, {}))
        entry["last_attempt"] = attempt
        if fetched_at:
            entry.update(fetched_at=fetched_at, rows=rows, last_error=None)
        else:
            entry["last_error"] = error
        self.meta[name] = entry
        _write_json(self.root / "meta.json", self.meta)


def _s(value: Any) -> str:
    return value if isinstance(value, str) else ("" if value is None else str(value))


def _natural(text: str) -> list[Any]:
    """Sort key so that route 9 comes before route 10."""
    return [int(p) if p.isdigit() else p for p in re.split(r"(\d+)", text)]


def age_text(seconds: float | None) -> str:
    if seconds is None:
        return "never"
    if seconds < 90:
        return f"{int(seconds)}s ago"
    if seconds < 5400:
        return f"{int(seconds // 60)}m ago"
    if seconds < 172800:
        return f"{seconds / 3600:.1f}h ago"
    return f"{int(seconds // 86400)}d ago"


class Shapes:
    """Route shapes (paths). They almost never change, so each is kept in data/shapes/<route id>.json
    and downloaded again only after 30 days. If a download fails, the old copy is used."""

    MAX_AGE_S = 30 * 86400

    def __init__(self, root: Path | None = None) -> None:
        self.root = (root or default_data_dir()) / "shapes"

    def get(self, client: AmtsClient, route_id: int) -> list[tuple[float, float]]:
        path = self.root / f"{route_id}.json"
        cached = _read_json(path)
        points = cached.get("points") if isinstance(cached, dict) else None
        usable = isinstance(points, list) and len(points) >= 2
        if usable:
            try:
                age = (datetime.now(IST) - datetime.fromisoformat(cached["fetched_at"])).total_seconds()
            except (KeyError, ValueError, TypeError):
                age = float("inf")
            if age <= self.MAX_AGE_S:
                return [(float(a), float(b)) for a, b in points]
        try:
            fresh = parse_route_shape(client.route_shape(route_id).require_ok())
            if len(fresh) < 2:
                raise ApiError("the server sent an empty shape")
        except ApiError:
            if usable:
                return [(float(a), float(b)) for a, b in points]
            raise
        _write_json(
            path,
            {"route_id": route_id, "fetched_at": datetime.now(IST).isoformat(timespec="seconds"),
             "points": [[round(a, 6), round(b, 6)] for a, b in fresh]},
        )  # fmt: skip
        return fresh
