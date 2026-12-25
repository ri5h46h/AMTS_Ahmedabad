"""Health check: is each endpoint answering, and how fast?

``amts status`` calls every endpoint the program uses, once, with one sample
request each, and prints OK / NO DATA / WARN / FAIL.

* OK       - HTTP 200, valid JSON, success flag true.
* NO DATA  - the server answered "no data found". The endpoint works; the sample
             just had nothing (for example a bus with no trip right now).
* WARN     - answered, but the answer looks wrong (an empty or much smaller list).
* FAIL     - no answer, an HTTP error, or not JSON.

The three big master lists are downloaded for the check anyway, so they are saved
as a normal refresh at the same time. About 15 requests, one every 2 s: roughly
half a minute. Run it when you want to know the API is fine, not in a loop.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass

from amts.api import AmtsClient, ApiError, Envelope, parse_route_live
from amts.masters import MASTER_CALLS, Masters


@dataclass(slots=True)
class Check:
    name: str
    where: str  # which host/path, short
    state: str  # "OK" | "NO DATA" | "WARN" | "FAIL"
    seconds: float
    note: str = ""


def _classify(env: Envelope) -> tuple[str, str]:
    if env.no_data:
        return "NO DATA", env.message or ""
    if env.ok is False:
        return "WARN", f"success flag false: {env.message!r}"
    return "OK", ""


def _run(name: str, where: str, call: Callable[[], Envelope]) -> tuple[Check, Envelope | None]:
    started = time.monotonic()
    try:
        env = call()
    except ApiError as exc:
        return Check(name, where, "FAIL", time.monotonic() - started, str(exc)), None
    except Exception as exc:  # never let one odd answer stop the whole check
        return Check(name, where, "FAIL", time.monotonic() - started, f"unexpected: {exc!r}"), None
    state, note = _classify(env)
    return Check(name, where, state, time.monotonic() - started, note), env


def check_all(
    client: AmtsClient,
    masters: Masters,
    on_check: Callable[[Check], None] | None = None,
) -> list[Check]:
    results: list[Check] = []

    def add(check: Check) -> None:
        results.append(check)
        if on_check:
            on_check(check)

    # 1. Master lists. These go through refresh_one, so a good answer is also saved.
    for name in MASTER_CALLS:
        r = masters.refresh_one(client, name)
        if r.status == "updated":
            add(Check(name, "masters", "OK", r.seconds, f"{r.rows} rows saved"))
        elif r.status == "kept old":
            add(Check(name, "masters", "WARN", r.seconds, f"{r.message}; old copy kept"))
        else:
            add(Check(name, "masters", "FAIL", r.seconds, r.message))

    # 2. Pick sample inputs from the saved lists, so the check keeps working as data changes.
    routes = masters.rows("routes")
    route = masters.find_route(4508) or (routes[0] if routes else None)
    route_id = int(route["strRouteId"]) if route else 4508
    vehicles = masters.rows("vehicles")
    vehicle = next((v for v in vehicles if v.get("vehicleid")), None)
    stations = masters.rows("stations")
    by_id = {s.get("stationid"): s for s in stations}
    eta_stop = 1437 if 1437 in by_id else (stations[0].get("stationid") if stations else None)
    between = (2408, 1437) if 2408 in by_id and 1437 in by_id else None

    def sample_route(name: str, method: Callable[[], Envelope]) -> Envelope | None:
        check, env = _run(name, "route " + str(route_id), method)
        add(check)
        return env

    # 3. Live and timetable endpoints
    tracking_env = sample_route("route_tracking", lambda: client.route_tracking(route_id))
    sample_route("route_shape", lambda: client.route_shape(route_id))
    schedule_env = sample_route("route_schedule", lambda: client.route_schedule(route_id))

    first_trip = None
    if schedule_env is not None:
        first_trip = next((r for r in schedule_env.rows("data") if isinstance(r, dict)), None)
    if first_trip:
        route_no = str(first_trip.get("strRouteNo", ""))
        check, _ = _run(
            "trip_detail",
            "first trip of that route",
            lambda: client.trip_detail(
                route_id=route_id,
                trip_id=int(first_trip["intTripId"]),
                from_stop_id=int(first_trip["strFromStationId"]),
                to_stop_id=int(first_trip["strToStationId"]),
                direction=0 if "-D" in route_no.upper() else 1,
                route_no=route_no,
            ),
        )
        add(check)
    else:
        add(Check("trip_detail", "-", "WARN", 0.0, "skipped: no scheduled trip to try"))

    # Prefer a bus that is running right now (seen in route tracking): it is the real test of the endpoint.
    if tracking_env is not None:
        try:
            running = next(
                (b for d in parse_route_live(tracking_env).directions for b in d.buses if b.vehicle_id and b.number),
                None,
            )
        except ApiError:
            running = None
        if running:
            vehicle = {"vehicleid": running.vehicle_id, "vehicleregno": running.number}

    if vehicle:
        check, _ = _run(
            "vehicle_trip",
            f"bus {vehicle.get('vehicleregno')}",
            lambda: client.vehicle_trip(int(vehicle["vehicleid"]), str(vehicle["vehicleregno"])),
        )
        add(check)
    else:
        add(Check("vehicle_trip", "-", "WARN", 0.0, "skipped: no vehicle list saved"))

    if eta_stop is not None:
        check, _ = _run("station_eta", f"stop {eta_stop}", lambda: client.station_eta(int(eta_stop)))
        add(check)
        tt_stop = 2408 if 2408 in by_id else eta_stop
        check, _ = _run("station_timetable", f"stop {tt_stop}", lambda: client.station_timetable(int(tt_stop)))
        add(check)
    if between:
        a, b = between
        check, _ = _run("stations_between", f"stop {a} to {b}", lambda: client.stations_between(a, b))
        add(check)

    return results


def format_check(c: Check) -> str:
    note = f"  {c.note}" if c.note else ""
    return f"{c.name:<18}{c.state:<8}{c.seconds:5.1f}s  {c.where}{note}"
