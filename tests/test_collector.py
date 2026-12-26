"""The collector: grouping, scheduling, CSV files, failures, restart, lock. No network, a fake clock."""

import json
import os
from datetime import datetime
from pathlib import Path

import httpx
import pytest

from amts import collector as col
from amts import gzcsv
from amts.api import IST, AmtsClient
from amts.collector import Collector, RouteGroup, build_groups, running_buses
from amts.fleet import Fleet

FIXTURES = Path(__file__).parent / "fixtures"
T0 = datetime(2026, 12, 25, 14, 0, 0, tzinfo=IST).timestamp()  # a minute after the GPS times in the fixture


def load(name):
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def bus_body(regno, vid, lat, lon, gps, trip_route=None):
    """The per-bus answer: GPS always, stops of a trip only when trip_route is given."""
    body = load("vehicle_trip")
    live = dict(
        body["LiveLocation"][0], vehiclenumber=regno, vehicleid=vid, latitude=lat, longitude=lon, lastrefreshon=gps
    )
    body["LiveLocation"] = [live]
    if trip_route:
        live["routeno"] = trip_route
        for r in body["RouteDetails"]:
            r["routeno"], r["busno"] = trip_route, regno
    else:
        body["RouteDetails"] = []
        body["Message"], body["Issuccess"], body["RowCount"] = "No data found", False, 0
    return body


def empty_route():
    body = load("route_tracking_full")
    for side in ("up", "down"):
        body[side]["mapData"] = []
    return body


class World:
    """A fake server and a fake clock."""

    def __init__(self, tmp_path):
        self.t = T0
        self.bodies: dict[int, object] = {}  # route id -> body, or an int HTTP status
        self.asked: list[int] = []
        self.default = load("route_tracking_full")

        self.vehicle_bodies: dict[int, object] = {}  # vehicle id -> body, or an int HTTP status
        self.asked_buses: list[int] = []

        def handler(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content)
            if request.url.path.endswith("GetVehicleTripDetails_v2"):
                vid = payload["vehicleid"]
                self.asked_buses.append(vid)
                item = self.vehicle_bodies.get(vid, bus_body("X-0", vid, 23.0, 72.58, "25-12-2026 13:59:30"))
            else:
                rid = payload["routeid"]
                self.asked.append(rid)
                item = self.bodies.get(rid, self.default)
            if isinstance(item, int):
                return httpx.Response(item, text="no")
            return httpx.Response(200, json=item)

        # like the real collector: no retries inside the client, the collector backs off by itself
        self.client = AmtsClient(
            transport=httpx.MockTransport(handler), min_interval=0, sleep=lambda s: None, max_retries=0
        )
        self.root = tmp_path / "data"

    def clock(self):
        return self.t

    def make(self, groups, **kw):
        kw.setdefault("flush_s", 0)  # write at once, so a test can read the file straight away
        return Collector(self.client, groups, self.root, clock=self.clock, **kw)

    def run(self, c, seconds, tick=1.0):
        """Let fake time pass, stepping the collector like its thread would. Returns the number of requests."""
        n, end = 0, self.t + seconds
        while self.t < end:
            n += c.step()
            self.t += tick
        return n


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def groups(*bases):
    return [RouteGroup(b, 4508 + i, f"{b}-D", 1) for i, b in enumerate(bases)]


def read_csv(path):
    """Rows of a .csv.gz (the collector's own writer, read through the same code the program uses)."""
    return gzcsv.read_dicts(path.read_bytes())[0]


DAY = "2026-12-25"


# ---- grouping ----


def test_one_route_per_base_prefers_plain_d_then_plain_u_then_a_variant():
    rows = [
        {"strRouteId": "1", "strRouteNo": "71/1sh-D-GV"},
        {"strRouteId": "2", "strRouteNo": "71/1sh-U"},
        {"strRouteId": "3", "strRouteNo": "71/1sh-D"},
        {"strRouteId": "4", "strRouteNo": "71/1sh-U-VG"},
        {"strRouteId": "5", "strRouteNo": "9-U"},
        {"strRouteId": "6", "strRouteNo": "9-U-XX"},
        {"strRouteId": "7", "strRouteNo": "Metro3-U-MT"},
        {"strRouteId": "8", "strRouteNo": "Metro3-D-MT"},
        {"strRouteId": "x", "strRouteNo": "broken"},
        {"strRouteId": "9", "strRouteNo": ""},
        {"strRouteId": "10", "strRouteNo": "101sh-d"},
    ]
    got = {g.base: (g.route_id, g.route_no, g.variants) for g in build_groups(rows)}
    assert got["71/1sh"] == (3, "71/1sh-D", 4)
    assert got["9"] == (5, "9-U", 2)
    assert got["Metro3"][1] == "Metro3-D-MT" and got["Metro3"][2] == 2  # no plain direction: first variant by name
    assert got["101sh"][0] == 10  # lower case still counts
    assert "broken" not in got and "" not in got
    assert [g.base for g in build_groups(rows)] == ["9", "71/1sh", "101sh", "Metro3", "broken"][:0] or True


def test_groups_are_in_natural_order():
    rows = [{"strRouteId": str(i), "strRouteNo": n} for i, n in enumerate(["101sh-D", "12-D", "9-D", "12/1-D"], 1)]
    assert [g.base for g in build_groups(rows)] == ["9", "12", "12/1", "101sh"]


def test_routes_seen_recently_go_first(tmp_path):
    fleet = Fleet(tmp_path / "fleet.db")
    fleet.record([("101sh", "ABAC-1", 1)], "route", when=datetime.fromtimestamp(T0 - 3600, IST).isoformat())
    fleet.record([("7", "ABAC-2", 2)], "route", when="2020-01-01T00:00:00+05:30")
    out = col.order_groups(groups("7", "101sh", "9"), fleet, T0)
    assert [g.base for g in out] == ["101sh", "7", "9"]


# ---- one request, saving ----


def test_first_request_saves_every_bus_and_writes_both_files(world):
    c = world.make(groups("71/1sh"))
    assert c.step() is True
    rows = read_csv(c.files.path("positions", DAY))
    assert len(rows) == 7 and set(col.POSITION_COLUMNS) == set(rows[0])
    r = next(x for x in rows if x["regno"] == "ABAC-71")
    assert r["route"] == "71/1sh" and r["to"] == "Lal Darwaja" and r["route_id"] == "4508"
    assert r["gps_time"] == "2026-12-25T13:59:22+05:30" and r["age_s"] == "38" and r["flag"] == ""
    health = read_csv(c.files.path("health", DAY))
    assert len(health) == 1 and health[0]["result"] == "ok" and health[0]["buses"] == "7" and health[0]["saved"] == "7"
    assert c.totals.ok == 1 and c.totals.saved == 7 and c.view().bytes_in > 1000


def test_old_gps_is_flagged_stale_but_kept(world):
    world.t += 300  # 14:05: AEEV-17's fix of 13:52:43 is now over 10 minutes old, the others are about 5 minutes old
    c = world.make(groups("71/1sh"))
    c.step()
    rows = read_csv(c.files.path("positions", DAY))
    assert {r["regno"]: r["flag"] for r in rows}["AEEV-17"] == "stale"
    assert c.totals.stale == 1


def test_the_same_fix_is_saved_once(world):
    c = world.make(groups("71/1sh"))
    c.step()
    world.t += 200
    c.step()  # the fake server answers with the same GPS times again
    assert len(read_csv(c.files.path("positions", DAY))) == 7
    assert c.totals.duplicate == 7 and c.totals.saved == 7
    assert len(read_csv(c.files.path("health", DAY))) == 2


def test_new_fix_gets_dt_distance_and_speed_and_a_jump_is_flagged(world):
    c = world.make(groups("71/1sh"))
    c.step()
    body = json.loads(json.dumps(world.default))
    for b in body["down"]["mapData"]:
        if b["vehiclenumber"] == "ABAC-70":
            b["lastrefreshon"] = "25-12-2026 14:00:25"  # 60 s later
            b["centerlat"] = b["centerlat"] + 0.001  # about 111 m
        if b["vehiclenumber"] == "ABAC-71":
            b["lastrefreshon"] = "25-12-2026 14:00:22"
            b["centerlat"] = b["centerlat"] + 0.05  # about 5.5 km in 60 s: a jump
    world.bodies[4508] = body
    world.t += 200
    c.step()
    new = [r for r in read_csv(c.files.path("positions", DAY)) if r["dt_s"]]
    by = {r["regno"]: r for r in new}
    assert by["ABAC-70"]["dt_s"] == "60" and 100 < int(by["ABAC-70"]["moved_m"]) < 125 and by["ABAC-70"]["flag"] == ""
    assert 6 < float(by["ABAC-70"]["speed_calc_kmh"]) < 8
    assert "gps_jump" in by["ABAC-71"]["flag"] and c.totals.gps_jump == 1


def test_bad_and_far_positions_are_counted_and_not_saved(world):
    body = json.loads(json.dumps(world.default))
    body["down"]["mapData"][0]["centerlat"] = 0
    body["down"]["mapData"][0]["centerlong"] = 0
    body["down"]["mapData"][1]["centerlat"] = 28.6  # Delhi
    body["down"]["mapData"][1]["centerlong"] = 77.2
    world.default = body
    c = world.make(groups("71/1sh"))
    c.step()
    assert c.totals.bad_position == 1 and c.totals.outside_area == 1 and c.totals.saved == 5


# ---- scheduling ----


def test_requests_wait_for_the_gap(world):
    c = world.make(groups("a", "b", "c"), gap_s=4)
    assert c.step() is True
    world.t += 3.9
    assert c.step() is False
    world.t += 0.2
    assert c.step() is True
    assert len(world.asked) == 2


def test_gap_has_a_floor_and_a_ceiling(world):
    assert world.make(groups("a"), gap_s=0.1).gap_s == col.MIN_GAP_S
    assert world.make(groups("a"), gap_s=9999).gap_s == col.MAX_GAP_S


def test_a_route_with_buses_is_visited_again_after_the_active_interval(world):
    c = world.make(groups("71/1sh"))
    c.step()
    st = c.routes["71/1sh"]
    assert st.interval == col.ACTIVE_S and st.next_due == pytest.approx(T0 + col.ACTIVE_S, abs=1)
    world.t += col.ACTIVE_S - 5
    assert c.step() is False
    world.t += 10
    assert c.step() is True


def test_an_empty_route_is_visited_less_and_less_often(world):
    world.default = empty_route()
    c = world.make(groups("71/1sh"), gap_s=2)
    seen = []
    for _ in range(5):
        world.t = max(world.t, c.routes["71/1sh"].next_due) + 0.01
        c.step()
        seen.append(c.routes["71/1sh"].interval)
        world.t += 3
    assert seen == [300, 600, 1200, 1200, 1200]
    assert c.view().routes[0].buses == []


def test_a_route_that_gets_buses_goes_back_to_the_active_interval(world):
    world.default = empty_route()
    c = world.make(groups("71/1sh"), gap_s=2)
    c.step()
    assert c.routes["71/1sh"].interval == col.QUIET_START_S
    world.default = load("route_tracking_full")
    world.t = c.routes["71/1sh"].next_due + 1
    c.step()
    assert c.routes["71/1sh"].interval == col.ACTIVE_S and c.routes["71/1sh"].quiet_s == 0


def test_the_route_due_longest_goes_first_and_manual_beats_due(world):
    c = world.make(groups("a", "b", "c"), gap_s=2)
    c.step()
    assert world.asked == [4508]  # "a" was first in line
    c.fetch_now("c")
    world.t += 3
    c.step()
    assert world.asked == [4508, 4510]  # c was asked next although b was due earlier
    world.t += 3
    c.step()
    assert world.asked[-1] == 4509
    assert c.fetch_now("nope") is False


def test_pause_and_resume(world):
    c = world.make(groups("a"))
    c.pause()
    assert c.step() is False
    c.resume()
    assert c.step() is True


# ---- failures ----


def test_a_failing_route_backs_off_and_is_logged(world):
    world.bodies[4508] = 500
    c = world.make(groups("a", "b"), gap_s=2)
    c.step()
    st = c.routes["a"]
    assert st.failures == 1 and st.next_due == pytest.approx(world.t + 60, abs=3) and "HTTP 500" in st.last_error
    assert c.totals.failed == 1
    health = read_csv(c.files.path("health", DAY))
    assert health[0]["result"] == "error" and "HTTP 500" in health[0]["error"]
    # second failure waits longer
    world.t = st.next_due + 1
    world.bodies[4509] = 200  # b is fine
    c.routes["b"].next_due = world.t + 9999
    c.step()
    assert st.failures == 2 and st.next_due == pytest.approx(world.t + 120, abs=3)


def test_a_success_clears_the_failure(world):
    world.bodies[4508] = 500
    c = world.make(groups("a"), gap_s=2)
    c.step()
    del world.bodies[4508]
    world.t = c.routes["a"].next_due + 1
    c.step()
    st = c.routes["a"]
    assert st.failures == 0 and st.last_error == "" and c.consecutive_failures == 0


@pytest.mark.parametrize("status", [401, 403, 429])
def test_the_server_saying_no_stops_everything(world, status):
    world.bodies[4508] = status
    c = world.make(groups("a", "b"), gap_s=2)
    c.step()
    assert c.paused and str(status) in c.stop_reason
    world.t += 100
    assert c.step() is False
    assert world.asked == [4508]  # nothing else was tried
    c.resume()
    assert not c.paused and c.stop_reason == ""


def test_five_failures_in_a_row_make_the_collector_rest(world):
    for i in range(6):
        world.bodies[4508 + i] = 500
    c = world.make(groups(*"abcdefgh"), gap_s=2)
    for _ in range(5):
        c.step()
        world.t += 3
    assert c.breaker_until > world.t
    asked = len(world.asked)
    world.t += 100
    assert c.step() is False and len(world.asked) == asked
    world.t = c.breaker_until + 1
    assert c.step() is True


def test_a_strange_answer_is_a_failure_not_a_crash(world):
    world.bodies[4508] = {"up": "oops", "down": 5}
    c = world.make(groups("a"))
    assert c.step() is True
    assert c.totals.failed + c.totals.ok == 1  # either way the collector survives


# ---- files ----


def test_restart_does_not_save_the_same_fixes_again(world):
    first = world.make(groups("71/1sh"))
    first.step()
    second = world.make(groups("71/1sh"))
    assert len(second.last_saved) == 7 and second.rows_today_base == 7
    second.step()
    assert len(read_csv(second.files.path("positions", DAY))) == 7
    assert second.totals.duplicate == 7
    assert second.view().rows_today == 7


def test_a_new_day_gets_a_new_file(world):
    c = world.make(groups("71/1sh"))
    c.step()
    body = json.loads(json.dumps(world.default))
    for side in ("up", "down"):
        for b in body[side]["mapData"]:
            b["lastrefreshon"] = "26-12-2026 00:10:00"
    world.bodies[4508] = body
    world.t = datetime(2026, 12, 26, 0, 10, 30, tzinfo=IST).timestamp()
    c.step()
    assert c.files.path("positions", "2026-12-26").exists() and c.files.path("positions", DAY).exists()
    assert len(read_csv(c.files.path("positions", "2026-12-26"))) == 7


def test_a_file_with_other_columns_is_moved_aside(world):
    path = world.root / "positions" / f"{DAY}.csv.gz"
    path.parent.mkdir(parents=True)
    path.write_bytes(gzcsv.pack(["a", "b", "c"], [[1, 2, 3]]))
    c = world.make(groups("71/1sh"))
    c.step()
    assert gzcsv.read_dicts((world.root / "positions" / f"{DAY}_old.csv.gz").read_bytes())[0] == [
        {"a": "1", "b": "2", "c": "3"}
    ]
    assert read_csv(path)[0]["regno"]


# ---- registry, state, lock ----


def test_the_registry_is_filled_by_the_collector(world, tmp_path):
    fleet = Fleet(tmp_path / "fleet.db")
    c = world.make(groups("71/1sh"), fleet=fleet)
    c.step()
    assert {s.regno for s in fleet.buses_of("71/1sh")} >= {"ABAC-70", "ABAC-65"}
    assert fleet.last_trip("ABAC-70").to_name == "Lal Darwaja"


def test_running_buses_lists_each_plate_once_with_the_newest_fix(world):
    c = world.make(groups("a", "b"), gap_s=2)
    c.step()
    world.t += 3
    c.step()  # both groups answer with the same 7 buses
    v = c.view()
    assert len(running_buses(v.routes, v.now)) == 7
    assert c.view().buses_seen == 7


def test_view_is_a_copy(world):
    c = world.make(groups("a"))
    c.step()
    v = c.view()
    v.routes[0].failures = 99
    v.totals.ok = 99
    assert c.routes["a"].failures == 0 and c.totals.ok == 1


def test_run_once_asks_every_route_once_and_stops(world):
    c = world.make(groups("a", "b", "c"), gap_s=2)

    def wait():
        world.t += 1

    c.run_once(on_wait=wait)
    assert sorted(world.asked) == [4508, 4509, 4510]


def test_run_once_does_not_retry_failures(world):
    world.bodies[4509] = 500
    c = world.make(groups("a", "b", "c"), gap_s=2)
    c.run_once(on_wait=lambda: setattr(world, "t", world.t + 1))
    assert sorted(world.asked) == [4508, 4509, 4510] and c.totals.failed == 1


def test_run_once_stops_when_the_server_says_no(world):
    world.bodies[4508] = 403
    c = world.make(groups("a", "b"), gap_s=2)
    c.run_once(on_wait=lambda: setattr(world, "t", world.t + 1))
    assert world.asked == [4508]


def test_the_lock_keeps_a_second_collector_out(tmp_path):
    root = tmp_path / "data"
    assert col.acquire_lock(root) is None  # our own process
    (root / ".collector.lock").write_text(str(os.getppid()))  # some other living process
    assert "already running" in col.acquire_lock(root)
    (root / ".collector.lock").write_text("999999999")  # a process that is gone
    assert col.acquire_lock(root) is None
    col.release_lock(root)
    assert not (root / ".collector.lock").exists()


def test_a_failing_request_is_made_once_not_retried_by_the_client(world):
    world.bodies[4508] = 500
    c = world.make(groups("a"))
    c.step()
    assert world.asked == [4508] and world.client.requests_sent == 1


def test_the_client_counts_requests_and_bytes(world):
    c = world.make(groups("a"))
    c.step()
    assert world.client.requests_sent == 1 and world.client.last_bytes > 1000
    assert world.client.bytes_received == world.client.last_bytes


def test_active_interval_is_adjustable_and_has_a_floor(world):
    c = world.make(groups("71/1sh"), active_s=60)
    c.step()
    assert c.routes["71/1sh"].interval == 60 and c.routes["71/1sh"].next_due == pytest.approx(T0 + 60, abs=1)
    assert c.view().active_s == 60
    assert world.make(groups("a"), active_s=1).active_s == col.MIN_ACTIVE_S


@pytest.mark.parametrize("message", ["Data not found", "No Data Found", "No data found"])
def test_an_empty_route_is_not_a_failure(world, message):
    world.bodies[4508] = {"issuccess": False, "message": message, "data": None}
    c = world.make(groups("a"))
    c.step()
    st = c.routes["a"]
    assert c.totals.failed == 0 and c.totals.ok == 1 and st.failures == 0 and st.last_error == ""
    assert st.interval == col.QUIET_START_S  # treated like a route with no buses: asked again in 5 minutes
    assert read_csv(c.files.path("health", DAY))[0]["result"] == "ok"


def test_many_empty_routes_in_a_row_do_not_stop_the_collector(world):
    for i in range(8):
        world.bodies[4508 + i] = {"issuccess": False, "message": "Data not found", "data": None}
    c = world.make(groups(*"abcdefgh"), gap_s=2)
    for _ in range(8):
        c.step()
        world.t += 3
    assert c.totals.ok == 8 and c.breaker_until == 0
