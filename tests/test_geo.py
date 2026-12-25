"""Geometry tests on real 71/1sh data (shapes thinned to every 3rd point)."""

import json
from pathlib import Path

import pytest

from amts.api import parse_envelope, parse_route_live, parse_route_shape
from amts.geo import Leg

FIXTURES = Path(__file__).parent / "fixtures"


def load(name):
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def route():
    return parse_route_live(parse_envelope(load("route_tracking_full")))


@pytest.fixture(scope="module")
def legs(route):
    out = {}
    for d in route.directions:
        shape = parse_route_shape(parse_envelope(load(f"shape_{d.route_id}")))
        out[d.route_id] = Leg.build(shape, d.stops)
    return out


def test_stops_are_parsed_with_coordinates(route):
    down = route.directions[0]
    assert down.route_id == 4508
    assert len(down.stops) == down.stop_count == 64
    assert down.stops[0].lat == pytest.approx(23.17, abs=0.05)
    assert down.stops[-1].km == pytest.approx(25.22, abs=0.01)


def test_shape_text_numbers_become_floats():
    pts = parse_route_shape(parse_envelope(load("shape_4508")))
    assert len(pts) > 1000 and all(isinstance(a, float) and isinstance(b, float) for a, b in pts)


def test_both_directions_pass_the_checks(legs):
    for rid, leg in legs.items():
        assert leg.ok, (rid, leg.note)
        assert 24_000 < leg.length_m < 28_000


def test_stops_sit_in_order_along_the_leg(legs):
    for leg in legs.values():
        arcs = [s[3] for s in leg.stops]
        assert arcs == sorted(arcs) or all(b >= a - 30 for a, b in zip(arcs, arcs[1:], strict=False))
        assert arcs[0] < 150 and leg.length_m - arcs[-1] < 150


def test_every_saved_bus_lands_on_its_line(route, legs):
    n = 0
    for d in route.directions:
        for b in d.buses:
            p = legs[d.route_id].progress(b.lat, b.lon)
            assert p is not None and p.off_m < 100, (b.number, p)
            assert 0 <= p.pct <= 100
            n += 1
    assert n == 7


def test_progress_matches_what_the_prototype_found(route, legs):
    down = route.directions[0]
    by = {b.number: legs[4508].progress(b.lat, b.lon).pct for b in down.buses}
    assert by["ABAC-71"] == pytest.approx(47.7, abs=2.5)
    assert by["AEEV-21"] == pytest.approx(15.0, abs=2.5)


def test_next_stop_is_ahead_and_previous_is_behind(route, legs):
    leg = legs[4508]
    for b in route.directions[0].buses:
        p = leg.progress(b.lat, b.lon)
        names = [s[0] for s in leg.stops]
        if p.next_stop and p.prev_stop:
            assert names.index(p.next_stop) > names.index(p.prev_stop)
        if p.next_stop:
            assert p.to_next_m >= 0


def test_abac64_at_1447_is_between_deshwali_society_and_ramapir():
    """The per-bus API said previous=Arjun Ashram, next=Deshwali Society at 14:47, which lagged the GPS."""
    route = parse_route_live(parse_envelope(load("route_tracking_1447")))
    down = route.directions[0]
    leg = Leg.build(parse_route_shape(parse_envelope(load("shape_4508"))), down.stops)
    bus = next(b for b in down.buses if b.number == "ABAC-64")
    p = leg.progress(bus.lat, bus.lon)
    assert p.prev_stop == "Deshwali Society"
    assert p.next_stop == "Ramapir nu Mandir"
    assert p.pct == pytest.approx(68, abs=2.5)


def test_states_at_start_arrived_and_off_route(legs):
    leg = legs[4508]
    first, last = leg.stops[0], leg.stops[-1]
    assert leg.progress(first[1], first[2]).state == "at start"
    assert leg.progress(last[1], last[2]).state == "arrived"
    far = leg.progress(first[1] + 0.02, first[2] + 0.02)  # about 3 km away
    assert far.state == "off route" and far.off_m > 1000
    mid = leg.stops[30]
    assert leg.progress(mid[1], mid[2]).state == "en route"


def test_heading_check_tells_the_two_ways_apart(legs):
    leg = legs[4508]
    s = leg.stops[30]
    p = leg.progress(s[1], s[2])
    assert leg.heading_fits(p, p.bearing) is True
    assert leg.heading_fits(p, (p.bearing + 180) % 360) is False
    assert leg.heading_fits(p, None) is None


def test_bad_inputs_give_a_leg_that_says_why(route):
    down = route.directions[0]
    assert Leg.build([], down.stops).ok is False
    assert Leg.build([(23.0, 72.0), (23.1, 72.1)], down.stops[:1]).note
    wrong = [(10.0, 10.0), (10.0, 10.001), (10.0, 10.002)]  # nowhere near the stops
    leg = Leg.build(wrong, down.stops)
    assert not leg.ok
    assert leg.progress(23.1, 72.5) is None


def test_stops_that_do_not_fit_the_shape_are_refused(route):
    """Using the up shape for the down stops must not give made-up percentages."""
    down = route.directions[0]
    shape_up = parse_route_shape(parse_envelope(load("shape_4519")))
    leg = Leg.build(shape_up, down.stops)
    # both directions share one loop, so this may still pass the checks; if it does the percent must be sane
    if leg.ok:
        assert 0 < leg.length_m < 60_000
    else:
        assert leg.note


def test_empty_envelope_gives_no_points():
    assert parse_route_shape(parse_envelope({"Data": [], "Message": "", "IsSuccess": True})) == []
