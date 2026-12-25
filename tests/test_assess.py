"""What we conclude about a bus that has no trip, on the real 71/1sh route lines."""

import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from amts.api import IST, parse_envelope, parse_route_live, parse_route_shape
from amts.geo import Leg, distance_m
from amts.idle import MAX_DT, assess, judge_motion

FIXTURES = Path(__file__).parent / "fixtures"
T0 = datetime(2026, 12, 25, 19, 0, 0, tzinfo=IST)


def load(name):
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def legs():
    route = parse_route_live(parse_envelope(load("route_tracking_full")))
    return [
        (d, Leg.build(parse_route_shape(parse_envelope(load(f"shape_{d.route_id}"))), d.stops))
        for d in route.directions
    ]


@pytest.fixture(scope="module")
def down(legs):
    return legs[0]


def stop(d, n):
    return d.stops[n].lat, d.stops[n].lon


NO_MOTION = ("unknown", None, None, None)


# ---- motion ----


def test_distance_in_metres():
    assert distance_m(23.0, 72.5, 23.0, 72.5) == 0
    assert distance_m(23.0, 72.5, 23.001, 72.5) == pytest.approx(111, abs=2)


def test_motion_needs_two_fixes_far_enough_apart_in_time():
    cur = T0
    assert judge_motion(cur, 23.0, 72.5, [])[0] == "unknown"
    # 10 s apart: too close to say anything, even if the position changed a lot
    assert judge_motion(cur, 23.01, 72.5, [(cur - timedelta(seconds=10), 23.0, 72.5)])[0] == "unknown"
    # 60 s apart and 1.1 km: moving
    kind, moved, dt, prev = judge_motion(cur, 23.01, 72.5, [(cur - timedelta(seconds=60), 23.0, 72.5)])
    assert kind == "moving" and moved > 1000 and dt == 60 and prev == (23.0, 72.5)
    # 60 s apart and the same place: not enough time to say "still" (a red light)
    assert judge_motion(cur, 23.0, 72.5, [(cur - timedelta(seconds=60), 23.0, 72.5)])[0] == "unknown"
    # 3 minutes and the same place: still
    assert judge_motion(cur, 23.0, 72.5, [(cur - timedelta(seconds=180), 23.0, 72.5)])[0] == "still"
    # 50 m is jitter or a creeping queue: unknown
    assert judge_motion(cur, 23.00045, 72.5, [(cur - timedelta(seconds=180), 23.0, 72.5)])[0] == "unknown"
    # too old to compare
    assert judge_motion(cur, 23.01, 72.5, [(cur - timedelta(seconds=MAX_DT + 5), 23.0, 72.5)])[0] == "unknown"


def test_motion_uses_an_older_fix_when_the_newest_proves_nothing():
    earlier = [(T0 - timedelta(seconds=20), 23.0, 72.5), (T0 - timedelta(seconds=400), 23.0, 72.5)]
    assert judge_motion(T0, 23.0, 72.5, earlier)[0] == "still"


# ---- direction and state ----


def test_moving_forward_along_down_is_assigned_to_down(legs):
    d, _ = legs[0]
    prev, cur = stop(d, 20), stop(d, 22)
    motion = judge_motion(T0, *cur, [(T0 - timedelta(seconds=90), *prev)])
    a = assess(*cur, None, 20, motion, legs)
    assert a.state == "moving" and a.direction is d and a.basis == "movement along the line"
    assert "to Lal Darwaja" in a.text


def test_moving_the_other_way_is_assigned_to_up(legs):
    d, _ = legs[0]
    prev, cur = stop(d, 22), stop(d, 20)  # the same road, travelled backwards = the up direction
    motion = judge_motion(T0, *cur, [(T0 - timedelta(seconds=90), *prev)])
    a = assess(*cur, None, 20, motion, legs)
    assert a.state == "moving"
    assert a.direction is legs[1][0] or a.direction is None  # the up line may be farther than 100 m from this road
    if a.direction is not None:
        assert a.direction.to == "Gandhinagar University"


def test_first_check_uses_the_heading_and_says_so(legs):
    d, leg = legs[0]
    lat, lon = stop(d, 30)
    p = leg.progress(lat, lon)
    a = assess(lat, lon, p.bearing, 20, NO_MOTION, legs)
    assert a.state == "on route" and a.direction is d and "heading" in a.basis
    assert "not known yet" in a.text


def test_still_in_mid_route_is_stopped_not_halted(legs):
    d, leg = legs[0]
    lat, lon = stop(d, 30)
    p = leg.progress(lat, lon)
    still = ("still", 4.0, 300.0, (lat, lon))
    a = assess(lat, lon, p.bearing, 20, still, legs)
    assert a.state == "stopped" and a.direction is d and a.text.startswith("STOPPED")


def test_not_moving_at_the_last_stop_is_halted_there(legs):
    d, leg = legs[0]
    lat, lon = stop(d, 63)  # Lal Darwaja, the end of this direction
    still = ("still", 3.0, 600.0, (lat, lon))
    a = assess(lat, lon, 10, 20, still, legs)
    assert a.state == "halted" and "HALTED at Lal Darwaja" in a.text and "end of" in a.detail
    assert a.direction is None  # halted at an end: we do not guess which way it leaves
    # with one fix only (motion not known) the position alone also gives "halted"
    assert assess(lat, lon, 10, 20, NO_MOTION, legs).state == "halted"


def test_a_bus_moving_through_a_route_end_is_not_halted(legs):
    d, _ = legs[0]
    prev, cur = stop(d, 61), stop(d, 63)
    motion = judge_motion(T0, *cur, [(T0 - timedelta(seconds=60), *prev)])
    assert assess(*cur, None, 20, motion, legs).state == "moving"


def test_start_of_the_route_is_also_a_halt(legs):
    d, _ = legs[0]
    lat, lon = stop(d, 0)  # Gandhinagar University
    a = assess(lat, lon, None, 20, ("still", 2.0, 400.0, (lat, lon)), legs)
    assert a.state == "halted" and "start of Gandhinagar University -> Lal Darwaja" in a.detail


def test_silent_gps_mid_route_is_marked_silent(legs):
    d, leg = legs[0]
    lat, lon = stop(d, 30)
    a = assess(lat, lon, leg.progress(lat, lon).bearing, 3600, NO_MOTION, legs)
    assert a.state == "gps silent" and "GPS silent for 60 min" in a.text and a.on_line


def test_silent_gps_at_a_route_end_is_halted_with_the_silence_noted(legs):
    d, _ = legs[0]
    lat, lon = stop(d, 63)
    a = assess(lat, lon, None, 3600, NO_MOTION, legs)
    assert a.state == "halted" and "GPS silent for 60 min" in a.text


def test_far_from_the_line_is_parked_only_when_it_is_known_to_be_still(legs):
    far = (23.30, 72.90)
    assert assess(*far, None, 20, ("still", 0.0, 300.0, far), legs).state == "parked"
    assert assess(*far, None, 20, ("moving", 500.0, 60.0, (23.29, 72.9)), legs).state == "off route"
    unknown = assess(*far, None, 20, NO_MOTION, legs)
    assert unknown.state == "unclear" and not unknown.on_line
    assert assess(*far, None, 5000, NO_MOTION, legs).state == "gps silent"


def test_no_usable_line_gives_no_conclusion(legs):
    d, _ = legs[0]
    a = assess(*stop(d, 10), None, 20, NO_MOTION, [(d, None), (d, Leg.bad("x"))])
    assert a.state == "no line" and a.direction is None
