import json
from pathlib import Path

import httpx
import pytest

from amts.api import AmtsClient
from amts.masters import Masters

FIXTURES = Path(__file__).parent / "fixtures"

# endpoint path -> fixture file
PATH_TO_FIXTURE = {
    "/WebportalMasters/GetStationList": "stations",
    "/WebportalBusTracking/GetBusList": "vehicles",
    "/WebportalTimeTable/GetAllRoutes": "routes",
    "/WebportalMasters/GetAllWebPortalConfigurationList": "schedule_types",  # any small list will do
    "/WebAPI/GetDDScheduleTypeList": "schedule_types",
    "/WebportalTicket/GetAllActiveServiceTypes": "schedule_types",
    "/WebportalBusTracking/SearchByRouteDetails_v4": "route_tracking",
    "/WebportalBusTracking/GetRoutePathData": "shape",
    "/WebportalBusTracking/GetVehicleTripDetails_v2": "vehicle_trip",
    "/WebportalTimeTable/GetScheduelByRoute": "route_schedule",
    "/WebportalTimeTable/GetScheduelDetail": "route_schedule",
    "/WebAPI/GetStationwiseBusTimeTableReport": "station_timetable",
    "/WebportalTimeTable/GetScheduelByStation": "od_master_ids",
    "/PISService/GetStationWiseETA": "station_eta",
}


def load(name: str):
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


@pytest.fixture
def load_fixture():
    return load


@pytest.fixture
def make_client():
    """make_client(overrides={path: httpx.Response | body}) -> (client, requests_seen)

    Every known endpoint answers with its trimmed real fixture unless overridden.
    """

    def _make(overrides=None):
        seen: list[httpx.Request] = []
        overrides = overrides or {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            if request.url.path in overrides:
                item = overrides[request.url.path]
                return item if isinstance(item, httpx.Response) else httpx.Response(200, json=item)
            return httpx.Response(200, json=load(PATH_TO_FIXTURE[request.url.path]))

        client = AmtsClient(transport=httpx.MockTransport(handler), min_interval=0, sleep=lambda s: None)
        return client, seen

    return _make


@pytest.fixture
def masters(tmp_path):
    """Masters loaded from the trimmed real fixtures (3 routes, 3 stations, 3 vehicles)."""
    root = tmp_path / "masters"
    root.mkdir()
    for name, fixture in (("routes", "routes"), ("stations", "stations"), ("vehicles", "vehicles")):
        (root / f"{name}.json").write_text(json.dumps(load(fixture)), encoding="utf-8")
    return Masters(tmp_path).load()
