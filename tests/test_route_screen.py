"""Route screen with progress, the missing-bus section, the idle check and the map, on real 71/1sh data."""

import json
from datetime import datetime
from pathlib import Path

import httpx
import pytest

from amts.api import IST, AmtsClient
from amts.fleet import Fleet
from amts.masters import Masters, Shapes
from amts.tui import ESC, App, GridScreen, main

FIXTURES = Path(__file__).parent / "fixtures"
ENTER = 10


def load(name):
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def bus_trip_answer(regno, *, lat, lon, with_trip, heading=45, gps="25-12-2026 19:39:10"):
    """The shape of a per-bus answer, from the real one, with our own position."""
    body = load("vehicle_trip")
    live = body["LiveLocation"] if "LiveLocation" in body else body["data"]["LiveLocation"]
    live = live[0] if isinstance(live, list) else live
    live.update(latitude=lat, longitude=lon, vehiclenumber=regno, heading=heading)
    live["lastrefreshon"] = gps
    if not with_trip:
        live["routeno"] = ""
        body["RouteDetails"] = []
        body["Message"] = "No data found"
    return body


@pytest.fixture
def server():
    """A fake AMTS server. `state` lets a test change what it answers."""
    state = {"calls": [], "trip": {}}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content) if request.content else {}
        state["calls"].append((path, body))
        if path.endswith("SearchByRouteDetails_v4"):
            return httpx.Response(200, json=state.get("route") or load("route_tracking_full"))
        if path.endswith("GetRoutePathData"):
            return httpx.Response(200, json=load(f"shape_{body['routeid']}"))
        if path.endswith("GetVehicleTripDetails_v2"):
            reg = body["vehicleregno"]
            if reg in state["trip"]:
                return httpx.Response(200, json=state["trip"][reg])
            return httpx.Response(
                200, json={"Message": "No data found", "IsSuccess": False, "RowCount": 0, "Data": None}
            )
        return httpx.Response(404)

    state["handler"] = handler
    return state


@pytest.fixture
def app(tmp_path, server):
    client = AmtsClient(transport=httpx.MockTransport(server["handler"]), min_interval=0, sleep=lambda s: None)
    masters = Masters(tmp_path / "masters")
    a = App(
        client,
        masters,
        fleet=Fleet(tmp_path / "fleet.db"),
        shapes=Shapes(tmp_path),
        log_dir=tmp_path / "logs",
    )
    a.tmp = tmp_path
    a.clock = lambda: datetime(2026, 12, 25, 19, 39, 30, tzinfo=IST)  # 20 s after the GPS time of the fake answers
    return a


def open_route(app):
    app.go("route", route_id=4508, title="71/1sh-D")
    app.fetch_live(app.target)


def text(app, h=34, w=120):
    scr = GridScreen(h, w)
    app.draw(scr)
    return scr.text()


def key(app, *keys):
    for k in keys:
        app.on_key(ord(k) if isinstance(k, str) else k)


def wait_idle(app):
    import time

    for _ in range(200):
        if not app.idle_running:
            return
        time.sleep(0.02)
    raise AssertionError("idle check did not finish")


def test_route_screen_shows_progress_and_next_stop(app):
    open_route(app)
    t = text(app)
    assert "Bus         Type    Trip   GPS age    Progress  Next stop" in t
    row = next(ln for ln in t.splitlines() if "ABAC-71" in ln)
    assert "%" in row and "next " in row
    assert "no progress" not in t


def test_route_screen_records_every_bus_in_the_registry(app):
    open_route(app)
    rows = app.fleet.all()
    assert {r.route_no for r in rows} == {"71/1sh"}
    assert len(rows) == 7  # 5 down + 2 up in the saved answer
    assert app.missing["71/1sh"] == []


def test_a_bus_missing_from_tracking_is_listed_after_the_live_ones(app, server):
    app.fleet.record([("71/1sh", "ABAC-66", 1605)], "route", when="2026-12-24T09:00:00+05:30")
    open_route(app)
    t = text(app)
    assert "Seen on this route before, not in the live list now (1)" in t
    assert "ABAC-66" in t and "last seen on this route 2026-12-24 09:00" in t
    # it is a selectable row: the cursor can move onto it and Enter opens that bus
    rows = app.route_rows()
    assert [r.kind for r in rows][-1] == "idle" and rows[-1].vehicle_id == 1605
    app.view.cursor = len(rows) - 1
    key(app, ENTER)
    assert app.view.mode == "bus" and app.view.state["vehicle_id"] == 1605


def test_i_checks_missing_buses_and_shows_where_they_are(app, server):
    leg_stop = None
    app.fleet.record([("71/1sh", "ABAC-66", 1605), ("71/1sh", "ABAC-99", 1699)], "route")
    open_route(app)
    # ABAC-66: no trip, but GPS right on the route; ABAC-99: far away
    down = app.live[app.target].view.directions[0]
    leg_stop = down.stops[20]
    server["trip"]["ABAC-66"] = bus_trip_answer("ABAC-66", lat=leg_stop.lat, lon=leg_stop.lon, with_trip=False)
    server["trip"]["ABAC-99"] = bus_trip_answer("ABAC-99", lat=23.30, lon=72.90, with_trip=True)
    key(app, "i")
    wait_idle(app)
    r66 = app.idle["71/1sh"]["abac66"]
    assert r66.error is None and not r66.has_trip and r66.direction is not None
    assert "on the route" in r66.verdict and "of the way to" in r66.verdict and r66.assumed
    r99 = app.idle["71/1sh"]["abac99"]
    assert r99.state == "on trip" and r99.direction is None and not r99.assumed
    t = text(app)
    assert "[ASSUMED]" in t and "has a trip now" in t and "checked 2 buses just now" in t
    log = (app.tmp / "logs" / "idle_checks.csv").read_text(encoding="utf-8").splitlines()
    assert len(log) == 3 and "ABAC-66" in log[1] and "True" in log[1]


def test_check_makes_one_request_per_bus_and_at_most_the_limit(app, server):
    from amts.idle import MAX_CHECK

    app.fleet.record([("71/1sh", f"ABAC-{n}", 5000 + n) for n in range(100, 100 + MAX_CHECK + 5)], "route")
    open_route(app)
    before = len([c for c in server["calls"] if c[0].endswith("GetVehicleTripDetails_v2")])
    key(app, "i")
    wait_idle(app)
    after = len([c for c in server["calls"] if c[0].endswith("GetVehicleTripDetails_v2")])
    assert after - before == MAX_CHECK
    assert len(app.idle["71/1sh"]) == MAX_CHECK


def test_a_failed_check_shows_the_reason_and_does_not_stop_the_rest(app, server):
    app.fleet.record([("71/1sh", "ABAC-1", None), ("71/1sh", "ABAC-2", 1602)], "route")
    open_route(app)
    server["trip"]["ABAC-2"] = bus_trip_answer("ABAC-2", lat=23.1, lon=72.5, with_trip=False)
    key(app, "i")
    wait_idle(app)
    assert app.idle["71/1sh"]["abac1"].error  # no vehicle ID in the registry or the saved lists
    assert app.idle["71/1sh"]["abac2"].error is None
    assert "check failed" in text(app)


def test_i_with_nothing_missing_says_so(app):
    open_route(app)
    key(app, "i")
    assert "nothing to check" in app.message


def test_map_opens_on_the_selected_bus_and_keys_work(app):
    open_route(app)
    key(app, "j")  # cursor on the second bus of the first direction
    key(app, "m")
    assert app.view.mode == "map" and app.view.state["sel"] == 1
    t = text(app)
    assert "Map 71/1sh-D" in t and "Gandhinagar University -> Lal Darwaja" in t
    assert "of the way" in t and "next stop:" in t
    vp0 = app.view.state["vp"]
    key(app, "+")
    assert app.view.state["vp"].m_per_col < vp0.m_per_col
    key(app, "-", "-")
    assert app.view.state["vp"].m_per_col > vp0.m_per_col / 1.5
    key(app, "h")
    x = app.view.state["vp"].x
    key(app, "l")
    assert app.view.state["vp"].x > x
    key(app, "b")
    assert app.view.state["sel"] == 2
    key(app, "c")
    key(app, "0")
    assert app.view.state["vp"] is None
    text(app)  # refits
    assert app.view.state["vp"] is not None
    key(app, "d")
    assert app.view.state["dir_idx"] == 1 and "Lal Darwaja -> Gandhinagar University" in text(app)
    key(app, ESC)
    assert app.view.mode == "route"


def test_map_shows_checked_idle_bus_with_a_question_mark(app, server):
    app.fleet.record([("71/1sh", "ABAC-66", 1605)], "route")
    open_route(app)
    down = app.live[app.target].view.directions[0]
    s = down.stops[20]
    server["trip"]["ABAC-66"] = bus_trip_answer("ABAC-66", lat=s.lat, lon=s.lon, with_trip=False, heading=200)
    key(app, "i")
    wait_idle(app)
    key(app, "m")
    result = app.idle["71/1sh"]["abac66"]
    if result.direction is not down:  # the bus may match the other direction; show that one
        key(app, "d")
    assert "66v?" in text(app) or "66^?" in text(app) or "66<?" in text(app) or "66>?" in text(app)


def test_map_without_a_route_line_says_why(app):
    open_route(app)
    from amts.geo import Leg

    app.legs[4508] = Leg.bad("test reason")
    key(app, "m")
    assert "no map for this direction: test reason" in text(app)
    key(app, ESC)
    assert "no progress: test reason" in text(app)


def test_small_terminal_does_not_crash(app):
    open_route(app)
    key(app, "m")
    for h, w in ((8, 40), (6, 40), (5, 30), (40, 200)):
        text(app, h, w)


def test_cli_fleet_prints_and_exports(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("AMTS_DATA_DIR", str(tmp_path))
    Fleet(tmp_path / "fleet.db").record(
        [("71/1sh", "ABAC-66", 1605), ("101sh", "ABAC-66", 1605), ("71/1sh", "AEEV-17", 1700)], "route"
    )
    assert main(["fleet"]) == 0
    out = capsys.readouterr().out
    assert "71/1sh  (2 buses)" in out and "also seen on: 101sh" in out
    assert main(["fleet", "--route", "101sh"]) == 0
    assert "ABAC-66" in capsys.readouterr().out
    csv_path = tmp_path / "fleet.csv"
    assert main(["fleet", "--csv", str(csv_path)]) == 0
    assert len(csv_path.read_text(encoding="utf-8").splitlines()) == 4


# ---- guesses about buses that have no trip ----


def check(app):
    key(app, "i")
    wait_idle(app)
    return app.idle["71/1sh"]


def test_first_check_assigns_the_route_as_assumed_and_a_second_check_sees_the_movement(app, server):
    app.fleet.record([("71/1sh", "ABAC-66", 1605)], "route")
    open_route(app)
    down = app.live[app.target].view.directions[0]
    along = app.legs[4508].progress(down.stops[20].lat, down.stops[20].lon).bearing  # the way the road runs
    server["trip"]["ABAC-66"] = bus_trip_answer(
        "ABAC-66",
        lat=down.stops[20].lat,
        lon=down.stops[20].lon,
        with_trip=False,
        heading=along,
        gps="25-12-2026 19:39:10",
    )
    first = check(app)["abac66"]
    assert first.assumed and first.state == "on route" and first.assess.motion == "unknown"
    assert "[ASSUMED]" in text(app)
    saved = app.fleet.assumed_for("ABAC-66")
    assert (
        saved
        and saved.route_no == "71/1sh"
        and saved.to_name == "Lal Darwaja"
        and saved.basis.startswith("GPS heading")
    )

    # two minutes later the bus is two stops further on: now we know it moves, and which way
    server["trip"]["ABAC-66"] = bus_trip_answer(
        "ABAC-66", lat=down.stops[22].lat, lon=down.stops[22].lon, with_trip=False, gps="25-12-2026 19:41:10"
    )
    app.clock = lambda: datetime(2026, 12, 25, 19, 41, 20, tzinfo=IST)
    second = check(app)["abac66"]
    assert second.state == "moving" and second.assumed and second.direction.to == "Lal Darwaja"
    assert second.assess.basis == "movement along the line"
    assert "MOVING" in text(app)
    log = (app.tmp / "logs" / "idle_checks.csv").read_text(encoding="utf-8").splitlines()
    assert len(log) == 3 and ",moving," in log[2] and ",movement along the line," in log[2]


def test_a_bus_halted_at_the_route_end_is_marked_halted_and_shown_in_brackets_on_the_map(app, server):
    app.fleet.record([("71/1sh", "ABAC-66", 1605)], "route")
    open_route(app)
    down = app.live[app.target].view.directions[0]
    end = down.stops[-1]
    for t, clock in (("19:30:10", (19, 30, 20)), ("19:36:10", (19, 36, 20))):
        server["trip"]["ABAC-66"] = bus_trip_answer(
            "ABAC-66", lat=end.lat, lon=end.lon, with_trip=False, gps=f"25-12-2026 {t}"
        )
        app.clock = lambda c=clock: datetime(2026, 12, 25, *c, tzinfo=IST)
        r = check(app)["abac66"]
    assert r.state == "halted" and r.assess.motion == "still" and r.assumed
    assert "HALTED at Lal Darwaja" in text(app)
    saved = app.fleet.assumed_for("ABAC-66")
    assert saved.state == "halted" and saved.to_name == ""  # route known, direction not guessed
    key(app, "m")
    assert "(66)" in text(app)


def test_a_bus_last_seen_on_another_route_is_not_assigned_here(app, server):
    app.fleet.record([("71/1sh", "ABAC-66", 1605)], "route", when="2026-12-24T09:00:00+05:30")
    app.fleet.record([("101sh", "ABAC-66", 1605)], "route", when="2026-12-25T18:00:00+05:30")
    open_route(app)
    down = app.live[app.target].view.directions[0]
    server["trip"]["ABAC-66"] = bus_trip_answer(
        "ABAC-66", lat=down.stops[20].lat, lon=down.stops[20].lon, with_trip=False
    )
    r = check(app)["abac66"]
    assert not r.assumed and "last seen on 101sh more recently" in r.note
    assert app.fleet.assumed_for("ABAC-66") is None
    assert "last seen on 101sh more recently" in text(app)


def test_a_bus_that_turns_out_to_have_a_trip_is_recorded_under_that_route(app, server):
    app.fleet.record([("71/1sh", "ABAC-99", 1699)], "route")
    open_route(app)
    body = bus_trip_answer("ABAC-99", lat=23.30, lon=72.90, with_trip=True)
    body["LiveLocation"][0]["routeno"] = "101sh-U"
    body["RouteDetails"][0]["routeno"] = "101sh-U"
    server["trip"]["ABAC-99"] = body
    check(app)
    assert sorted(r.route_no for r in app.fleet.routes_of("ABAC-99")) == ["101sh", "71/1sh"]


def test_listing_in_route_tracking_removes_the_guess(app, server):
    app.fleet.record([("71/1sh", "ABAC-71", 1700)], "route")  # ABAC-71 is in the saved live list
    from amts.fleet import Assumed

    app.fleet.set_assumed(Assumed("ABAC-71", "71/1sh", 4508, "Lal Darwaja", "moving", "x", 40.0, "t", "t"))
    open_route(app)
    assert app.fleet.assumed_for("ABAC-71") is None


def test_last_listed_position_is_shown_for_a_missing_bus(app, server):
    open_route(app)  # the live buses get a "last trip" position
    # pretend ABAC-71 left the list: the registry knows it and it is no longer in tracking
    route = app.live[app.target].view
    route.directions[0].buses = [b for b in route.directions[0].buses if b.number != "ABAC-71"]
    app.missing["71/1sh"] = [s for s in app.fleet.buses_of("71/1sh") if s.regno == "ABAC-71"]
    t = text(app)
    assert "last listed with a trip at" in t and "of the way to Lal Darwaja" in t


def test_bus_screen_keeps_gps_fixes_for_later_comparison(app, server):
    server["trip"]["ABAC-66"] = bus_trip_answer("ABAC-66", lat=23.1, lon=72.5, with_trip=False)
    app.go("bus", vehicle_id=1605, regno="ABAC-66")
    app.fetch_live(app.target)
    assert app.fleet.fixes_before("ABAC-66", "2999-01-01T00:00:00+05:30")


def test_old_idle_log_with_other_columns_is_moved_aside(tmp_path):
    from amts.fleet import IDLE_LOG_HEADER, log_idle

    path = tmp_path / "idle_checks.csv"
    path.write_text("checked_at,route_no,regno\nx,y,z\n", encoding="utf-8")
    log_idle(path, [""] * len(IDLE_LOG_HEADER))
    assert (tmp_path / "idle_checks_old.csv").exists()
    assert path.read_text(encoding="utf-8").splitlines()[0] == ",".join(IDLE_LOG_HEADER)


def test_cli_fleet_shows_the_assumed_guess(tmp_path, capsys, monkeypatch):
    from amts.fleet import Assumed

    monkeypatch.setenv("AMTS_DATA_DIR", str(tmp_path))
    f = Fleet(tmp_path / "fleet.db")
    f.record([("71/1sh", "ABAC-66", 1605)], "route")
    f.set_assumed(
        Assumed("ABAC-66", "71/1sh", 4508, "Lal Darwaja", "moving", "x", 40.0, "t", "2026-12-25T19:41:20+05:30")
    )
    assert main(["fleet"]) == 0
    assert "ASSUMED (our guess, 2026-12-25T19:41): moving towards Lal Darwaja" in capsys.readouterr().out
