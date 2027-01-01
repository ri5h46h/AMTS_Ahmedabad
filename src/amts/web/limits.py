"""Every limit of the dashboard, in ONE place.

Who is limited
    * viewer accounts: the limits below.
    * admin accounts: never limited (no request limit, no budget).
    * the collector (it runs inside the server, not through the web): never limited.
    * no login at all (your own computer, no accounts made yet): never limited.
    The login lock (the last group below) is a safety lock against password guessing; it applies to everybody who
    signs in, admins too (the admin can clear it from the terminal: `uv run amts user unlock`).

How to change or remove them
    * `uv run amts limits`            shows every number, what it does, and where it came from.
    * data/limits.json                put only the numbers you want to change, for example {"amc_per_min": 60}.
                                      0 switches that one limit off. {"enabled": false} switches ALL request limits off.
    * AMTS_LIMITS=off                 (environment variable) the same as {"enabled": false}, without touching any file.
    Restart the dashboard after a change (the file is read once, at start).

What is NOT a limit of this file: the client that talks to AMC always waits at least 2 seconds between two requests and
sends one at a time (amts/api.py). That is politeness towards the AMC server, it holds for everybody including admins and
the collector, and it is not affected by anything here.
"""

from __future__ import annotations

import json
import math
import os
import threading
import time
from collections import deque
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any

from amts.api import TooBusy

# Who is asking right now. The guard (guard.py) sets it for every web request. Threads that the collector or a
# background job start never set it, so they count as "system" and are never limited.
current_actor: ContextVar[str] = ContextVar("amts_actor", default="system")
VIEWER = "viewer"
MAX_PASSWORD_HINT = 400  # the longest text the sign-in form accepts (auth.py allows 200 characters for a password)


@dataclass
class Limits:
    # ---- request limits (viewers only). 0 = this one is off. ----
    enabled: bool = True
    local_per_min: int = 120
    amc_per_min: int = 30
    amc_in_flight: int = 3
    board_per_min: int = 4
    board_in_flight: int = 1
    amc_budget_per_min: int = 20
    bus_share_s: float = 10.0
    board_share_s: float = 30.0
    # ---- login lock (everybody who signs in). 0 = off. Not switched off by "enabled". ----
    login_fails_pair: int = 5
    login_fails_name: int = 30
    login_fails_ip: int = 20
    login_window_min: float = 15.0
    login_block_min: float = 15.0


# name -> (what it limits, in plain words). The order is the order `amts limits` prints.
DOC: dict[str, str] = {
    "enabled": "Master switch for every REQUEST limit below (not for the login lock). false = no request limits at all.",
    "local_per_min": "Requests per minute one viewer may make that never touch AMC (fleet, history, stop search, map stops, status).",
    "amc_per_min": "Requests per minute one viewer may make that can reach AMC (route, bus, bus check).",
    "amc_in_flight": "AMC-touching requests one viewer may have running at the same moment.",
    "board_per_min": "Stop arrival boards one viewer may ask for per minute (each takes 26 to 60 s at AMC).",
    "board_in_flight": "Stop arrival boards one viewer may have waiting at the same moment.",
    "amc_budget_per_min": "Requests per minute that ALL viewers together may cause AMC to receive. When it is used up, viewers get the last saved answer (with its age); if there is none, 'busy, try again in N s'.",
    "bus_share_s": "Seconds a bus answer (bus page, bus check) is shared between viewers. 0 = no sharing.",
    "board_share_s": "Seconds a stop board is shared between viewers. 0 = only the normal 15 s.",
    "login_fails_pair": "Wrong passwords for ONE name from ONE address before that pair is locked.",
    "login_fails_name": "Wrong passwords for one name from ALL addresses together before that name is locked (stops guessing from many addresses).",
    "login_fails_ip": "Wrong passwords from one address (any names) before that address is locked.",
    "login_window_min": "Minutes over which the wrong passwords above are counted.",
    "login_block_min": "Minutes a lock lasts.",
}
UNIT = {
    "enabled": "",
    "local_per_min": "per minute",
    "amc_per_min": "per minute",
    "amc_in_flight": "at once",
    "board_per_min": "per minute",
    "board_in_flight": "at once",
    "amc_budget_per_min": "per minute, all viewers",
    "bus_share_s": "seconds",
    "board_share_s": "seconds",
    "login_fails_pair": "wrong passwords",
    "login_fails_name": "wrong passwords",
    "login_fails_ip": "wrong passwords",
    "login_window_min": "minutes",
    "login_block_min": "minutes",
}
LOGIN_KEYS = [k for k in DOC if k.startswith("login_")]


def load_limits(root: Path | None = None, *, env: dict[str, str] | None = None) -> tuple[Limits, dict[str, str]]:
    """The limits in force, and where each changed one came from (name -> 'data/limits.json' or 'AMTS_LIMITS')."""
    env = os.environ if env is None else env
    limits = Limits()
    source: dict[str, str] = {}
    problems: list[str] = []
    path = (root / "limits.json") if root is not None else None
    if path is not None and path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError('it must be a JSON object, for example {"amc_per_min": 60}')
        except (OSError, ValueError) as exc:
            problems.append(f"{path.name}: {exc}")
            data = {}
        known = {f.name: f for f in fields(Limits)}
        for key, value in data.items():
            if key not in known:
                problems.append(f"{path.name}: unknown name '{key}' (see `uv run amts limits`)")
                continue
            default = getattr(limits, key)
            if isinstance(default, bool):
                ok = isinstance(value, bool)
            else:
                ok = isinstance(value, int | float) and not isinstance(value, bool) and value >= 0
            if not ok:
                problems.append(
                    f"{path.name}: '{key}' must be {'true or false' if isinstance(default, bool) else 'a number, 0 or more'}"
                )
                continue
            setattr(limits, key, type(default)(value))
            source[key] = path.name
    if env.get("AMTS_LIMITS", "").strip().lower() in ("off", "0", "false", "no"):
        limits.enabled = False
        source["enabled"] = "AMTS_LIMITS"
    if problems:
        raise ValueError("; ".join(problems))
    return limits, source


def describe(limits: Limits, source: dict[str, str] | None = None) -> list[dict[str, Any]]:
    """One row per limit: name, value, unit, what it does, where the value comes from."""
    source = source or {}
    defaults = Limits()
    rows = []
    for key in DOC:
        value = getattr(limits, key)
        rows.append(
            {
                "name": key,
                "value": value,
                "default": getattr(defaults, key),
                "unit": UNIT[key],
                "what": DOC[key],
                "from": source.get(key, "built in"),
                "off": (value is False) if key == "enabled" else value == 0,
            }
        )
    return rows


class Windows:
    """Sliding one-minute counters, one per key."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def hit(self, key: str, limit: int, span: float = 60.0) -> float:
        """Count one more. Returns 0 when it is allowed, else the seconds until it would be (and counts nothing)."""
        if limit <= 0:
            return 0.0
        now = self._clock()
        with self._lock:
            q = self._hits.setdefault(key, deque())
            while q and now - q[0] >= span:
                q.popleft()
            if len(q) >= limit:
                return max(1.0, span - (now - q[0]))
            q.append(now)
            return 0.0

    def forget_old(self, span: float = 120.0) -> None:
        now = self._clock()
        with self._lock:
            for key in [k for k, q in self._hits.items() if not q or now - q[-1] >= span]:
                del self._hits[key]


@dataclass
class Admission:
    ok: bool
    retry_after_s: float = 0.0
    message: str = ""
    _release: Callable[[], None] | None = None

    def release(self) -> None:
        if self._release is not None:
            self._release()
            self._release = None


class Limiter:
    """Decides, for a VIEWER's web request, whether it may run now. Admins and the collector never come here."""

    def __init__(self, limits: Limits, clock: Callable[[], float] = time.time) -> None:
        self.limits = limits
        self.windows = Windows(clock)
        self._running: dict[str, int] = {}
        self._lock = threading.Lock()
        self._calls = 0

    # ---- one viewer's web request ----
    def admit(self, user_id: int, kind: str) -> Admission:
        """kind: 'local', 'amc' or 'board'."""
        lim = self.limits
        if not lim.enabled:
            return Admission(True)
        self._calls += 1
        if self._calls % 500 == 0:
            self.windows.forget_old()
        flight_key, flight_max, rate_max = f"{user_id}:{kind}", 0, 0
        if kind == "amc":
            flight_max, rate_max = lim.amc_in_flight, lim.amc_per_min
        elif kind == "board":
            flight_max, rate_max = lim.board_in_flight, lim.board_per_min
        else:
            rate_max = lim.local_per_min
        took = False
        if flight_max > 0:
            with self._lock:
                if self._running.get(flight_key, 0) >= flight_max:
                    what = (
                        "One stop board at a time: wait for the one you asked for."
                        if kind == "board"
                        else ("Too many requests are still running for your account. Wait a moment.")
                    )
                    return Admission(False, 3.0, what)
                self._running[flight_key] = self._running.get(flight_key, 0) + 1
                took = True
        wait = self.windows.hit(flight_key, rate_max)
        if wait > 0:
            if took:
                self._leave(flight_key)
            what = "Too many stop boards." if kind == "board" else "Too many requests."
            return Admission(False, wait, f"{what} Try again in {math.ceil(wait)} s.")
        return Admission(True, 0.0, "", (lambda: self._leave(flight_key)) if took else None)

    def _leave(self, key: str) -> None:
        with self._lock:
            n = self._running.get(key, 0) - 1
            if n > 0:
                self._running[key] = n
            else:
                self._running.pop(key, None)

    # ---- the shared budget: the hook the AMC client calls before every request ----
    def gate(self) -> None:
        if current_actor.get() != VIEWER:
            return  # admins and the collector are never counted or stopped
        lim = self.limits
        if not lim.enabled or lim.amc_budget_per_min <= 0:
            return
        wait = self.windows.hit("budget", lim.amc_budget_per_min)
        if wait > 0:
            raise TooBusy(f"The server is busy asking AMC for other viewers. Try again in {math.ceil(wait)} s.", wait)

    # ---- sharing answers between viewers ----
    def share_s(self, what: str) -> float:
        """Seconds a bus / board answer may be reused for a viewer (0 = do not share)."""
        lim = self.limits
        if not lim.enabled or current_actor.get() != VIEWER:
            return 0.0
        return float(lim.bus_share_s if what == "bus" else lim.board_share_s)
