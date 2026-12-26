"""The idle-bus lane: buses of the chosen routes that route tracking does not list. Fake server, fake clock."""

import json
from datetime import datetime

import pytest
from test_collector import DAY, T0, World, bus_body, groups, load, read_csv

from amts.api import IST
from amts.fleet import Assumed, Fleet
from amts.lane import IdleLane, decide


def iso(epoch):
    return datetime.fromtimestamp(epoch, IST).isoformat(timespec="seconds")


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def setup(world, tmp_path, extra=(), names=("71/1sh",), **kw):
    """A collector with a registry that already knows some buses of the route (plate, vehicle id, hours ago)."""
    fleet = Fleet(tmp_path / "fleet.db")
    for regno, vid, hours_ago in extra:
        fleet.record([(names[0], regno, vid)], "route", when=iso(T0 - hours_ago * 3600))
    return world.make(groups(*names), fleet=fleet, gap_s=2, **kw), fleet


def tick(world, c, seconds=3):
    world.t += seconds
    return c.step()


def positions(c):
    return read_csv(c.files.path("positions", DAY))


# ---- the rules in one place ----


@pytest.mark.parametrize(
    "kw, expected",
    [
        (dict(has_position=False), ("no gps", 900)),
        (dict(has_trip=True, trip_on_chosen=True), ("has trip", 60)),
        (dict(has_trip=True, trip_on_chosen=False), ("elsewhere", 600)),
        (dict(gps_age=900), ("gps silent", 600)),
        (dict(motion="moving"), ("moving", 45)),
        (dict(motion="unknown", probes_before=0), ("first look", 60)),
        (dict(motion="still", hours=1), ("still", 120)),
        (dict(motion="still", hours=5), ("still", 300)),
        (dict(motion="still", hours=30), ("still", 900)),
        (dict(motion="unknown", probes_before=2, hours=1), ("still", 120)),  # jitter of a parked bus
    ],
)
def test_decide(kw, expected):
    hours = kw.pop("hours", 1)
    args = dict(
        now=100000.0, last_listed=100000.0 - hours * 3600, has_trip=False, trip_on_chosen=False, has_position=True,
        gps_age=20.0, motion="unknown", probes_before=0,
    )  # fmt: skip
    args.update(kw)
    assert decide(**args) == expected


# ---- who gets asked, and when ----


def test_a_fleet_bus_that_route_tracking_does_not_list_gets_its_own_request(world, tmp_path):
    c, _ = setup(world, tmp_path, extra=[("ABAC-66", 1666, 1)])
    world.vehicle_bodies[1666] = bus_body("ABAC-66", 1666, 23.0, 72.58, "25-12-2026 13:59:40")
    c.step()  # the route: 7 buses, none of them ABAC-66
    assert tick(world, c)
    assert world.asked_buses == [1666]  # the 7 listed buses were not asked about
    rows = {r["regno"]: r for r in positions(c)}
    r = rows["ABAC-66"]
    assert (r["source"], r["has_trip"], r["route"], r["last_route"], r["vehicle_id"]) == (
        "vehicle",
        "0",
        "",
        "71/1sh",
        "1666",
    )
    assert rows["ABAC-70"]["source"] == "route" and rows["ABAC-70"]["has_trip"] == "1"
    health = read_csv(c.files.path("health", DAY))
    assert health[-1]["kind"] == "vehicle" and health[-1]["route_no"] == "ABAC-66" and health[0]["kind"] == "route"
    slot = c.lane.slots["abac66"]
    assert slot.state == "first look" and slot.interval == 60 and slot.next_due == pytest.approx(world.t + 60, abs=3)


def test_a_due_route_always_goes_before_a_bus(world, tmp_path):
    c, _ = setup(world, tmp_path, extra=[("ABAC-66", 1666, 1)], names=("a", "b"))
    world.vehicle_bodies[1666] = bus_body("ABAC-66", 1666, 23.0, 72.58, "25-12-2026 13:59:40")
    c.step()
    tick(world, c)
    assert world.asked == [4508, 4509] and world.asked_buses == []
    assert tick(world, c) and world.asked_buses == [1666]


def test_a_bus_is_asked_again_after_its_interval_and_not_before(world, tmp_path):
    c, _ = setup(world, tmp_path, extra=[("ABAC-66", 1666, 1)])
    c.step()
    tick(world, c)
    assert not tick(world, c, 30)  # 33 s after the first look, 60 s are needed
    assert tick(world, c, 40) and world.asked_buses == [1666, 1666]


def test_moving_then_still_then_slow(world, tmp_path):
    c, fleet = setup(world, tmp_path, extra=[("ABAC-66", 1666, 1)])
    world.vehicle_bodies[1666] = bus_body("ABAC-66", 1666, 23.000, 72.58, "25-12-2026 13:59:40")
    c.step()
    tick(world, c)  # first look
    world.t += 70
    world.vehicle_bodies[1666] = bus_body("ABAC-66", 1666, 23.003, 72.58, "25-12-2026 14:00:50")  # about 330 m in 70 s
    assert c.step()
    slot = c.lane.slots["abac66"]
    assert slot.state == "moving" and slot.interval == 45 and 300 < slot.moved_m < 360
    row = [r for r in positions(c) if r["regno"] == "ABAC-66"][-1]
    assert row["dt_s"] == "70" and row["flag"] == ""
    world.t += 50
    world.vehicle_bodies[1666] = bus_body(
        "ABAC-66", 1666, 23.003, 72.58, "25-12-2026 14:02:55"
    )  # same place, 125 s later
    assert c.step()
    assert slot.state == "still" and slot.interval == 120 and slot.moved_m == pytest.approx(0, abs=1)


def test_a_bus_listed_long_ago_is_asked_rarely(world, tmp_path):
    c, _ = setup(world, tmp_path, extra=[("ABAC-66", 1666, 30)])
    world.vehicle_bodies[1666] = bus_body("ABAC-66", 1666, 23.0, 72.58, "25-12-2026 13:59:40")
    c.step()
    tick(world, c)
    world.t += 70
    world.vehicle_bodies[1666] = bus_body("ABAC-66", 1666, 23.0, 72.58, "25-12-2026 14:00:55")
    c.step()
    assert c.lane.slots["abac66"].state == "still" and c.lane.slots["abac66"].interval == 900


def test_after_a_restart_the_saved_fixes_still_tell_moving_from_still(world, tmp_path):
    c, fleet = setup(world, tmp_path, extra=[("ABAC-66", 1666, 1)])
    world.vehicle_bodies[1666] = bus_body("ABAC-66", 1666, 23.000, 72.58, "25-12-2026 13:59:40")
    c.step()
    tick(world, c)
    world.t += 100
    world.vehicle_bodies[1666] = bus_body("ABAC-66", 1666, 23.004, 72.58, "25-12-2026 14:01:20")
    second = world.make(groups("71/1sh"), fleet=fleet, gap_s=2)  # the program was started again
    second.step()
    world.t += 3
    assert second.step()
    assert second.lane.slots["abac66"].state == "moving"


# ---- hand-over between the route list and the lane ----


def listed_with(world, regno, vid):
    body = json.loads(json.dumps(load("route_tracking_full")))
    extra = dict(body["down"]["mapData"][0], vehiclenumber=regno, vehicleid=vid, lastrefreshon="25-12-2026 14:03:00")
    body["down"]["mapData"].append(extra)
    return body


def test_a_bus_that_a_route_answer_lists_is_not_asked_about(world, tmp_path):
    c, _ = setup(world, tmp_path, extra=[("ABAC-66", 1666, 1)])
    c.step()
    tick(world, c)
    assert world.asked_buses == [1666]
    world.default = listed_with(world, "ABAC-66", 1666)  # the route list now has the bus
    world.t += 190
    c.step()
    assert not tick(world, c) and world.asked_buses == [1666]
    assert c.view().lane.listed == 8 and c.lane.slots["abac66"].listed_now  # 7 other buses plus this one
    world.default = load("route_tracking_full")  # and now it is gone again
    world.t += 190
    c.step()
    assert tick(world, c) and world.asked_buses == [1666, 1666]  # asked at once, its time had long passed


def test_a_bus_that_has_a_trip_on_a_chosen_route_is_written_to_the_registry(world, tmp_path):
    c, fleet = setup(world, tmp_path, extra=[("ABAC-66", 1666, 1)])
    fleet.set_assumed(Assumed("ABAC-66", "71/1sh", 4508, "Lal Darwaja", "moving", "test", 40.0, iso(T0), iso(T0)))
    world.vehicle_bodies[1666] = bus_body("ABAC-66", 1666, 23.0, 72.58, "25-12-2026 13:59:40", trip_route="71/1sh-D")
    c.step()
    tick(world, c)
    slot = c.lane.slots["abac66"]
    assert slot.state == "has trip" and slot.interval == 60 and slot.trip_route == "71/1sh"
    assert fleet.assumed_for("ABAC-66") is None  # real data wins over our guess
    row = [r for r in positions(c) if r["regno"] == "ABAC-66"][0]
    assert row["has_trip"] == "1" and row["route"] == "71/1sh" and row["source"] == "vehicle"
    assert c.view().lane.trips_found == 1


def test_a_bus_on_a_route_we_do_not_ask_about_is_asked_less_often(world, tmp_path):
    c, fleet = setup(world, tmp_path, extra=[("ABAC-66", 1666, 1)])
    world.vehicle_bodies[1666] = bus_body("ABAC-66", 1666, 23.0, 72.58, "25-12-2026 13:59:40", trip_route="9/1-D")
    c.step()
    tick(world, c)
    slot = c.lane.slots["abac66"]
    assert slot.state == "elsewhere" and slot.interval == 600
    assert "9/1" in {s.route_no for s in fleet.routes_of("ABAC-66")}  # and the registry knows where it went


def test_silent_gps_and_missing_gps(world, tmp_path):
    c, _ = setup(world, tmp_path, extra=[("ABAC-66", 1666, 1), ("ABAC-67", 1667, 2)])
    world.vehicle_bodies[1666] = bus_body("ABAC-66", 1666, 23.0, 72.58, "25-12-2026 13:20:00")  # 40 minutes old
    nogps = bus_body("ABAC-67", 1667, 23.0, 72.58, "25-12-2026 13:59:40")
    nogps["LiveLocation"] = []
    world.vehicle_bodies[1667] = nogps
    c.step()
    tick(world, c)
    tick(world, c)
    assert c.lane.slots["abac66"].state == "gps silent" and c.lane.slots["abac66"].interval == 600
    assert c.lane.slots["abac67"].state == "no gps" and c.lane.slots["abac67"].interval == 900
    rows = {r["regno"]: r for r in positions(c)}
    assert rows["ABAC-66"]["flag"] == "stale" and "ABAC-67" not in rows
    assert c.totals.bad_position == 1


# ---- failures, switches, limits ----


def test_a_failing_bus_backs_off_and_counts_as_a_failure(world, tmp_path):
    c, _ = setup(world, tmp_path, extra=[("ABAC-66", 1666, 1)])
    world.vehicle_bodies[1666] = 500
    c.step()
    tick(world, c)
    slot = c.lane.slots["abac66"]
    assert slot.state == "error" and slot.interval == 120 and "HTTP 500" in slot.last_error and c.totals.failed == 1
    world.t = slot.next_due + 1
    c.step()
    assert slot.interval == 240
    health = read_csv(c.files.path("health", DAY))
    assert health[-1]["result"] == "error" and health[-1]["kind"] == "vehicle"


def test_a_refusal_for_a_bus_stops_everything(world, tmp_path):
    c, _ = setup(world, tmp_path, extra=[("ABAC-66", 1666, 1)])
    world.vehicle_bodies[1666] = 403
    c.step()
    tick(world, c)
    assert c.paused and "403" in c.stop_reason
    assert not tick(world, c, 100)


def test_the_lane_can_be_switched_off_and_on(world, tmp_path):
    c, _ = setup(world, tmp_path, extra=[("ABAC-66", 1666, 1)])
    c.set_idle(False)
    c.step()
    assert not tick(world, c) and world.asked_buses == [] and c.view().lane.enabled is False
    c.set_idle(True)
    assert tick(world, c) and world.asked_buses == [1666]


def test_without_a_registry_there_is_no_lane(world):
    c = world.make(groups("71/1sh"))
    assert c.idle_on is False and c.view().lane.enabled is False


def test_the_lane_has_a_size_limit_and_prefers_recently_listed_buses(world, tmp_path):
    c, _ = setup(world, tmp_path, extra=[("ABAC-60", 1660, 30), ("ABAC-61", 1661, 5), ("ABAC-62", 1662, 1)], idle_max=2)
    c.step()
    tick(world, c)
    stats = c.view().lane
    # the 7 buses that were just listed by the route are the newest, so they fill the 2 places
    assert len(stats.slots) == 2 and stats.in_registry >= 10
    assert all(s.listed_now for s in stats.slots)


def test_a_bus_without_a_vehicle_id_cannot_be_asked(world, tmp_path):
    c, fleet = setup(world, tmp_path, extra=[("ABAC-66", None, 1)])
    c.step()
    tick(world, c)
    assert "abac66" not in c.lane.slots and world.asked_buses == []


def test_lane_stats_for_the_screen(world, tmp_path):
    c, _ = setup(world, tmp_path, extra=[("ABAC-66", 1666, 1), ("ABAC-67", 1667, 2)])
    c.step()
    st = c.view().lane
    assert st.enabled and st.probes == 0
    tick(world, c)
    st = c.view().lane
    assert st.probes == 1 and st.rows == 1 and st.listed == 7 and st.due == 1


def test_idle_lane_alone_ignores_unknown_plates():
    lane = IdleLane()
    assert lane.pick(0.0, set()) is None and lane.stats(0.0, set()).slots == []
