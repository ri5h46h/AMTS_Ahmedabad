# ruff: noqa: F811, F401
"""The web dashboard's API, on the same real fixtures as the explorer tests. No network, no real server."""

import json
import time
from datetime import datetime
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from test_route_screen import bus_trip_answer, load, server  # noqa: F401 (fixture)

from amts import gzcsv
from amts.api import IST, AmtsClient, parse_route_live
from amts.collector import POSITION_COLUMNS, RouteGroup
from amts.masters import Masters
from amts.web.app import create_app
from amts.web.service import Backend

NOW = datetime(2026, 12, 26, 12, 0, 0, tzinfo=IST)
ROUTES = [
    {
        "strRouteId": "4508",
        "strRouteNo": "71/1sh-D",
        "strFromStation": "Gandhinagar University",
        "strToStation": "Lal Darwaja",
    },
    {
        "strRouteId": "4509",
        "strRouteNo": "71/1sh-D-GV",
        "strFromStation": "Gandhinagar University",
        "strToStation": "Vadaj",
    },
    {
        "strRouteId": "4519",
        "strRouteNo": "71/1sh-U",
        "strFromStation": "Lal Darwaja",
        "strToStation": "Gandhinagar University",
    },
    {
        "strRouteId": "1790",
        "strRouteNo": "101sh-D",
        "strFromStation": "P.D.P.U. Cross Road",
        "strToStation": "Asarva Railway Station",
    },
]
VEHICLES = [
    {"vehicleid": 1605, "vehicleregno": "ABAC-66"},
    {"vehicleid": 1609, "vehicleregno": "ABAC-70"},
]


def write_masters(tmp_path):
    root = tmp_path / "masters"
    root.mkdir(exist_ok=True)
    stations = load("stations")
    for name, body in (
        ("routes", {**load("routes"), "data": ROUTES}),
        ("stations", stations),
        ("vehicles", {**load("vehicles"), "data": VEHICLES}),
    ):
        (root / f"{name}.json").write_text(json.dumps(body), encoding="utf-8")


@pytest.fixture
def backend(tmp_path, server):
    write_masters(tmp_path)
    client = AmtsClient(
        transport=httpx.MockTransport(server["handler"]), min_interval=0, sleep=lambda s: None, max_retries=0
    )
    be = Backend(
        tmp_path, client=client, masters=Masters(tmp_path).load(), auto_refresh=False, clock=lambda: NOW.timestamp()
    )
    yield be
    be.close()


@pytest.fixture
def web(backend):
    with TestClient(create_app(backend)) as c:
        yield c


def route_calls(server):
    return [p for p, _ in server["calls"] if p.endswith("SearchByRouteDetails_v4")]


def write_positions(backend, rows, day="2026-12-26"):
    path = backend.history.path("positions", day)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(gzcsv.pack(POSITION_COLUMNS, rows))


def row(
    regno, route, lat, lon, gps, *, fetched="2026-12-26T11:59:40+05:30", has_trip=1, flag="", source="route", vid=1609
):
    r = dict.fromkeys(POSITION_COLUMNS, "")
    r.update(
        fetched_at=fetched, gps_time=gps, regno=regno, vehicle_id=vid, route=route if has_trip else "", route_id=4508,
        to="Lal Darwaja", lat=lat, lon=lon, flag=flag, source=source, has_trip=has_trip, last_route=route,
    )  # fmt: skip
    return [r[c] for c in POSITION_COLUMNS]


# ---- pages and docs ----


def test_docs_openapi_and_both_pages_are_served(web):
    assert web.get("/docs").status_code == 200
    spec = web.get("/openapi.json").json()
    assert "/api/route" in spec["paths"] and "/api/collector/start" in spec["paths"]
    assert {t["name"] for t in spec["tags"]} >= {"routes", "buses", "fleet", "history", "collector"}
    for url in ("/", "/collector"):
        page = web.get(url)
        assert page.status_code == 200 and "text/html" in page.headers["content-type"]


# ---- routes ----


def test_route_search_groups_the_variants_of_one_route_number(web):
    got = web.get("/api/routes", params={"q": "71"}).json()
    assert [r["route"] for r in got] == ["71/1sh"]
    assert got[0]["route_id"] == 4508 and got[0]["variants"] == 3 and got[0]["to"] == "Lal Darwaja"
    assert web.get("/api/routes", params={"q": "nothing-here"}).json() == []


def test_open_route_gives_both_directions_stops_buses_and_progress(web, server):
    r = web.get("/api/route", params={"route": "71/1sh"}).json()
    assert r["route"] == "71/1sh" and r["source"] == "server" and not r["empty"]
    down, up = r["directions"]
    assert (down["route_id"], up["route_id"]) == (4508, 4519)
    assert len(down["stops"]) == 64 and len(up["stops"]) == 63 and len(down["buses"]) == 5 and len(up["buses"]) == 2
    assert down["leg"]["ok"] and down["leg"]["length_m"] > 10000
    first = down["buses"][0]
    assert first["progress"]["pct"] >= 0 and first["progress"]["next_stop"]
    assert "line" not in down  # the line is only sent when asked for
    assert [b["progress"]["arc_m"] for b in down["buses"]] == sorted(b["progress"]["arc_m"] for b in down["buses"])


def test_the_route_line_is_sent_only_when_asked_for(web):
    r = web.get("/api/route", params={"route": "71/1sh", "line": True}).json()
    line = r["directions"][0]["line"]
    assert len(line) > 100 and len(line[0]) == 2


def test_without_shapes_nothing_is_downloaded_and_progress_is_empty(web, server):
    r = web.get("/api/route", params={"route": "71/1sh", "shapes": False}).json()
    assert r["directions"][0]["leg"]["ok"] is False and r["directions"][0]["buses"][0]["progress"] is None
    assert not [p for p, _ in server["calls"] if p.endswith("GetRoutePathData")]


def test_a_young_answer_is_reused_and_an_old_one_is_asked_again(web, server, backend):
    web.get("/api/route", params={"route": "71/1sh"})
    web.get("/api/route", params={"route": "71/1sh"})
    assert len(route_calls(server)) == 1
    backend.clock = lambda: NOW.timestamp() + 30  # 30 s later the answer is too old
    web.get("/api/route", params={"route": "71/1sh"})
    assert len(route_calls(server)) == 2


def test_the_answer_the_collector_just_got_is_used_instead_of_asking(web, server, backend):
    view = parse_route_live(
        __import__("amts.api", fromlist=["parse_envelope"]).parse_envelope(load("route_tracking_full"))
    )
    backend.remember_route(RouteGroup("71/1sh", 4508, "71/1sh-D", 2), view, NOW.timestamp() - 3)
    r = web.get("/api/route", params={"route": "71/1sh"}).json()
    assert r["source"] == "collector" and route_calls(server) == []


def test_unknown_route_is_404_and_an_empty_route_says_so(web, server):
    assert web.get("/api/route", params={"route": "999"}).status_code == 404
    server["route"] = {"Message": "Data not found", "IsSuccess": False, "RowCount": 0, "Data": None}
    r = web.get("/api/route", params={"route": "71/1sh", "max_age_s": 0}).json()
    assert r["empty"] and r["directions"] == []


def test_a_server_failure_is_a_502_with_the_reason(web, server):
    server["route"] = {"Message": "boom", "IsSuccess": False, "RowCount": 0}
    r = web.get("/api/route", params={"route": "71/1sh"})
    assert r.status_code == 502 and "boom" in r.json()["detail"]


def test_buses_seen_before_but_missing_now_are_listed_and_can_be_checked(web, server, backend):
    backend.fleet.record([("71/1sh", "ABAC-66", 1605)], "route", when="2026-12-24T09:00:00+05:30")
    r = web.get("/api/route", params={"route": "71/1sh"}).json()
    assert r["missing_total"] == 1 and r["missing"][0]["regno"] == "ABAC-66" and r["missing"][0]["checked"] is None
    server["trip"]["ABAC-66"] = bus_trip_answer("ABAC-66", lat=23.0, lon=72.57, with_trip=False)
    res = web.post("/api/route/check", params={"route": "71/1sh", "regno": "ABAC-66"}).json()
    assert res["has_trip"] is False and res["lat"] == 23.0
    assert res["assessment"]["note"].startswith("OUR GUESS") and res["assessment"]["text"]
    again = web.get("/api/route", params={"route": "71/1sh"}).json()
    assert again["missing"][0]["checked"]["assessment"]["state"] == res["assessment"]["state"]
    assert again["missing"][0]["spot"]["lat"] == 23.0


# ---- buses ----


def test_bus_search_finds_a_plate_by_its_last_digits(web):
    got = web.get("/api/buses/search", params={"q": "66"}).json()
    assert got[0]["regno"] == "ABAC-66" and got[0]["vehicle_id"] == 1605


def test_bus_with_a_trip_has_stops_a_route_line_and_the_direction_that_lists_it(web, server):
    web.get("/api/route", params={"route": "71/1sh"})
    other = load("route_tracking_full")["up"]["mapData"][0]  # ABAC-65 is listed in the second direction
    server["trip"]["ABAC-65"] = bus_trip_answer(
        "ABAC-65", lat=other["centerlat"], lon=other["centerlong"], with_trip=True
    )
    r = web.get("/api/bus", params={"regno": "ABAC-65", "vehicle_id": 1604}).json()
    assert r["trip"]["has_trip"] and r["trip"]["stops"] and r["route"]["route"] == "71/1sh"
    assert r["route"]["direction_route_id"] == 4519 and r["route"]["why"] == "its active trip"
    assert r["assessment"] is None  # a bus with a trip needs no guess


def test_bus_without_a_trip_is_placed_on_its_last_route_and_marked_as_a_guess(web, server, backend):
    backend.fleet.record([("71/1sh", "ABAC-66", 1605)], "route", when="2026-12-24T09:00:00+05:30")
    stop = load("route_tracking_full")["down"]["data"][10]
    server["trip"]["ABAC-66"] = bus_trip_answer(
        "ABAC-66", lat=stop["centerlat"], lon=stop["centerlong"], with_trip=False
    )
    r = web.get("/api/bus", params={"regno": "ABAC-66"}).json()
    assert not r["trip"]["has_trip"] and r["spot"]["source"] == "the answer of the server just now"
    assert r["route"]["route"] == "71/1sh" and "seen on last" in r["route"]["why"]
    assert r["route"]["along"]["on_route"] is True
    assert r["assessment"]["note"].startswith("OUR GUESS")
    assert r["saved"]["seen_on"][0]["route"] == "71/1sh"


def test_bus_far_from_its_route_says_how_far(web, server, backend):
    backend.fleet.record([("71/1sh", "ABAC-66", 1605)], "route", when="2026-12-24T09:00:00+05:30")
    server["trip"]["ABAC-66"] = bus_trip_answer("ABAC-66", lat=23.2, lon=72.9, with_trip=False)
    r = web.get("/api/bus", params={"regno": "ABAC-66"}).json()
    assert r["route"]["along"]["on_route"] is False and r["route"]["along"]["off_m"] > 1000


def test_unknown_plate_is_not_a_crash(web):
    r = web.get("/api/bus", params={"regno": "ZZ-99"}).json()
    assert r["asked"] and "no vehicle ID" in r["problem"] and r["trip"] is None and r["route"] is None


def test_bus_saved_asks_nobody(web, server, backend):
    backend.fleet.record([("101sh", "ABAC-66", 1605)], "route", when="2026-12-24T09:00:00+05:30")
    r = web.get("/api/bus/saved", params={"regno": "ABAC-66"}).json()
    assert r["seen_on"][0]["route"] == "101sh" and server["calls"] == []


# ---- stops ----


def test_stop_search_window_and_board(web, server):
    assert web.get("/api/stops", params={"q": "karnavati"}).json()[0]["station_id"] == 561
    inside = web.get("/api/stops/in", params={"south": 23.0, "north": 23.1, "west": 72.5, "east": 72.7}).json()
    assert {s["station_id"] for s in inside} == {561, 562, 563}
    assert web.get("/api/stops/in", params={"south": 10, "north": 23.1, "west": 72.5, "east": 72.7}).status_code == 422


# ---- the fleet file and history ----


def test_fleet_reads_todays_file_and_filters(web, backend):
    write_positions(
        backend,
        [
            row("ABAC-70", "71/1sh", 23.04, 72.57, "2026-12-26T11:59:30+05:30"),
            row("ABAC-66", "71/1sh", 23.05, 72.58, "2026-12-26T11:20:00+05:30", has_trip=0, source="vehicle", vid=1605),
            row("CHR-14", "101sh", 23.11, 72.51, "2026-12-26T11:59:00+05:30"),
        ],
    )
    got = web.get("/api/fleet").json()
    assert [b["regno"] for b in got["buses"]] == ["ABAC-70", "CHR-14", "ABAC-66"]  # newest GPS first
    assert got["buses"][2]["has_trip"] is False and got["feed"]["buses"] == 3
    fresh = web.get("/api/fleet", params={"max_age_s": 600}).json()["buses"]
    assert [b["regno"] for b in fresh] == ["ABAC-70", "CHR-14"]
    assert [b["regno"] for b in web.get("/api/fleet", params={"route": "101sh"}).json()["buses"]] == ["CHR-14"]
    assert [b["regno"] for b in web.get("/api/fleet", params={"q": "66"}).json()["buses"]] == ["ABAC-66"]


def test_fleet_without_a_file_is_empty_not_an_error(web):
    got = web.get("/api/fleet").json()
    assert got["buses"] == [] and got["feed"]["exists"] is False


def test_history_lists_days_summarises_one_and_gives_a_trail(web, backend):
    write_positions(
        backend,
        [
            row("ABAC-70", "71/1sh", 23.04, 72.57, "2026-12-26T09:10:00+05:30", fetched="2026-12-26T09:10:05+05:30"),
            row(
                "ABAC-70",
                "71/1sh",
                23.05,
                72.58,
                "2026-12-26T09:11:00+05:30",
                fetched="2026-12-26T09:11:05+05:30",
                flag="gps_jump",
            ),
            row("CHR-14", "101sh", 23.11, 72.51, "2026-12-26T10:00:00+05:30", fetched="2026-12-26T10:00:04+05:30"),
            row(
                "ABAC-66",
                "71/1sh",
                23.1,
                72.5,
                "2026-12-26T10:05:00+05:30",
                fetched="2026-12-26T10:05:04+05:30",
                has_trip=0,
                source="vehicle",
            ),
        ],
    )
    days = web.get("/api/history/days").json()
    assert (
        days[0]["day"] == "2026-12-26" and days[0]["rows"] == 4 and days[0]["buses"] == 3 and days[0]["idle_rows"] == 1
    )
    d = web.get("/api/history/day", params={"day": "2026-12-26"}).json()
    assert d["hours"][9]["rows"] == 2 and d["hours"][10]["rows"] == 2 and d["flags"] == {"gps_jump": 1}
    assert (
        d["routes"][0]["route"] == "71/1sh"
        and d["routes"][0]["rows"] == 2
        and d["sources"] == {"route": 3, "vehicle": 1}
    )
    assert {r["route"] for r in d["routes"]} == {"71/1sh", "101sh", "(no trip)"}
    t = web.get("/api/history/trail", params={"regno": "abac70", "day": "2026-12-26"}).json()
    assert t["total"] == 2 and t["points"][0]["gps_time"] < t["points"][1]["gps_time"]
    assert web.get("/api/history/day", params={"day": "2026-01-01"}).status_code == 404
    assert web.get("/api/history/day", params={"day": "../etc"}).status_code == 400


def test_download_gives_the_file_as_written_and_refuses_odd_names(web, backend):
    write_positions(backend, [row("ABAC-70", "71/1sh", 23.04, 72.57, "2026-12-26T09:10:00+05:30")])
    r = web.get("/api/history/download", params={"kind": "positions", "day": "2026-12-26"})
    assert r.status_code == 200 and gzcsv.read_dicts(r.content)[0][0]["regno"] == "ABAC-70"
    assert "amts_positions_2026-12-26.csv.gz" in r.headers["content-disposition"]
    assert web.get("/api/history/download", params={"kind": "positions", "day": "2026-01-01"}).status_code == 404
    assert web.get("/api/history/download", params={"kind": "../../x", "day": "2026-12-26"}).status_code == 422
    assert web.get("/api/history/download", params={"kind": "positions", "day": "../x"}).status_code == 400


# ---- the collector switch ----


def wait_for(fn, seconds=5.0):
    end = time.time() + seconds
    while time.time() < end:
        if fn():
            return True
        time.sleep(0.05)
    return False


def test_collector_is_off_at_start_and_needs_routes_to_turn_on(web):
    s = web.get("/api/collector").json()
    assert s["on"] is False and s["run"] is None and s["routes_known"] == 2
    assert web.post("/api/collector/start", json={}).status_code == 400
    r = web.post("/api/collector/start", json={"routes": ["nope"]})
    assert r.status_code == 400 and "nope" in r.json()["detail"]
    assert web.post("/api/collector/pause").status_code == 409


def test_collector_saves_a_route_then_stops_and_the_files_are_there(web, backend, server):
    # the collector names its files by the real day, so the page must look for them by the real day too (not the
    # fixed day of the test clock), or this test would only pass on one date of the year
    backend.clock = time.time
    s = web.post("/api/collector/start", json={"routes": ["71/1sh"], "gap_s": 2, "idle": False}).json()
    assert s["on"] and s["settings"]["routes"] == ["71/1sh"] and s["settings"]["every_s"] == 60
    assert wait_for(lambda: web.get("/api/collector").json()["run"]["totals"]["ok"] >= 1)
    assert web.post("/api/collector/start", json={"routes": ["71/1sh"]}).status_code == 409  # one at a time
    state = web.get("/api/collector").json()
    assert state["routes"][0]["route"] == "71/1sh" and state["routes"][0]["buses"] == 7
    assert state["lane"]["enabled"] is False and any("71/1sh" in e["text"] for e in state["events"])
    assert web.get("/api/status").json()["collector"]["state"] in ("recording", "paused")
    # the page reuses the collector's answer
    web.get("/api/route", params={"route": "71/1sh"})
    assert len(route_calls(server)) == 1
    off = web.post("/api/collector/stop").json()
    assert off["on"] is False and off["run"]["totals"]["saved"] == 7
    assert off["files"]["positions"] is not None and off["files"]["waiting_rows"] == 0
    assert (backend.root / ".collector.lock").exists() is False
    days = web.get("/api/history/days").json()
    assert days and days[0]["rows"] == 7


def test_collector_can_be_paused_and_its_settings_changed_while_running(web):
    web.post("/api/collector/start", json={"routes": ["71/1sh"], "gap_s": 2, "idle": False})
    assert web.post("/api/collector/pause", params={"paused": True}).json()["run"]["paused"] is True
    assert web.post("/api/collector/pause", params={"paused": False}).json()["run"]["paused"] is False
    assert web.post("/api/collector/gap", params={"seconds": 9}).json()["run"]["gap_s"] == 9
    assert web.post("/api/collector/gap", params={"seconds": 1}).status_code == 422
    assert web.post("/api/collector/every", params={"seconds": 90}).json()["run"]["every_s"] == 90
    assert web.post("/api/collector/fetch", params={"route": "999"}).status_code == 400
    assert web.post("/api/collector/fetch", params={"route": "71/1SH"}).status_code == 200
    web.post("/api/collector/stop")


def test_a_collector_running_elsewhere_blocks_the_switch(web, backend):
    import os
    import subprocess
    import sys

    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        (backend.root / ".collector.lock").write_text(str(other.pid))
        r = web.post("/api/collector/start", json={"routes": ["71/1sh"]})
        assert r.status_code == 409 and str(other.pid) in r.json()["detail"]
        assert web.get("/api/collector").json()["lock"] == {"pid": other.pid, "alive": True, "this_server": False}
    finally:
        other.kill()
        other.wait()
    assert os.getpid() != other.pid


def test_status_and_health_summarise_the_state(web):
    s = web.get("/api/status").json()
    assert s["masters"]["counts"]["routes"] == 4 and s["collector"]["state"] == "off" and s["feed"]["exists"] is False
    h = web.get("/api/health").json()
    assert h["routes_known"] == 2 and "routes" in h["lists"]["lists"]


def test_api_check_runs_in_the_background_and_reports(web, server):
    state = web.post("/api/check/start").json()
    assert state["running"] or state["results"] is not None
    assert wait_for(lambda: web.get("/api/check").json()["running"] is False, 20)
    done = web.get("/api/check").json()
    assert done["results"] and done["note"]


def test_every_file_the_pages_load_from_this_server_is_served(web):
    import re

    for url in ("/", "/collector"):
        html = web.get(url).text
        assets = re.findall(r'(?:src|href)="(/static/[^"]+)"', html)
        assert "/static/theme.css" in assets and "/static/common.js" in assets
        for a in assets:
            got = web.get(a)
            assert got.status_code == 200 and len(got.content) > 50, a
    # like the Delhi dashboard, the map library comes from the unpkg CDN (it needs internet, as the map tiles do)
    assert "https://unpkg.com/leaflet@1.9.4/dist/leaflet.js" in web.get("/").text


def test_both_pages_have_the_parts_of_the_phone_layout(web):
    """One code base for desktop and phone: the phone parts are in the same pages and are hidden by the CSS on a wide screen."""
    import re

    for url in ("/", "/collector"):
        html = web.get(url).text
        assert re.search(r'<meta name="viewport" content="[^"]*width=device-width[^"]*viewport-fit=cover', html), url
        assert 'id="menubtn"' in html and 'id="hdot"' in html and 'id="hmenu"' in html, url
        assert html.count('src="/static/phone.js"') == 1, url
        assert html.index("/static/common.js") < html.index("/static/phone.js"), (
            url
        )  # phone.js uses the helpers of common.js
    main = web.get("/").text
    assert 'id="grab"' in main and 'id="gsum"' in main and 'id="legbtn"' in main
    for tab in (
        "buses",
        "fleet",
        "board",
        "history",
        "check",
    ):  # every tab has an icon and a short name for the bottom bar
        m = re.search(rf'<button id="tab-{tab}"[^>]*>(.*?)</button>', main, re.S)
        assert m and 'class="ti"' in m.group(1) and 'class="lg"' in m.group(1) and 'class="sh"' in m.group(1), tab
    # the script that chooses the layout runs before the first paint, and the CSS hides the phone parts on a wide screen
    assert main.index("/static/theme-init.js") < main.index("/static/theme.css")
    init = web.get("/static/theme-init.js").text
    assert "amts-layout" in init and 'classList.toggle("phone"' in init
    css = web.get("/static/theme.css").text
    assert "html.phone" in css and ".grab, .legbtn" in css and "env(safe-area-inset-bottom)" in css
    # the phone table cards read their headings from data-label, so the collector script must set them
    assert "data-label" in web.get("/static/collector.js").text and 'class="t cards"' in web.get("/collector").text


def test_the_pages_start_with_the_collector_off_and_name_the_amts_red(web):
    css = web.get("/static/theme.css").text
    assert "--brand: #b32" in css  # AMTS red, not the Delhi dashboard's green
    assert web.get("/api/collector").json()["on"] is False


# ---- buses without a trip that move along the line are put into the direction list, marked as assumed ----


def test_a_checked_bus_moving_along_the_line_joins_the_direction_list_as_assumed(web, server, backend):
    # the registry knows ABAC-66 from this route; two saved fixes 3 min apart, 400 m along the line, prove it moves
    web.get("/api/route", params={"route": "71/1sh", "line": True})
    d = web.get("/api/route", params={"route": "71/1sh", "line": True}).json()["directions"][0]
    line = d["line"]
    a, b = line[200], line[215]
    backend.fleet.record([("71/1sh", "ABAC-66", 1605)], "route", when="2026-12-24T09:00:00+05:30")
    gps = "26-12-2026 11:58:30"
    backend.fleet.record_fix("ABAC-66", "2026-12-26T11:55:30+05:30", a[0], a[1])
    server["trip"]["ABAC-66"] = bus_trip_answer("ABAC-66", lat=b[0], lon=b[1], with_trip=False, gps=gps)
    res = web.post("/api/route/check", params={"route": "71/1sh", "regno": "ABAC-66"}).json()
    assert res["assessment"]["state"] == "moving" and res["assessment"]["on_line"]
    r = web.get("/api/route", params={"route": "71/1sh", "max_age_s": 300}).json()
    listed = [x for dd in r["directions"] for x in dd["buses"] if x["regno"] == "ABAC-66"]
    assert len(listed) == 1 and listed[0]["assumed"] is True and listed[0]["progress"]["pct"] > 0
    assert listed[0]["assumed_basis"]
    assert r["missing_total"] == 0 and all(m["regno"] != "ABAC-66" for m in r["missing"])
    assert r["watch"][0]["regno"] == "ABAC-66" and r["watch"][0]["assumed"] is True


def test_buses_that_are_parked_or_off_the_line_stay_in_the_seen_before_list(web, server, backend):
    backend.fleet.record([("71/1sh", "ABAC-66", 1605)], "route", when="2026-12-24T09:00:00+05:30")
    server["trip"]["ABAC-66"] = bus_trip_answer("ABAC-66", lat=23.2, lon=72.9, with_trip=False)  # nowhere near the line
    web.post("/api/route/check", params={"route": "71/1sh", "regno": "ABAC-66"})
    r = web.get("/api/route", params={"route": "71/1sh", "max_age_s": 300}).json()
    assert [m["regno"] for m in r["missing"]] == ["ABAC-66"]
    assert not any(b.get("assumed") for dd in r["directions"] for b in dd["buses"])
    assert r["watch"][0] == {
        "regno": "ABAC-66",
        "vehicle_id": 1605,
        "assumed": False,
        "checked_at": r["missing"][0]["checked"]["checked_at"],
    }


def test_a_checked_bus_that_has_a_trip_on_this_route_joins_that_direction_list_via_check(web, server, backend):
    backend.fleet.record([("71/1sh", "ABAC-66", 1605)], "route", when="2026-12-24T09:00:00+05:30")
    web.get("/api/route", params={"route": "71/1sh", "line": True})
    line = web.get("/api/route", params={"route": "71/1sh", "line": True}).json()["directions"][0]["line"]
    mid = line[150]
    answer = bus_trip_answer("ABAC-66", lat=mid[0], lon=mid[1], with_trip=True, gps="26-12-2026 11:59:30")
    answer["RouteDetails"][0]["routeno"] = "71/1sh-D"
    server["trip"]["ABAC-66"] = answer
    res = web.post("/api/route/check", params={"route": "71/1sh", "regno": "ABAC-66"}).json()
    assert res["has_trip"] and res["trip_route_no"] == "71/1sh-D"
    r = web.get("/api/route", params={"route": "71/1sh", "max_age_s": 300}).json()
    down = r["directions"][0]
    assert down["route_id"] == 4508
    listed = [b for b in down["buses"] if b["regno"] == "ABAC-66"]
    assert len(listed) == 1 and listed[0]["via_check"] is True and listed[0]["assumed"] is False
    assert listed[0]["progress"]["pct"] > 0 and listed[0]["trip_route_no"] == "71/1sh-D"
    assert all(m["regno"] != "ABAC-66" for m in r["missing"])  # it left the "seen before" list
    assert r["watch"][0]["regno"] == "ABAC-66"  # and it is looked at again soon, like an assumed bus


def test_a_bus_with_a_trip_on_another_route_stays_in_the_seen_before_list(web, server, backend):
    backend.fleet.record([("71/1sh", "ABAC-66", 1605)], "route", when="2026-12-24T09:00:00+05:30")
    answer = bus_trip_answer("ABAC-66", lat=23.05, lon=72.6, with_trip=True)
    answer["RouteDetails"][0]["routeno"] = "101sh-D"
    server["trip"]["ABAC-66"] = answer
    web.post("/api/route/check", params={"route": "71/1sh", "regno": "ABAC-66"})
    r = web.get("/api/route", params={"route": "71/1sh", "max_age_s": 300}).json()
    assert [m["regno"] for m in r["missing"]] == ["ABAC-66"]
    assert not any(b["regno"] == "ABAC-66" for d in r["directions"] for b in d["buses"])


def test_an_old_check_does_not_keep_a_bus_in_a_direction_list(web, server, backend):
    backend.fleet.record([("71/1sh", "ABAC-66", 1605)], "route", when="2026-12-24T09:00:00+05:30")
    web.get("/api/route", params={"route": "71/1sh", "line": True})
    mid = web.get("/api/route", params={"route": "71/1sh", "line": True}).json()["directions"][0]["line"][150]
    answer = bus_trip_answer("ABAC-66", lat=mid[0], lon=mid[1], with_trip=True)
    answer["RouteDetails"][0]["routeno"] = "71/1sh-D"
    server["trip"]["ABAC-66"] = answer
    web.post("/api/route/check", params={"route": "71/1sh", "regno": "ABAC-66"})
    backend.clock = lambda: time.time() + 400  # a check stamps the real time; 400 s on it is older than 5 minutes
    r = web.get("/api/route", params={"route": "71/1sh", "max_age_s": 300}).json()
    assert [m["regno"] for m in r["missing"]] == ["ABAC-66"]
    assert not any(b["regno"] == "ABAC-66" for d in r["directions"] for b in d["buses"])


def test_opening_a_bus_page_updates_the_position_the_seen_before_list_shows(web, server, backend):
    from datetime import timedelta

    backend.clock = time.time  # a check stamps the real time, so this test lives in real time too
    real = datetime.now(IST)
    stamp = lambda secs: (real - timedelta(seconds=secs)).strftime("%d-%m-%Y %H:%M:%S")  # noqa: E731
    backend.fleet.record([("71/1sh", "ABAC-66", 1605)], "route", when="2026-12-24T09:00:00+05:30")
    web.get("/api/route", params={"route": "71/1sh", "line": True})
    line = web.get("/api/route", params={"route": "71/1sh", "line": True}).json()["directions"][0]["line"]
    a, b = line[100], line[140]
    server["trip"]["ABAC-66"] = bus_trip_answer("ABAC-66", lat=a[0], lon=a[1], with_trip=False, gps=stamp(600))
    web.post("/api/route/check", params={"route": "71/1sh", "regno": "ABAC-66"})
    m = web.get("/api/route", params={"route": "71/1sh", "max_age_s": 300}).json()["missing"][0]
    assert m["checked"]["lat"] == a[0] and m["spot"]["lat"] == a[0]
    # the bus moved; the person opens its page (this asks AMC), then goes back to the list
    server["trip"]["ABAC-66"] = bus_trip_answer("ABAC-66", lat=b[0], lon=b[1], with_trip=False, gps=stamp(60))
    assert web.get("/api/bus", params={"regno": "ABAC-66", "vehicle_id": 1605}).json()["spot"]["lat"] == b[0]
    r = web.get("/api/route", params={"route": "71/1sh", "max_age_s": 300}).json()
    # two fixes 9 minutes apart, 40 line points along: it is moving on the line, so it moves up as "assumed" with
    # the NEW position (before this fix it would have stayed at the old one until the next check)
    listed = [x for d in r["directions"] for x in d["buses"] if x["regno"] == "ABAC-66"]
    assert len(listed) == 1 and listed[0]["lat"] == b[0] and listed[0]["assumed"] is True
    assert 58 <= listed[0]["age_s"] <= 64  # its age counted from now


def test_a_bus_page_for_a_bus_with_a_trip_names_the_direction_of_its_trip_not_the_nearest_line(web, server, backend):
    web.get("/api/route", params={"route": "71/1sh", "line": True})
    down = web.get("/api/route", params={"route": "71/1sh", "line": True}).json()["directions"][0]
    assert down["route_id"] == 4508  # 71/1sh-D; the position below is ON this direction's line
    mid = down["line"][150]
    answer = bus_trip_answer("ABAC-66", lat=mid[0], lon=mid[1], with_trip=True, gps="26-12-2026 11:59:30")
    answer["RouteDetails"][0]["routeno"] = "71/1sh-U"  # but the trip says it runs the other way
    server["trip"]["ABAC-66"] = answer
    r = web.get("/api/bus", params={"regno": "ABAC-66", "vehicle_id": 1605}).json()
    assert r["route"]["direction_route_id"] == 4519 and "route of its trip" in r["route"]["direction_basis"]
    answer["RouteDetails"][0]["routeno"] = "71/1sh-D"
    r = web.get("/api/bus", params={"regno": "ABAC-66", "vehicle_id": 1605}).json()
    assert r["route"]["direction_route_id"] == 4508
    # and a bus without a trip still uses the nearest line, and says it is a guess
    server["trip"]["ABAC-66"] = bus_trip_answer(
        "ABAC-66", lat=mid[0], lon=mid[1], with_trip=False, gps="26-12-2026 11:59:30"
    )
    backend.fleet.record([("71/1sh", "ABAC-66", 1605)], "route", when="2026-12-24T09:00:00+05:30")
    r = web.get("/api/bus", params={"regno": "ABAC-66", "vehicle_id": 1605}).json()
    assert "nearest" in r["route"]["direction_basis"]


def test_a_parked_bus_stays_in_the_seen_before_list_but_with_the_position_from_its_bus_page(web, server, backend):
    from datetime import timedelta

    backend.clock = time.time
    real = datetime.now(IST)
    stamp = lambda secs: (real - timedelta(seconds=secs)).strftime("%d-%m-%Y %H:%M:%S")  # noqa: E731
    backend.fleet.record([("71/1sh", "ABAC-66", 1605)], "route", when="2026-12-24T09:00:00+05:30")
    server["trip"]["ABAC-66"] = bus_trip_answer("ABAC-66", lat=23.2, lon=72.9, with_trip=False, gps=stamp(600))
    web.post("/api/route/check", params={"route": "71/1sh", "regno": "ABAC-66"})
    server["trip"]["ABAC-66"] = bus_trip_answer("ABAC-66", lat=23.2005, lon=72.9005, with_trip=False, gps=stamp(30))
    web.get("/api/bus", params={"regno": "ABAC-66", "vehicle_id": 1605})
    m = web.get("/api/route", params={"route": "71/1sh", "max_age_s": 300}).json()["missing"][0]
    assert m["regno"] == "ABAC-66" and m["checked"]["lat"] == 23.2005 and m["spot"]["lat"] == 23.2005
    assert 28 <= m["spot"]["age_s"] <= 34


def test_a_bus_on_a_short_trip_variant_joins_the_direction_of_the_same_letter(web, server, backend):
    # CHR-13: its trip is 71/1sh-D-GV (Gandhinagar University to Vadaj). The route list asks route 4508 and does not
    # show it, but the short trip runs down the same road: it belongs in the down list, and says it is a short trip.
    backend.fleet.record([("71/1sh", "ABAC-66", 1605)], "route", when="2026-12-24T09:00:00+05:30")
    web.get("/api/route", params={"route": "71/1sh", "line": True})
    down = web.get("/api/route", params={"route": "71/1sh", "line": True}).json()["directions"][0]
    mid = down["line"][120]
    answer = bus_trip_answer("ABAC-66", lat=mid[0], lon=mid[1], with_trip=True, gps="26-12-2026 11:59:30")
    answer["RouteDetails"][0]["routeno"] = "71/1sh-D-GV"
    server["trip"]["ABAC-66"] = answer
    page = web.get("/api/bus", params={"regno": "ABAC-66", "vehicle_id": 1605}).json()  # also records a check
    assert page["route"]["direction_route_id"] == 4508 and page["route"]["short_trip_to"] == "Vadaj"
    assert "short trip to Vadaj" in page["route"]["direction_basis"]
    r = web.get("/api/route", params={"route": "71/1sh", "max_age_s": 300}).json()
    listed = [b for b in r["directions"][0]["buses"] if b["regno"] == "ABAC-66"]
    assert len(listed) == 1 and listed[0]["via_check"] and listed[0]["short_trip"] == "Vadaj"
    assert listed[0]["trip_route_no"] == "71/1sh-D-GV" and all(m["regno"] != "ABAC-66" for m in r["missing"])
    # the up variant goes to the up list
    answer["RouteDetails"][0]["routeno"] = "71/1sh-U-VG"
    web.get("/api/bus", params={"regno": "ABAC-66", "vehicle_id": 1605})
    r = web.get("/api/route", params={"route": "71/1sh", "max_age_s": 300}).json()
    assert [b["regno"] for b in r["directions"][1]["buses"] if b["regno"] == "ABAC-66"] == ["ABAC-66"]
    # a trip on another base route (71/1 is not 71/1sh) is not taken for this one
    answer["RouteDetails"][0]["routeno"] = "71/1-D"
    web.get("/api/bus", params={"regno": "ABAC-66", "vehicle_id": 1605})
    r = web.get("/api/route", params={"route": "71/1sh", "max_age_s": 300}).json()
    assert not any(b["regno"] == "ABAC-66" for d in r["directions"] for b in d["buses"])


def test_map_tiles_are_asked_with_a_referrer_so_openstreetmap_accepts_them():
    # The site sends "Referrer-Policy: same-origin" (guard.py). OSM answers 403 to tiles without a Referer, so the
    # tile layer must set its own policy on the images (Leaflet 1.9 option referrerPolicy).
    js = (Path(__file__).resolve().parents[1] / "src/amts/web/static/dashboard.js").read_text()
    layer = js[js.index("L.tileLayer(") : js.index(".addTo(map)", js.index("L.tileLayer("))]
    assert "tile.openstreetmap.org" in layer and 'referrerPolicy: "strict-origin-when-cross-origin"' in layer
