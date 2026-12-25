"""Envelope reading and the HTTP client (no network: httpx MockTransport)."""

import json

import httpx
import pytest

from amts import api
from amts.api import AmtsClient, ApiError, parse_envelope

OK_BODY = {"data": [], "message": "Success", "issuccess": True, "rowcount": 0, "responsecode": 200}


# ---- envelope: the real key spellings ----


@pytest.mark.parametrize(
    ("fixture", "ok", "message", "row_count"),
    [
        ("stations", True, "Success", 3063),  # issuccess / rowcount
        ("schedule_types", True, "Success", 15),  # Message / Issuccess / RowCount
        ("shape", True, None, 3454),  # Data / IsSuccess / RowCount
        ("station_eta", True, "Successs", 67),  # isSuccess / rowCount, typo in the message
        ("route_tracking", True, "Success", 0),  # rowCount is 0 although data is full
        ("vehicle_trip", True, "Success", 65),  # RowCount says 65 for 64 rows
    ],
)
def test_real_envelope_variants(load_fixture, fixture, ok, message, row_count):
    env = parse_envelope(load_fixture(fixture))
    assert (env.ok, env.message, env.row_count) == (ok, message, row_count)


def test_rows_ignores_key_case(load_fixture):
    shape = parse_envelope(load_fixture("shape"))  # real key is "Data"
    assert len(shape.rows("data")) == len(shape.rows("Data")) == 4


def test_no_data_is_not_an_error(load_fixture):
    env = parse_envelope(load_fixture("od_no_data"))
    assert env.no_data and env.ok is False
    assert env.rows() == []
    assert env.require_ok() is env  # "no data" is allowed through


def test_real_failure_raises():
    with pytest.raises(ApiError):
        parse_envelope({"issuccess": False, "message": "Server error"}).require_ok()


def test_embedded_json_is_decoded_twice(load_fixture):
    rows = parse_envelope(load_fixture("station_eta")).embedded_json_rows()
    assert len(rows) == 3 and {"vehicle_no", "stopname", "estimate"} <= set(rows[0])


@pytest.mark.parametrize("data", ["not json", json.dumps({"a": 1}), 5])
def test_embedded_json_rejects_bad_payload(data):
    with pytest.raises(ApiError):
        parse_envelope({"data": data}).embedded_json_rows()


def test_embedded_json_tolerates_empty():
    assert parse_envelope({"data": None}).embedded_json_rows() == []
    assert parse_envelope({"data": ""}).embedded_json_rows() == []


@pytest.mark.parametrize("body", [[], "text", 5, None])
def test_non_object_body_is_an_error(body):
    with pytest.raises(ApiError):
        parse_envelope(body)


def test_keys_differing_only_by_case_are_rejected():
    with pytest.raises(ApiError):
        parse_envelope({"data": [], "Data": []})


def test_odd_meta_types_become_none():
    env = parse_envelope({"issuccess": "maybe", "rowcount": "12", "message": 7})
    assert env.ok is None and env.row_count == 12 and env.message is None
    assert parse_envelope({"issuccess": "True"}).ok is True
    assert parse_envelope({"rowcount": True}).row_count is None


# ---- client ----


def body_of(request):
    return json.loads(request.content)


def test_endpoints_use_the_api_spelling_and_keys(make_client):
    client, seen = make_client()
    client.stations()
    client.routes()
    client.route_tracking(4508)
    client.vehicle_trip(1675, "ABAC-64")
    client.route_schedule(4508)
    client.trip_detail(route_id=4508, trip_id=1, from_stop_id=2, to_stop_id=3, direction=0, route_no="71/1sh-D")
    client.station_timetable(2408)
    client.stations_between(2408, 1437)
    by_path = {r.url.path: r for r in seen}
    assert body_of(by_path["/WebportalMasters/GetStationList"]) == {"strStationName": "", "intTransportModeID": 2}
    assert body_of(by_path["/WebportalTimeTable/GetAllRoutes"]) == {"intTransportMode": 2}
    assert body_of(by_path["/WebportalBusTracking/SearchByRouteDetails_v4"]) == {"routeid": 4508}
    assert body_of(by_path["/WebportalBusTracking/GetVehicleTripDetails_v2"]) == {
        "vehicleid": 1675,
        "vehicleregno": "ABAC-64",
        "intTransportModeID": 2,
    }
    assert body_of(by_path["/WebportalTimeTable/GetScheduelByRoute"]) == {"intTransportMode": 2, "strRouteId": "4508"}
    assert body_of(by_path["/WebportalTimeTable/GetScheduelDetail"])["strRouetNo"] == "71/1sh-D"
    assert body_of(by_path["/WebAPI/GetStationwiseBusTimeTableReport"]) == {
        "transportmodeid": 2,
        "scheduletypeid": None,
        "parentgeofenceid": "2408",
    }
    assert body_of(by_path["/WebportalTimeTable/GetScheduelByStation"]) == {
        "intTransportMode": 2,
        "strFromStationId": "2408",
        "strToStationId": "1437",
    }


def test_station_eta_is_a_get_on_the_avls_host(make_client):
    client, seen = make_client()
    client.station_eta(1437)
    (req,) = seen
    assert (req.method, req.url.host, req.url.path) == ("GET", "avlsapi.amcitms.in", "/PISService/GetStationWiseETA")
    assert dict(req.url.params) == {"stationid": "1437", "clientid": "1"}


def test_user_agent_identifies_the_project(make_client):
    client, seen = make_client()
    client.routes()
    assert seen[0].headers["user-agent"] == api.USER_AGENT


def test_requests_are_spaced_by_min_interval():
    now = [100.0]
    sleeps: list[float] = []
    client = AmtsClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=OK_BODY)),
        sleep=lambda s: (sleeps.append(s), now.__setitem__(0, now[0] + s)),
        clock=lambda: now[0],
        min_interval=2.0,
    )
    client.routes()
    assert sleeps == []  # the first call never waits
    now[0] += 0.5
    client.routes()
    assert sleeps == [pytest.approx(1.5)]
    now[0] += 10
    client.routes()
    assert len(sleeps) == 1


def _client(*responses, **kw):
    queue = list(responses)
    calls = []

    def handler(request):
        calls.append(request)
        return queue.pop(0) if len(queue) > 1 else queue[0]

    sleeps: list[float] = []
    return AmtsClient(transport=httpx.MockTransport(handler), sleep=sleeps.append, min_interval=0, **kw), calls, sleeps


def test_retries_5xx_then_succeeds():
    client, calls, sleeps = _client(httpx.Response(503), httpx.Response(200, json=OK_BODY))
    assert client.routes().ok is True
    assert len(calls) == 2 and sleeps == [2.0]


def test_gives_up_after_max_retries():
    client, calls, _ = _client(httpx.Response(502), max_retries=2)
    with pytest.raises(ApiError) as info:
        client.routes()
    assert info.value.status_code == 502 and len(calls) == 3


def test_4xx_is_not_retried():
    client, calls, _ = _client(httpx.Response(404))
    with pytest.raises(ApiError) as info:
        client.routes()
    assert info.value.status_code == 404 and len(calls) == 1


def test_network_error_is_retried_then_reported():
    def boom(request):
        raise httpx.ConnectError("boom")

    client = AmtsClient(transport=httpx.MockTransport(boom), sleep=lambda s: None, min_interval=0, max_retries=1)
    with pytest.raises(ApiError, match="network error"):
        client.routes()


def test_non_json_body_is_an_api_error():
    client, _, _ = _client(httpx.Response(200, text="<html>maintenance</html>"))
    with pytest.raises(ApiError, match="not JSON"):
        client.routes()


# ---- bodies that are not a plain JSON object (seen on the first real run) ----


def test_json_inside_a_json_string_is_unwrapped():
    inner = json.dumps(OK_BODY)
    client, _, _ = _client(httpx.Response(200, json=inner))  # the body is the JSON *string* "{...}"
    assert client.routes().ok is True


def test_plain_text_message_is_reported_with_its_text():
    client, _, _ = _client(httpx.Response(200, json="The request is invalid."))
    with pytest.raises(ApiError, match="The request is invalid"):
        client.routes()


def test_html_error_page_shows_where_it_starts():
    client, _, _ = _client(httpx.Response(200, text="<html><body>Gateway problem</body></html>"))
    with pytest.raises(ApiError, match="not JSON.*Gateway problem"):
        client.routes()


def test_read_timeout_is_reported_and_not_repeated():
    calls = []

    def slow(request):
        calls.append(request)
        raise httpx.ReadTimeout("slow")

    client = AmtsClient(transport=httpx.MockTransport(slow), sleep=lambda s: None, min_interval=0)
    with pytest.raises(ApiError, match="timed out"):
        client.routes()
    assert len(calls) == 1


def test_stop_eta_board_gets_a_longer_timeout(make_client):
    client, seen = make_client()
    client.routes()
    client.station_eta(1437)
    routes_req, eta_req = seen
    assert routes_req.extensions["timeout"]["read"] == api.READ_TIMEOUT_S
    assert eta_req.extensions["timeout"]["read"] == api.AVLS_READ_TIMEOUT_S > api.READ_TIMEOUT_S
