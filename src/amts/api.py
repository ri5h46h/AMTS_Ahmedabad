"""Talking to the AMC/ITMS server (the API behind amdavadone.in).

This file has four parts:

1. Settings        - hosts, speed limits, time zone.
2. Envelope        - every response comes wrapped in a small envelope. The key
                     names change from endpoint to endpoint, so we read them
                     without caring about upper/lower case.
3. AmtsClient      - one method per endpoint. The API's own spelling mistakes
                     (GetScheduelByRoute, strRouetNo) live here and nowhere else.
4. Parsers         - turn the raw JSON of the three live endpoints into small
                     dataclasses that the screen can show.

Two things to remember about this API:

* There are TWO station ID systems and they collide as plain numbers.
  "Master" station IDs belong to the station list, the stop ETA board, the
  station timetable and station-to-station search. "Route-stop" IDs belong to
  route tracking, the per-bus endpoint and trip details. ID 1497 is one stop in
  one system and a different stop in the other. Never join across them.
* Row counts are not reliable (route tracking says 0 when full). Do not use them.
"""

from __future__ import annotations

import json
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx

# --------------------------------------------------------------------------
# 1. Settings
# --------------------------------------------------------------------------

MOBILE_API = "https://mobileapi.amcitms.in"  # most endpoints (mostly POST)
AVLS_API = "https://avlsapi.amcitms.in"  # live stop ETA board (GET)

MODE_AMTS = 2  # the API's number for AMTS buses (BRTS is 3, not tested)

# Direct access works without a login, but that is not permission for heavy use.
# We make one request at a time and wait at least this long between requests.
MIN_REQUEST_INTERVAL_S = 2.0
MAX_RETRIES = 2  # only for connection errors and HTTP 5xx (a read timeout is not repeated)
READ_TIMEOUT_S = 25.0  # the main host sometimes takes 15+ s
AVLS_READ_TIMEOUT_S = 60.0  # the stop ETA board has taken 26 to 51 s from a Mac
USER_AGENT = "amts-research/0.1 (student research; https://github.com/ri5h46h/AMTS_Ahmedabad)"

IST = ZoneInfo("Asia/Kolkata")


class TooBusy(Exception):
    """A request to AMC was NOT sent because a limit said wait (see amts/web/limits.py). Nothing went to the server."""

    def __init__(self, message: str, retry_after_s: float = 5.0):
        super().__init__(message)
        self.retry_after_s = retry_after_s


class ApiError(Exception):
    """The server answered, but not with something we can use."""

    def __init__(self, message: str, *, status_code: int | None = None, url: str | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.url = url


# --------------------------------------------------------------------------
# 2. Envelope
# --------------------------------------------------------------------------
#   success flag : issuccess / isSuccess / Issuccess / IsSuccess
#   row count    : rowcount / rowCount / RowCount        (do not trust it)
#   message      : message / Message                     ("Successs" once)
#   payload      : data / Data, or up + down, or RouteDetails + LiveLocation


def _to_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in {"true", "false"}:
        return value.strip().lower() == "true"
    return None


def _to_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value)
    return None


@dataclass(frozen=True, slots=True)
class Envelope:
    raw: dict[str, Any]  # the untouched JSON body
    ok: bool | None  # the API's own success flag
    message: str | None
    row_count: int | None
    _index: dict[str, str]  # lowercase key -> real key

    @property
    def no_data(self) -> bool:
        """True for the API's "No Data Found" / "No data found" / "Data not found" answers (an empty result)."""
        text = (self.message or "").lower()
        return "no data" in text or "data not found" in text

    def require_ok(self) -> Envelope:
        """Raise unless the call worked. A plain "no data" answer is allowed through."""
        if self.ok is False and not self.no_data:
            raise ApiError(f"API reported failure: {self.message!r}")
        return self

    def get(self, name: str, default: Any = None) -> Any:
        """Value by key name, ignoring upper/lower case."""
        real = self._index.get(name.lower())
        return default if real is None else self.raw[real]

    def rows(self, name: str = "data") -> list[Any]:
        """A list payload. Missing or null gives []. Anything that is not a list raises."""
        value = self.get(name)
        if value is None:
            return []
        if not isinstance(value, list):
            raise ApiError(f"expected a list under {name!r}, got {type(value).__name__}")
        return value

    def embedded_json_rows(self, name: str = "data") -> list[Any]:
        """The stop ETA board sends its list as a JSON string inside the JSON. Decode it."""
        value = self.get(name)
        if value is None or value == "":
            return []
        if isinstance(value, list):
            return value
        if not isinstance(value, str):
            raise ApiError(f"expected a JSON string under {name!r}, got {type(value).__name__}")
        try:
            decoded = json.loads(value)
        except ValueError as exc:
            raise ApiError(f"payload under {name!r} is not valid JSON: {exc}") from exc
        if not isinstance(decoded, list):
            raise ApiError(f"embedded JSON under {name!r} is not a list")
        return decoded


def parse_envelope(body: Any) -> Envelope:
    if not isinstance(body, dict):
        raise ApiError(f"response body is {type(body).__name__}, expected a JSON object")
    index: dict[str, str] = {}
    for key in body:
        if key.lower() in index:
            raise ApiError(f"keys {index[key.lower()]!r} and {key!r} differ only by case")
        index[key.lower()] = key
    message = body.get(index["message"]) if "message" in index else None
    return Envelope(
        raw=body,
        ok=_to_bool(body.get(index["issuccess"])) if "issuccess" in index else None,
        message=message if isinstance(message, str) else None,
        row_count=_to_int(body.get(index["rowcount"])) if "rowcount" in index else None,
        _index=index,
    )


# --------------------------------------------------------------------------
# 3. Client
# --------------------------------------------------------------------------


def _snippet(text: str, limit: int = 120) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit] + "..."


def _decode_body(response: httpx.Response, url: str) -> Any:
    """JSON body -> Python. Some endpoints send JSON inside a JSON string; unwrap that once.

    A plain text message (for example an error sentence) raises an ApiError that shows the text.
    """
    status = response.status_code
    try:
        body = response.json()
    except ValueError as exc:
        raise ApiError(f"response is not JSON: {_snippet(response.text)!r}", status_code=status, url=url) from exc
    if isinstance(body, str):
        try:
            inner = json.loads(body)
        except ValueError:
            inner = None
        if not isinstance(inner, dict):
            raise ApiError(f"server sent text instead of data: {_snippet(body)!r}", status_code=status, url=url)
        return inner
    return body


class AmtsClient:
    """Polite client: one request at a time, spaced out, retried only on 5xx/network errors."""

    def __init__(
        self,
        *,
        mobile_base: str = MOBILE_API,
        avls_base: str = AVLS_API,
        min_interval: float = MIN_REQUEST_INTERVAL_S,
        max_retries: int = MAX_RETRIES,
        transport: httpx.BaseTransport | None = None,  # tests pass a MockTransport
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._mobile = mobile_base.rstrip("/")
        self._avls = avls_base.rstrip("/")
        self._min_interval = min_interval
        self._max_retries = max_retries
        self._sleep = sleep
        self._clock = clock
        self._last_at: float | None = None
        # Optional: called before every request. It may raise TooBusy to stop the request (the dashboard uses it to
        # keep signed-in viewers within a shared budget; the collector and admins are never stopped by it).
        self.gate: Callable[[], None] | None = None
        # simple counters, for screens that show how much we have asked the server
        self.requests_sent = 0
        self.bytes_received = 0
        self.last_bytes = 0
        self.last_seconds = 0.0
        self._lock = threading.Lock()  # the screen uses several threads; keep to one request at a time
        self._http = httpx.Client(
            timeout=httpx.Timeout(READ_TIMEOUT_S, connect=5.0),
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            transport=transport,
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> AmtsClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _request(self, method: str, url: str, **kwargs: Any) -> Envelope:
        if self.gate is not None:
            self.gate()
        with self._lock:
            attempt = 0
            while True:
                if self._last_at is not None:
                    wait = self._min_interval - (self._clock() - self._last_at)
                    if wait > 0:
                        self._sleep(wait)
                self._last_at = started = self._clock()
                self.requests_sent += 1
                try:
                    response = self._http.request(method, url, **kwargs)
                except httpx.ReadTimeout as exc:
                    # The server is slow, not gone. Asking again would only add load.
                    raise ApiError("timed out waiting for the server (not retried)", url=url) from exc
                except httpx.TransportError as exc:
                    if attempt >= self._max_retries:
                        raise ApiError(f"network error: {exc}", url=url) from exc
                else:
                    self.last_bytes = len(response.content)
                    self.last_seconds = self._clock() - started
                    self.bytes_received += self.last_bytes
                    if response.status_code < 500:
                        break
                    if attempt >= self._max_retries:
                        raise ApiError(f"HTTP {response.status_code}", status_code=response.status_code, url=url)
                attempt += 1
                self._sleep(2.0 * attempt)  # back off: 2 s, then 4 s

        if response.status_code >= 400:
            raise ApiError(f"HTTP {response.status_code}", status_code=response.status_code, url=url)
        return parse_envelope(_decode_body(response, url))

    def _post(self, path: str, payload: dict[str, Any]) -> Envelope:
        return self._request("POST", self._mobile + path, json=payload)

    def _get(
        self,
        path: str,
        *,
        base: str | None = None,
        params: dict[str, Any] | None = None,
        timeout: httpx.Timeout | None = None,
    ) -> Envelope:
        extra = {"timeout": timeout} if timeout else {}
        return self._request("GET", (base or self._mobile) + path, params=params, **extra)

    # ---- master lists (download once, keep a copy on disk) ----

    def stations(self, mode: int = MODE_AMTS, name: str = "") -> Envelope:
        """Station master list. Gives MASTER station IDs."""
        return self._post("/WebportalMasters/GetStationList", {"strStationName": name, "intTransportModeID": mode})

    def vehicles(self, mode: int = MODE_AMTS) -> Envelope:
        return self._post("/WebportalBusTracking/GetBusList", {"intTransportModeID": mode})

    def routes(self, mode: int = MODE_AMTS) -> Envelope:
        """All routes (one row per direction/variant). Terminal IDs here are route-stop IDs."""
        return self._post("/WebportalTimeTable/GetAllRoutes", {"intTransportMode": mode})

    def config_list(self) -> Envelope:
        return self._get("/WebportalMasters/GetAllWebPortalConfigurationList")

    def schedule_types(self) -> Envelope:
        return self._get("/WebAPI/GetDDScheduleTypeList")

    def service_types(self) -> Envelope:
        return self._post("/WebportalTicket/GetAllActiveServiceTypes", {})

    # ---- live data ----

    def route_tracking(self, route_id: int) -> Envelope:
        """Live buses on a route. One call returns BOTH directions."""
        return self._post("/WebportalBusTracking/SearchByRouteDetails_v4", {"routeid": route_id})

    def vehicle_trip(self, vehicle_id: int, vehicle_reg_no: str, mode: int = MODE_AMTS) -> Envelope:
        """Stops of one bus's current trip with times. Route-stop ID system."""
        return self._post(
            "/WebportalBusTracking/GetVehicleTripDetails_v2",
            {"vehicleid": vehicle_id, "vehicleregno": vehicle_reg_no, "intTransportModeID": mode},
        )

    def station_eta(self, station_master_id: int) -> Envelope:
        """Arrival board of a stop. MASTER station ID. The data is a JSON string in JSON."""
        return self._get(
            "/PISService/GetStationWiseETA",
            base=self._avls,
            params={"stationid": station_master_id, "clientid": 1},
            timeout=httpx.Timeout(AVLS_READ_TIMEOUT_S, connect=5.0),
        )

    # ---- geometry and timetables ----

    def route_shape(self, route_id: int) -> Envelope:
        """Raw path points. A closed loop of about 53 km, so it must be split by direction."""
        return self._post("/WebportalBusTracking/GetRoutePathData", {"routeid": route_id})

    def route_schedule(self, route_id: int, mode: int = MODE_AMTS) -> Envelope:
        """All scheduled trips of a route. Trip IDs change between days; do not store them."""
        return self._post(
            "/WebportalTimeTable/GetScheduelByRoute",
            {"intTransportMode": mode, "strRouteId": str(route_id)},
        )

    def trip_detail(
        self,
        *,
        route_id: int,
        trip_id: int,
        from_stop_id: int,
        to_stop_id: int,
        direction: int,
        route_no: str,
        mode: int = MODE_AMTS,
    ) -> Envelope:
        """Stop-by-stop times of one scheduled trip. Route-stop ID system."""
        return self._post(
            "/WebportalTimeTable/GetScheduelDetail",
            {
                "intTransportMode": mode,
                "strRouteId": str(route_id),
                "strFromStationId": str(from_stop_id),
                "strToStationId": str(to_stop_id),
                "intTripId": trip_id,
                "intDirection": direction,
                "strRouetNo": route_no,
            },
        )

    def station_timetable(
        self, station_master_id: int, schedule_type_id: int | None = None, mode: int = MODE_AMTS
    ) -> Envelope:
        """Timetable of a stop. MASTER station ID."""
        return self._post(
            "/WebAPI/GetStationwiseBusTimeTableReport",
            {
                "transportmodeid": mode,
                "scheduletypeid": schedule_type_id,
                "parentgeofenceid": str(station_master_id),
            },
        )

    def stations_between(self, from_master_id: int, to_master_id: int, mode: int = MODE_AMTS) -> Envelope:
        """Direct trips between two stops. MASTER IDs only (route-stop IDs give "No Data Found")."""
        return self._post(
            "/WebportalTimeTable/GetScheduelByStation",
            {
                "intTransportMode": mode,
                "strFromStationId": str(from_master_id),
                "strToStationId": str(to_master_id),
            },
        )


# --------------------------------------------------------------------------
# 4. Parsers: raw JSON -> small dataclasses for the screen
# --------------------------------------------------------------------------


def parse_api_time(text: Any) -> datetime | None:
    """'25-12-2026 13:59:20' (Indian time, no zone in the text) -> aware datetime, or None."""
    if not isinstance(text, str):
        return None
    try:
        return datetime.strptime(text.strip(), "%d-%m-%Y %H:%M:%S").replace(tzinfo=IST)
    except ValueError:
        return None


def age_seconds(then: datetime | None, now: datetime | None = None) -> float | None:
    if then is None:
        return None
    return ((now or datetime.now(IST)) - then).total_seconds()


def _s(value: Any) -> str:
    """Text or empty string. The API likes null and empty strings."""
    return value.strip() if isinstance(value, str) else ("" if value is None else str(value))


def _f(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


@dataclass(slots=True)
class BusPing:
    """One bus on the route screen (from route tracking's mapData)."""

    vehicle_id: int | None
    number: str
    service: str  # "AC" / "Non AC"
    lat: float | None
    lon: float | None
    heading: float | None
    last_refresh: datetime | None  # when the bus last sent GPS
    trip_start: str  # "12:50"


@dataclass(slots=True)
class RouteStop:
    """A stop of one direction, in route order, with its own coordinates (route-stop ID system)."""

    name: str
    lat: float
    lon: float
    km: float | None  # distance from the first stop along the route, as AMC states it


@dataclass(slots=True)
class Direction:
    route_id: int | None
    frm: str
    to: str
    stop_count: int
    buses: list[BusPing] = field(default_factory=list)
    stops: list[RouteStop] = field(default_factory=list)


@dataclass(slots=True)
class RouteLive:
    route_no: str
    directions: list[Direction]


def parse_route_live(env: Envelope) -> RouteLive:
    directions: list[Direction] = []
    route_no = ""
    for side in ("down", "up"):
        block = env.get(side)
        if not isinstance(block, dict):
            continue
        stops = block.get("data") or []
        first = stops[0] if stops and isinstance(stops[0], dict) else {}
        route_no = route_no or _s(first.get("routeno"))
        buses = []
        for row in block.get("mapData") or []:
            if not isinstance(row, dict):
                continue
            buses.append(
                BusPing(
                    vehicle_id=row.get("vehicleid") if isinstance(row.get("vehicleid"), int) else None,
                    number=_s(row.get("vehiclenumber")),
                    service=_s(row.get("servicetype")),
                    lat=_f(row.get("centerlat")),
                    lon=_f(row.get("centerlong")),
                    heading=_f(row.get("heading")),
                    last_refresh=parse_api_time(row.get("lastrefreshon")),
                    trip_start=_s(row.get("sch_tripstarttime")),
                )
            )
        route_stops = []
        for st in stops:
            if not isinstance(st, dict):
                continue
            lat, lon = _f(st.get("centerlat")), _f(st.get("centerlong"))
            if lat is not None and lon is not None:
                route_stops.append(RouteStop(_s(st.get("stationname")), lat, lon, _f(st.get("distance_on_station"))))
        directions.append(
            Direction(
                route_id=first.get("routeid") if isinstance(first.get("routeid"), int) else None,
                frm=_s(first.get("from")) or side,
                to=_s(first.get("to")),
                stop_count=len(stops),
                buses=buses,
                stops=route_stops,
            )
        )
    return RouteLive(route_no=route_no, directions=directions)


@dataclass(slots=True)
class StopRow:
    name: str
    scheduled: str
    eta: str
    actual: str
    status: str  # "arrived" / "upcoming" / "Skipped" (the API's word; meaning not verified)


@dataclass(slots=True)
class BusTrip:
    number: str
    route_no: str
    route_name: str
    trip_status: str
    service: str
    updated: datetime | None
    lat: float | None
    lon: float | None
    location: str
    prev_stop: str
    next_stop: str
    stops: list[StopRow]
    has_trip: bool  # False when the bus has no active trip ("No data found")
    heading: float | None = None  # degrees from north, from the GPS


_STOP_STATUS = {0: "arrived", 1: "upcoming", 2: "Skipped"}


def parse_bus_trip(env: Envelope) -> BusTrip:
    details = [r for r in env.rows("RouteDetails") if isinstance(r, dict)]
    live = next((r for r in env.rows("LiveLocation") if isinstance(r, dict)), {})
    head = details[0] if details else {}
    stops = [
        StopRow(
            name=_s(r.get("stationname")),
            scheduled=_s(r.get("sch_arrivaltime")),
            eta=_s(r.get("eta")),
            actual=_s(r.get("actual_arrivaltime")),
            status=_STOP_STATUS.get(r.get("stopstatus"), _s(r.get("etastatus"))),
        )
        for r in details
    ]
    return BusTrip(
        number=_s(head.get("busno")) or _s(live.get("vehiclenumber")),
        route_no=_s(head.get("routeno")) or _s(live.get("routeno")),
        route_name=_s(head.get("routename")),
        trip_status=_s(head.get("tripstatus")),
        service=_s(head.get("servicetype")) or _s(live.get("servicetype")),
        updated=parse_api_time(live.get("lastrefreshon")) or parse_api_time(head.get("lastupdatedat")),
        lat=_f(live.get("latitude")),
        lon=_f(live.get("longitude")),
        location=_s(live.get("location")),
        prev_stop=_s(live.get("previousstop")),
        next_stop=_s(live.get("nextstop")),
        stops=stops,
        has_trip=bool(details),
        heading=_f(live.get("heading")),
    )


@dataclass(slots=True)
class BoardRow:
    route_no: str
    towards: str  # final stop of the bus
    bus: str
    service: str
    estimate: str  # AMC's text: "Arriving", "8 Min"
    minutes: int | None  # the same, as a number for sorting


@dataclass(slots=True)
class Board:
    stop_name: str
    rows: list[BoardRow]


def estimate_minutes(text: str) -> int | None:
    t = text.strip().lower()
    if t == "arriving":
        return 0
    match = re.match(r"(\d+)\s*min", t)
    return int(match.group(1)) if match else None


def parse_board(env: Envelope) -> Board:
    rows = []
    stop_name = ""
    for r in env.embedded_json_rows("data"):
        if not isinstance(r, dict):
            continue
        stop_name = stop_name or _s(r.get("stopname"))
        estimate = _s(r.get("estimate"))
        rows.append(
            BoardRow(
                route_no=_s(r.get("routeno")),
                towards=_s(r.get("destination")),
                bus=_s(r.get("vehicle_no")),
                service=_s(r.get("servicetype")),
                estimate=estimate,
                minutes=estimate_minutes(estimate),
            )
        )
    rows.sort(key=lambda b: (b.minutes is None, b.minutes if b.minutes is not None else 0, b.route_no))
    return Board(stop_name=stop_name, rows=rows)


def parse_route_shape(env: Envelope) -> list[tuple[float, float]]:
    """Path points as (lat, lon). The API sends the numbers as text."""
    points = []
    for row in env.rows("Data"):
        try:
            points.append((float(row["routelat"]), float(row["routelong"])))
        except (KeyError, TypeError, ValueError):
            continue
    return points
