import json
from pathlib import Path

import pytest

from amts import mapview
from amts.api import parse_envelope, parse_route_live, parse_route_shape
from amts.geo import Leg
from amts.tui import GridScreen

FIXTURES = Path(__file__).parent / "fixtures"


def load(name):
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def down():
    route = parse_route_live(parse_envelope(load("route_tracking_full")))
    d = route.directions[0]
    return d, Leg.build(parse_route_shape(parse_envelope(load("shape_4508"))), d.stops)


def test_labels_and_arrows():
    assert mapview.short_label("ABAC-66") == "66"
    assert mapview.short_label("AEEV165") == "165"
    assert mapview.short_label("T314 2") == "2"
    assert mapview.short_label("ABC") == "ABC"
    assert [mapview.arrow(h) for h in (0, 90, 180, 270, 359, None)] == ["^", ">", "v", "<", "^", ""]


def test_fit_shows_the_whole_route(down):
    d, leg = down
    vp = mapview.fit(leg, 100, 30)
    canvas = mapview.render(100, 30, vp, leg, [])
    marks = sum(1 for row in canvas for ch, _ in row if ch in "-|/\\")
    assert marks > 60
    # both ends are drawn with their names, inside the canvas
    flat = "".join(ch for row in canvas for ch, _ in row)
    assert flat.count("#") == 2 and "Gandhinagar University" in flat and "Lal Darwaja" in flat


def test_every_stop_is_drawn_only_when_zoomed_in(down):
    d, leg = down
    far = "".join(ch for row in mapview.render(100, 30, mapview.fit(leg, 100, 30), leg, []) for ch, _ in row)
    assert far.count("o") < 3  # 64 marks would hide the line
    near = mapview.centred_on(leg, d.buses[0].lat, d.buses[0].lon, mapview.Viewport(0, 0, 60))
    close = "".join(ch for row in mapview.render(100, 30, near, leg, []) for ch, _ in row)
    assert close.count("o") >= 3


def test_buses_are_drawn_with_label_and_arrow(down):
    d, leg = down
    vp = mapview.fit(leg, 100, 30)
    bus = d.buses[0]
    canvas = mapview.render(
        100, 30, vp, leg, [mapview.MapBus(mapview.short_label(bus.number), bus.lat, bus.lon, 90, "ok")]
    )
    text = ["".join(ch for ch, _ in row) for row in canvas]
    assert any(f"{mapview.short_label(bus.number)}>" in row for row in text)


def test_idle_bus_gets_a_question_mark_and_selected_bus_is_marked(down):
    d, leg = down
    vp = mapview.fit(leg, 100, 30)
    a, b = d.buses[0], d.buses[1]
    canvas = mapview.render(
        100,
        30,
        vp,
        leg,
        [
            mapview.MapBus("66", a.lat, a.lon, 0, idle=True),
            mapview.MapBus("71", b.lat, b.lon, 180, selected=True),
        ],
    )
    text = "\n".join("".join(ch for ch, _ in row) for row in canvas)
    assert "66^?" in text and "71v" in text
    assert any(style == "sel" for row in canvas for _, style in row)


def test_zoom_pan_and_centre(down):
    d, leg = down
    vp = mapview.fit(leg, 100, 30)
    assert mapview.zoom(vp, 1 / 1.5).m_per_col < vp.m_per_col
    assert mapview.zoom(mapview.Viewport(0, 0, 6), 0.1).m_per_col == 5.0  # lower limit
    moved = mapview.pan(vp, 10, 0)
    assert moved.x == pytest.approx(vp.x + 10 * vp.m_per_col) and moved.y == vp.y
    c = mapview.centred_on(leg, d.buses[0].lat, d.buses[0].lon, vp)
    assert c.m_per_col == vp.m_per_col and (c.x, c.y) != (vp.x, vp.y)


def test_zoomed_far_in_still_draws_without_error(down):
    d, leg = down
    bus = d.buses[0]
    vp = mapview.centred_on(leg, bus.lat, bus.lon, mapview.Viewport(0, 0, 8))
    canvas = mapview.render(80, 24, vp, leg, [mapview.MapBus("70", bus.lat, bus.lon, 0)])
    assert "70^" in "\n".join("".join(ch for ch, _ in row) for row in canvas)


def test_draw_writes_runs_to_the_screen(down):
    d, leg = down
    vp = mapview.fit(leg, 60, 20)
    canvas = mapview.render(60, 20, vp, leg, [])
    scr = GridScreen(24, 60)
    mapview.draw(scr, 2, canvas)
    assert any(line.strip() for line in scr.lines()[2:22]) and scr.lines()[0] == ""


def test_metres_label():
    assert mapview.metres_label(None) == "-"
    assert mapview.metres_label(480) == "480 m"
    assert mapview.metres_label(2345) == "2.3 km"
