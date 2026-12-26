# ruff: noqa: F811, F401
"""A bus on the map of its route: from the bus screen (v) and from a missing-bus row on the route screen."""

from test_route_screen import (  # noqa: F401 (fixtures)
    app,
    bus_trip_answer,
    check,
    key,
    open_route,
    server,
    text,
    wait_idle,
)

ROUTES = [
    {"strRouteId": "4508", "strRouteNo": "71/1sh-D"},
    {"strRouteId": "4519", "strRouteNo": "71/1sh-U"},
]


def open_bus(app, regno, vid):
    app.masters._rows["routes"] = ROUTES
    app.go("bus", vehicle_id=vid, regno=regno)
    app.fetch_live(app.target)


def stops_of(app):
    return app.live[("route", 4508)].view.directions[0].stops


def put_trip(server, regno, lat, lon, with_trip=False):
    server["trip"][regno] = bus_trip_answer(regno, lat=lat, lon=lon, with_trip=with_trip)


# ---- from the bus screen ----


def test_a_bus_with_a_trip_opens_the_map_of_its_trip_route_with_the_bus_selected(app, server):
    open_route(app)  # fills the route's data: ABAC-65 is in the second direction's live list
    other = app.live[("route", 4508)].view.directions[1].buses[0]
    assert other.number == "ABAC-65"
    put_trip(server, "ABAC-65", other.lat, other.lon, with_trip=True)
    open_bus(app, "ABAC-65", other.vehicle_id)
    key(app, "m")
    assert app.view.mode == "map" and app.view.state["route_id"] == 4508
    t = text(app)
    d = app.live[app.target].view.directions[app.view.state["dir_idx"]]
    assert d is app.live[app.target].view.directions[1]  # the direction that lists it was chosen
    assert d.buses[app.view.state["sel"]].number == "ABAC-65"  # and it is the selected bus
    assert "ABAC-65" in t and "of the way" in t


def test_a_bus_without_a_trip_far_from_the_line_is_drawn_with_a_bang_and_says_how_far(app, server):
    app.fleet.record([("71/1sh", "ABAC-99", 1699)], "route", when="2026-12-25T10:00:00+05:30")
    open_route(app)
    put_trip(server, "ABAC-99", 23.20, 72.80)  # kilometres from the line
    open_bus(app, "ABAC-99", 1699)
    t = text(app)  # the bus screen first: what is saved about it
    assert "No active trip" in t and "Saved about this bus" in t and "seen on route 71/1sh" in t
    key(app, "m")
    assert app.view.mode == "map" and app.view.state["focus"]["regno"] == "ABAC-99"
    t = text(app)
    assert "99?!" in t  # no trip (?) and away from the line (!)
    assert "away from the route line" in t and "position from the bus screen" in t
    assert "the route it was seen on last" in t  # why this route was chosen


def test_a_bus_without_a_trip_on_the_line_says_where_along_it(app, server):
    app.fleet.record([("71/1sh", "ABAC-99", 1699)], "route")
    open_route(app)
    s = stops_of(app)[20]
    put_trip(server, "ABAC-99", s.lat, s.lon)
    open_bus(app, "ABAC-99", 1699)
    key(app, "m")
    t = text(app)
    assert "on the route line" in t and "of the way to" in t and "99?" in t and "99?!" not in t


def test_the_last_listed_position_is_used_when_the_server_has_none(app, server):
    from amts.fleet import TripFix

    s = stops_of(app)[10] if ("route", 4508) in app.live else None
    open_route(app)
    s = stops_of(app)[10]
    app.fleet.record_trip_fixes(
        [TripFix("ABAC-98", "71/1sh", 4508, "Lal Darwaja", s.lat, s.lon, "2026-12-25T18:00:00+05:30")]
    )
    open_bus(app, "ABAC-98", 1698)  # the server answers "no data found", no position
    t = text(app)
    assert "last listed with a trip: route 71/1sh" in t
    key(app, "m")
    t = text(app)
    assert "the last time a route listed it" in t and "the last route that listed it with a trip" in t


def test_no_position_or_no_route_gives_a_message_not_a_crash(app, server):
    open_bus(app, "ABAC-97", 1697)  # nothing known at all
    key(app, "m")
    assert app.view.mode == "bus" and "no position is known" in app.message
    put_trip(server, "ABAC-97", 23.03, 72.58)  # a position, but no route anywhere
    app.fetch_live(app.target)
    key(app, "m")
    assert app.view.mode == "bus" and "no route is known" in app.message


def test_a_route_that_is_not_in_the_saved_list_says_so(app, server):
    app.fleet.record([("999x", "ABAC-96", 1696)], "route")
    put_trip(server, "ABAC-96", 23.03, 72.58)
    open_bus(app, "ABAC-96", 1696)
    key(app, "m")
    assert app.view.mode == "bus" and "route 999x is not in the saved route list" in app.message


# ---- from the route screen ----


def test_m_on_a_missing_bus_row_shows_that_bus_on_the_route(app, server):
    app.fleet.record([("71/1sh", "ABAC-77", 1677)], "route", when="2026-12-25T10:00:00+05:30")
    open_route(app)
    s = stops_of(app)[30]
    put_trip(server, "ABAC-77", s.lat, s.lon)
    check(app)
    key(app, curses_end())  # the cursor goes to the last row: the missing bus
    key(app, "m")
    assert app.view.mode == "map" and app.view.state["focus"]["regno"] == "ABAC-77"
    t = text(app)
    assert "ABAC-77" in t and "position from a check of this bus" in t and "seen on this route before" in t


def test_m_on_a_missing_bus_with_no_known_position_says_so(app):
    app.fleet.record([("71/1sh", "ABAC-77", 1677)], "route")
    open_route(app)
    key(app, curses_end())
    key(app, "m")
    assert app.view.mode == "route" and "no position known for ABAC-77" in app.message


def test_c_centres_on_the_chosen_bus(app, server):
    app.fleet.record([("71/1sh", "ABAC-99", 1699)], "route")
    open_route(app)
    put_trip(server, "ABAC-99", 23.20, 72.80)
    open_bus(app, "ABAC-99", 1699)
    key(app, "m")
    text(app)
    x0 = app.view.state["vp"].x
    key(app, "+", "+", "+", "c")
    assert app.view.state["vp"].x != x0
    assert "99?!" in text(app)  # centred, so it is on screen even after zooming in


# ---- stop names ----


def test_stop_names_appear_when_zoomed_in_but_not_far_out(app):
    open_route(app)
    d = app.live[app.target].view.directions[0]
    middle = {s.name for s in d.stops[1:-1]}
    key(app, "m")
    far = text(app, 40, 140)
    n_far = sum(1 for n in middle if n[:24] in far)  # the next and previous stop are named in the info lines
    for _ in range(5):
        key(app, "+")
    key(app, "c")
    near = text(app, 40, 140)
    assert sum(1 for n in middle if n[:24] in near) >= n_far + 3


def curses_end():
    import curses

    return curses.KEY_END
