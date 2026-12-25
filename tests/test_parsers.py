"""Raw live JSON -> the small dataclasses the screen uses."""

from datetime import datetime, timedelta

from amts.api import (
    IST,
    age_seconds,
    estimate_minutes,
    parse_api_time,
    parse_board,
    parse_bus_trip,
    parse_envelope,
    parse_route_live,
)


def test_api_time_is_indian_time():
    t = parse_api_time("25-12-2026 13:59:20")
    assert t == datetime(2026, 12, 25, 13, 59, 20, tzinfo=IST)
    assert parse_api_time(None) is None and parse_api_time("garbage") is None
    assert age_seconds(t, t + timedelta(seconds=90)) == 90


def test_route_live_has_both_directions(load_fixture):
    live = parse_route_live(parse_envelope(load_fixture("route_tracking")))
    assert live.route_no == "71/1sh"
    assert [d.route_id for d in live.directions] == [4508, 4519]  # down first, then up
    down, up = live.directions
    assert (down.frm, down.to) == ("Gandhinagar University", "Lal Darwaja")
    assert (up.frm, up.to) == ("Lal Darwaja", "Gandhinagar University")
    assert down.stop_count == 3  # fixture is trimmed to 3 stops
    bus = up.buses[0]
    assert bus.number == "ABAC-65" and bus.service == "AC" and bus.vehicle_id == 1604
    assert bus.last_refresh == datetime(2026, 12, 25, 13, 59, 25, tzinfo=IST)
    assert (bus.lat, bus.lon) == (23.162209999999998, 72.462643)


def test_route_live_survives_empty_directions():
    env = parse_envelope({"up": {"data": [], "mapData": []}, "down": None, "issuccess": True})
    live = parse_route_live(env)
    assert live.route_no == "" and len(live.directions) == 1
    assert live.directions[0].frm == "up" and live.directions[0].buses == []


def test_bus_trip_maps_stop_status(load_fixture):
    trip = parse_bus_trip(parse_envelope(load_fixture("vehicle_trip")))
    assert trip.has_trip and trip.number == "ABAC-64" and trip.route_no == "71/1sh-D"
    assert trip.next_stop == "Deshwali Society" and trip.prev_stop == "Arjun Ashram"
    assert trip.stops[0].name == "Gandhinagar University"
    assert {s.status for s in trip.stops} <= {"arrived", "upcoming", "Skipped"}


def test_bus_trip_without_active_trip_keeps_live_location():
    env = parse_envelope(
        {
            "RouteDetails": [],
            "LiveLocation": [{"vehiclenumber": "ABAC-64", "latitude": 23.0, "longitude": 72.5, "nextstop": ""}],
            "Message": "No data found",
            "Issuccess": True,
        }
    )
    trip = parse_bus_trip(env)
    assert not trip.has_trip and trip.number == "ABAC-64" and trip.stops == []
    assert (trip.lat, trip.lon) == (23.0, 72.5)


def test_estimate_minutes():
    assert estimate_minutes("Arriving") == 0
    assert estimate_minutes("8 Min") == 8
    assert estimate_minutes("12 min") == 12
    assert estimate_minutes("N/A") is None


def test_board_is_sorted_soonest_first(load_fixture):
    body = load_fixture("station_eta")
    import json

    rows = json.loads(body["data"])
    rows[0]["estimate"], rows[1]["estimate"], rows[2]["estimate"] = "9 Min", "Arriving", "Soon-ish"
    body["data"] = json.dumps(rows)
    board = parse_board(parse_envelope(body))
    assert [r.estimate for r in board.rows] == ["Arriving", "9 Min", "Soon-ish"]  # unknown text goes last
    assert board.stop_name == rows[0]["stopname"]
