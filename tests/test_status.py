import json

import httpx

from amts.status import check_all, format_check


def by_name(checks):
    return {c.name: c for c in checks}


def test_everything_ok(masters, make_client):
    client, seen = make_client()
    checks = by_name(check_all(client, masters))
    assert {c.state for c in checks.values()} == {"OK"}
    assert {
        "routes",
        "stations",
        "vehicles",
        "route_tracking",
        "route_shape",
        "route_schedule",
        "trip_detail",
        "vehicle_trip",
        "station_eta",
        "station_timetable",
    } <= set(checks)
    assert "stations_between" not in checks  # sample stops 2408/1437 are not in the tiny test list
    paths = [r.url.path for r in seen]
    assert paths.count("/WebportalBusTracking/SearchByRouteDetails_v4") == 1  # one call per endpoint


def test_one_dead_endpoint_does_not_stop_the_rest(masters, make_client):
    client, _ = make_client({"/WebportalBusTracking/SearchByRouteDetails_v4": httpx.Response(500)})
    checks = by_name(check_all(client, masters))
    assert checks["route_tracking"].state == "FAIL" and "HTTP 500" in checks["route_tracking"].note
    assert checks["station_eta"].state == "OK"


def test_no_data_is_reported_as_no_data_not_failure(masters, make_client):
    nodata = {"RouteDetails": [], "LiveLocation": [], "Message": "No data found", "Issuccess": True}
    client, _ = make_client({"/WebportalBusTracking/GetVehicleTripDetails_v2": nodata})
    assert by_name(check_all(client, masters))["vehicle_trip"].state == "NO DATA"


def test_bad_master_download_is_a_warning_and_keeps_old_copy(masters, make_client):
    client, _ = make_client({"/WebportalMasters/GetStationList": httpx.Response(503)})
    checks = by_name(check_all(client, masters))
    assert checks["stations"].state == "WARN" and "old copy kept" in checks["stations"].note
    assert masters.count("stations") == 3


def test_check_calls_the_callback_as_results_arrive(masters, make_client):
    client, _ = make_client()
    got = []
    check_all(client, masters, on_check=got.append)
    assert got[0].name == "routes" and len(got) >= 10


def test_format_line(masters, make_client):
    client, _ = make_client()
    line = format_check(check_all(client, masters)[0])
    assert line.startswith("routes") and "OK" in line


def test_vehicle_sample_is_a_bus_that_is_running_now(masters, make_client, load_fixture):
    client, seen = make_client()
    check_all(client, masters)
    request = next(r for r in seen if r.url.path == "/WebportalBusTracking/GetVehicleTripDetails_v2")
    sent = json.loads(request.content)
    # the first bus in the route-tracking fixture (down direction), not the first bus in the master list
    first = load_fixture("route_tracking")["down"]["mapData"][0]
    assert sent == {"vehicleid": first["vehicleid"], "vehicleregno": first["vehiclenumber"], "intTransportModeID": 2}
    assert sent["vehicleregno"] != masters.rows("vehicles")[0]["vehicleregno"]


def test_timetable_sample_uses_a_known_good_stop_when_available(masters, make_client, tmp_path):
    # stations list that contains 2408 (Vadsar Gam, which worked in the earlier live batch)
    rows = [{"stationid": 2408, "stationCode": "x", "displaysationname": "Vadsar Gam", "sationname": "Vadsar Gam"}]
    (masters.root / "stations.json").write_text(json.dumps({"data": rows, "issuccess": True}), encoding="utf-8")
    masters.load()
    client, seen = make_client(
        {"/WebportalMasters/GetStationList": {"data": rows, "issuccess": True, "message": "Success"}}
    )
    check_all(client, masters)
    request = next(r for r in seen if r.url.path == "/WebAPI/GetStationwiseBusTimeTableReport")
    assert json.loads(request.content)["parentgeofenceid"] == "2408"
