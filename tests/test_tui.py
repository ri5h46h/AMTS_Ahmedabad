"""The screen logic, drawn into a text grid (no real terminal needed)."""

import curses
import time

import httpx

from amts.api import Board, BoardRow, BusTrip, StopRow
from amts.status import Check
from amts.tui import ESC, App, GridScreen, Live, fit, gps_style, short_age

ENTER = 10


def key(app, *keys):
    for k in keys:
        app.on_key(ord(k) if isinstance(k, str) else k)


def typed(app, text):
    key(app, *text)


def screen(app, h=30, w=110):
    scr = GridScreen(h, w)
    app.draw(scr)
    return scr.text()


def make_app(masters, make_client, overrides=None):
    client, seen = make_client(overrides)
    return App(client, masters), seen


def test_home_shows_saved_lists(masters, make_client):
    app, _ = make_app(masters, make_client)
    text = screen(app)
    assert "AMTS Ahmedabad | home" in text and "Saved lists" in text
    line = next(ln for ln in text.splitlines() if ln.strip().startswith("routes"))
    assert " 3 " in line and "updated never" in line  # the test lists were never downloaded
    assert "r find a route" in text


def test_q_quits_from_home_only(masters, make_client):
    app, _ = make_app(masters, make_client)
    key(app, "?")
    assert app.view.mode == "help"
    key(app, "q")
    assert app.view.mode == "home" and not app.quit
    key(app, "q")
    assert app.quit


def test_route_search_to_live_view_and_back(masters, make_client):
    app, _ = make_app(masters, make_client)
    key(app, "r")
    assert app.view.mode == "search"
    typed(app, "101sh")  # 'q' and other keys are plain text while searching
    assert [r["strRouteNo"] for r in app.results] == ["101sh-D", "101sh-U"]
    text = screen(app)
    assert "route number or name> 101sh_" in text and "101sh-D" in text and "P.D.P.U. Cross Road" in text
    key(app, curses.KEY_DOWN, ENTER)
    assert app.view.mode == "route"
    assert app.target == ("route", int(app.results[1]["strRouteId"]))  # the second result, 101sh-U
    app.fetch_live(app.target)
    text = screen(app)
    assert "Route 101sh-U" in text and "updated" in text
    assert "Gandhinagar University -> Lal Darwaja" in text and "ABAC-65" in text
    key(app, ESC)
    assert app.view.mode == "home"  # the search screen is not left on the stack


def test_search_editing_keys(masters, make_client):
    app, _ = make_app(masters, make_client)
    key(app, "v")
    typed(app, "aeev")
    n = len(app.results)
    assert n >= 1
    key(app, curses.KEY_BACKSPACE, curses.KEY_BACKSPACE)
    assert app.query == "ae" and len(app.results) >= n
    key(app, ESC)
    assert app.view.mode == "home" and app.target is None


def test_no_match_message(masters, make_client):
    app, _ = make_app(masters, make_client)
    key(app, "/")
    typed(app, "zzzzzz")
    assert "Nothing matches." in screen(app)


def test_route_to_bus_and_back(masters, make_client):
    app, _ = make_app(masters, make_client)
    key(app, "r")
    typed(app, "101")
    key(app, ENTER)
    app.fetch_live(app.target)
    key(app, curses.KEY_DOWN)  # second bus in the list
    key(app, ENTER)
    assert app.view.mode == "bus" and app.target[0] == "bus"
    app.fetch_live(app.target)
    text = screen(app)
    assert "Bus " in text and "Stop" in text and "API status" in text
    key(app, ESC)
    assert app.view.mode == "route"
    key(app, ESC)
    assert app.view.mode == "home"


def test_bus_screen_starts_on_first_upcoming_stop(masters, make_client):
    app, _ = make_app(masters, make_client)
    app.go("bus", vehicle_id=1675, regno="ABAC-64")
    stops = [StopRow(f"Stop {i}", "10:00", "10:05", "", "Skipped" if i < 3 else "upcoming") for i in range(8)]
    trip = BusTrip(
        "ABAC-64", "71/1sh-D", "A - B", "Running", "AC", None, 23.0, 72.5, "Somewhere", "Stop 2", "Stop 3", stops, True
    )
    app.live[app.target] = Live(trip, time.time())
    screen(app)
    assert app.view.cursor == 3
    key(app, curses.KEY_DOWN, curses.KEY_DOWN)
    assert app.view.cursor == 5
    key(app, curses.KEY_END)
    assert app.view.cursor == 7
    key(app, curses.KEY_DOWN)  # clamps
    assert app.view.cursor == 7
    assert "Stop 7" in screen(app, h=14)  # scrolled so the cursor is visible


def test_bus_without_trip(masters, make_client):
    app, _ = make_app(masters, make_client)
    app.go("bus", vehicle_id=1, regno="X-1")
    trip = BusTrip("X-1", "", "", "", "", None, 23.0, 72.5, "", "", "", [], False)
    app.live[app.target] = Live(trip, time.time())
    assert "No active trip" in screen(app)


def test_stop_search_to_board_and_open_bus(masters, make_client):
    app, _ = make_app(masters, make_client)
    key(app, "/")
    typed(app, "karnavati")
    key(app, ENTER)
    assert app.view.mode == "board" and app.target == ("board", 561)
    app.fetch_live(app.target)
    text = screen(app)
    assert "Stop Karnavati Club" in text and "Route" in text and "Towards" in text
    # a bus that is in the saved vehicle list opens its bus screen
    app.live[app.target] = Live(
        Board("Karnavati Club", [BoardRow("33", "Vasna", "AEEV165", "AC", "Arriving", 0)]), time.time()
    )
    key(app, ENTER)
    assert app.view.mode == "bus" and app.target[:2] == ("bus", 2091)


def test_board_bus_not_in_saved_list_gives_a_message(masters, make_client):
    app, _ = make_app(masters, make_client)
    app.go("board", station_id=1, title="X")
    app.live[app.target] = Live(Board("X", [BoardRow("33", "Vasna", "ZZZ-999", "AC", "5 Min", 5)]), time.time())
    key(app, ENTER)
    assert app.view.mode == "board"
    assert "not in the saved vehicle list" in screen(app)


def test_failed_refresh_keeps_old_data_and_shows_problem(masters, make_client):
    client, _ = make_client()
    app = App(client, masters)
    app.go("route", route_id=4508, title="71/1sh")
    app.fetch_live(app.target)
    good = app.live[app.target].view
    # now the server breaks
    failing, _ = make_client({"/WebportalBusTracking/SearchByRouteDetails_v4": httpx.Response(503)})
    app.client = failing
    app.fetch_live(app.target)
    live = app.live[app.target]
    assert live.view is good and "HTTP 503" in live.error
    text = screen(app)
    assert "problem: HTTP 503" in text and "ABAC-65" in text  # old buses still on screen


def test_odd_answer_does_not_crash_the_fetch(masters, make_client):
    client, _ = make_client({"/WebportalBusTracking/SearchByRouteDetails_v4": httpx.Response(200, json=[1, 2, 3])})
    app = App(client, masters)
    app.go("route", route_id=4508, title="x")
    app.fetch_live(app.target)
    assert app.live[app.target].view is None and app.live[app.target].error
    assert "problem" in screen(app)


def test_status_screen(masters, make_client):
    app, _ = make_app(masters, make_client)
    key(app, "t")
    for _ in range(100):  # wait for the thread
        if not app.status_running:
            break
        time.sleep(0.02)
    assert app.view.mode == "status" and app.status_checks
    app.status_checks.append(Check("odd", "x", "FAIL", 1.0, "boom"))
    text = screen(app)
    assert "Endpoint status" in text and "route_tracking" in text and "FAIL" in text


def test_f_on_a_live_screen_wakes_the_fetcher(masters, make_client):
    app, _ = make_app(masters, make_client)
    app.go("route", route_id=4508, title="x")
    app.wake.clear()
    key(app, "f")
    assert app.wake.is_set()


def test_live_thread_fetches_on_entering_a_screen(masters, make_client):
    app, _ = make_app(masters, make_client)
    app.start_live_thread()
    app.go("route", route_id=4508, title="71/1sh")
    for _ in range(100):
        if app.target in app.live:
            break
        time.sleep(0.02)
    app.quit = True
    app.wake.set()
    assert app.live[("route", 4508)].view is not None


def test_tiny_terminal_does_not_crash(masters, make_client):
    app, _ = make_app(masters, make_client)
    assert "too small" in screen(app, h=4, w=30)


def test_every_screen_draws_in_a_narrow_terminal(masters, make_client):
    app, _ = make_app(masters, make_client)
    for k in "?rv/t":
        key(app, k)
        screen(app, h=12, w=50)
        key(app, ESC)


def test_small_helpers():
    assert fit("abcdef", 4) == "abc~" and fit("ab", 4) == "ab  " and fit("x", 0) == ""
    assert short_age(30) == "30s" and short_age(300) == "5m" and short_age(7200) == "2.0h" and short_age(None) == "?"
    assert gps_style(10) == "ok" and gps_style(300) == "warn" and gps_style(5000) == "err" and gps_style(None) == "dim"
