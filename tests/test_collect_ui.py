"""The collector screen and the `amts collect` command."""

import curses

import pytest
from test_collector import DAY, T0, World, groups, read_csv  # the same fake server and clock

from amts.collect_ui import GAP_STEPS, CollectUI, dur, size_text
from amts.fleet import Fleet
from amts.tui import ESC, GridScreen, main


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def screen(ui, h=40, w=130):
    scr = GridScreen(h, w)
    ui.draw(scr)
    return scr.text()


def test_screen_shows_counts_after_a_request(world, tmp_path):
    fleet = Fleet(tmp_path / "fleet.db")
    c = world.make(groups("71/1sh", "101sh"), fleet=fleet)
    c.step()
    world.t += 30
    ui = CollectUI(c, fleet)
    t = screen(ui)
    assert "AMTS collector" in t and "RUNNING" in t and "gap 4 s" in t
    assert "1 ok, 0 failed" in t
    assert "2 in all | asked at least once 1 | with buses now 1" in t
    assert "7 running now" in t and "GPS fresh 6 | stale 0" in t  # at +30 s: 6 fresh, AEEV-17 is 7.5 min old
    assert "7 rows today" in t and "repeated fixes skipped 0" in t
    assert "registry: 7 buses on 1 routes" in t
    assert "71/1sh" in t and "101sh" in t and "never" in t
    assert "71/1sh: 7 buses, 7 saved" in t  # the event log


def test_screen_marks_stale_gps_and_failures(world):
    world.bodies[4509] = 500
    c = world.make(groups("a", "b"), gap_s=2)
    c.step()
    world.t += 3
    c.step()
    world.t += 600
    t = screen(CollectUI(c))
    assert "stale 7" in t and "1 ok, 1 failed" in t and "FAILED" in t and "HTTP 500" in t


def test_pause_key_and_state_line(world):
    c = world.make(groups("a"))
    ui = CollectUI(c)
    ui.on_key(ord("p"))
    assert c.paused and "PAUSED" in screen(ui)
    ui.on_key(ord("p"))
    assert not c.paused and "RUNNING" in screen(ui)


def test_a_server_refusal_is_shown_as_stopped(world):
    world.bodies[4508] = 429
    c = world.make(groups("a"))
    c.step()
    t = screen(CollectUI(c))
    assert "PAUSED: server answered HTTP 429" in t


def test_gap_keys_move_through_the_steps(world):
    c = world.make(groups("a"), gap_s=4)
    ui = CollectUI(c)
    ui.on_key(ord("-"))
    assert c.gap_s == 5
    ui.on_key(ord("+"))
    ui.on_key(ord("+"))
    assert c.gap_s == 3
    for _ in range(10):
        ui.on_key(ord("+"))
    assert c.gap_s == GAP_STEPS[0]


def test_sort_cursor_and_fetch_selected(world):
    c = world.make(groups("a", "b", "c"), gap_s=2)
    c.step()  # a has buses
    ui = CollectUI(c)
    first = [r.group.base for r in ui.rows(c.view())]
    assert first[0] == "a"  # most buses first
    ui.on_key(ord("s"))
    assert ui.sort == "due"
    ui.on_key(ord("s"))
    ui.on_key(ord("s"))
    assert ui.sort == "problems"
    ui.on_key(ord("s"))
    assert ui.sort == "buses"
    ui.on_key(curses.KEY_DOWN)
    ui.on_key(curses.KEY_DOWN)
    assert ui.cursor == 2
    ui.on_key(curses.KEY_DOWN)
    assert ui.cursor == 2  # stays inside the list
    ui.on_key(ord("f"))
    assert c.routes[[r.group.base for r in ui.rows(c.view())][2]].manual
    assert "will be asked next" in screen(ui)


def test_q_and_esc_quit(world):
    ui = CollectUI(world.make(groups("a")))
    ui.on_key(ord("x"))
    assert not ui.quit
    ui.on_key(ESC)
    assert ui.quit


def test_many_routes_scroll_and_small_terminals_do_not_crash(world):
    names = [f"R{i}" for i in range(80)]
    c = world.make(groups(*names))
    ui = CollectUI(c)
    for _ in range(60):
        ui.on_key(curses.KEY_DOWN)
    t = screen(ui, 30, 100)
    assert "R" in t and ui.top > 0
    for h, w in ((11, 50), (12, 60), (16, 70), (60, 200)):
        screen(ui, h, w)
    assert "terminal too small" in screen(ui, 8, 50)


def test_formatting_helpers():
    assert dur(5) == "5s" and dur(120) == "2m" and dur(7200) == "2.0h" and dur(-3) == "0s"
    assert size_text(512) == "512 B" and size_text(2048) == "2.0 KB" and size_text(5 * 1024 * 1024) == "5.0 MB"


def test_collect_once_command_saves_and_prints(masters, make_client, capsys):
    client, seen = make_client()  # the fixture client answers route tracking with a small real answer
    assert main(["collect", "--once", "--limit", "1", "--plain"], client=client, masters=masters) == 0
    out = capsys.readouterr().out
    assert "routes asked 1 of 1" in out and "positions file:" in out
    assert len([r for r in seen if r.url.path.endswith("SearchByRouteDetails_v4")]) == 1
    root = masters.root.parent
    assert list((root / "health").glob("*.csv.gz")) and not (root / ".collector.lock").exists()


def test_collect_only_filters_and_unknown_route_is_reported(masters, make_client, capsys):
    client, seen = make_client()
    assert main(["collect", "--once", "--only", "nope-route"], client=client, masters=masters) == 1
    assert "none of these routes found" in capsys.readouterr().out
    assert not seen


def test_collect_needs_a_saved_route_list(tmp_path, make_client, capsys):
    from amts.masters import Masters

    client, _ = make_client()
    assert main(["collect", "--once"], client=client, masters=Masters(tmp_path / "empty")) == 1
    assert "amts refresh" in capsys.readouterr().out


def test_second_collector_is_refused(masters, make_client, capsys):
    import os

    root = masters.root.parent
    root.mkdir(parents=True, exist_ok=True)
    (root / ".collector.lock").write_text(str(os.getppid()))
    client, seen = make_client()
    assert main(["collect", "--once", "--limit", "1"], client=client, masters=masters) == 1
    assert "already running" in capsys.readouterr().out and not seen


def test_rows_written_by_the_screen_helpers_are_the_same_as_the_collector(world):
    c = world.make(groups("71/1sh"))
    c.step()
    assert len(read_csv(c.files.path("positions", DAY))) == 7 and T0


def test_header_shows_the_active_interval(world):
    c = world.make(groups("a"), active_s=60)
    assert "routes with buses every 60s" in screen(CollectUI(c))


def test_only_with_a_wrong_name_says_which_one(masters, make_client, capsys):
    client, seen = make_client()
    rows = masters.rows("routes")
    good = rows[0]["strRouteNo"].rsplit("-", 1)[0]
    main(["collect", "--once", "--only", f"{good},nope-route", "--plain"], client=client, masters=masters)
    out = capsys.readouterr().out
    assert "not found in the saved route list: nope-route" in out and "routes with buses every 60" in out


# ---- the idle lane on the screen ----


def lane_world(world, tmp_path, **kw):
    from test_collector import bus_body
    from test_lane import iso

    fleet = Fleet(tmp_path / "fleet.db")
    fleet.record([("71/1sh", "ABAC-66", 1666)], "route", when=iso(T0 - 3600))
    fleet.record([("71/1sh", "ABAC-67", 1667)], "route", when=iso(T0 - 7200))
    world.vehicle_bodies[1666] = bus_body("ABAC-66", 1666, 23.0, 72.58, "25-12-2026 13:59:40")
    world.vehicle_bodies[1667] = bus_body("ABAC-67", 1667, 23.0, 72.59, "25-12-2026 13:59:41", trip_route="9/1-D")
    c = world.make(groups("71/1sh"), fleet=fleet, gap_s=2, **kw)
    c.step()
    world.t += 3
    c.step()
    world.t += 3
    c.step()
    world.t += 3
    return c, fleet


def test_idle_line_shows_the_fleet_and_what_was_found(world, tmp_path):
    c, fleet = lane_world(world, tmp_path)
    t = screen(CollectUI(c, fleet))
    assert "Idle      ON | fleet 9 buses" in t and "listed by routes 7" in t
    assert "first look 1" in t and "elsewhere 1" in t and "asked 2, rows saved 2, trips found 1" in t


def test_idle_line_when_off_or_without_a_registry(world, tmp_path):
    c, fleet = lane_world(world, tmp_path)
    ui = CollectUI(c, fleet)
    ui.on_key(ord("i"))
    assert not c.idle_on and "Idle      OFF (press i)" in screen(ui)
    ui.on_key(ord("i"))
    assert c.idle_on and "Idle      ON" in screen(ui)
    assert "Idle      not available" in screen(CollectUI(world.make(groups("a"))))


def test_t_switches_to_the_table_of_buses(world, tmp_path):
    c, fleet = lane_world(world, tmp_path)
    ui = CollectUI(c, fleet)
    ui.on_key(ord("t"))
    t = screen(ui)
    assert ui.mode == "buses" and "GPS age" in t
    assert "ABAC-66" in t and "first look" in t and "ABAC-67" in t and "trip on 9/1" in t
    assert "ABAC-70" in t and "a route request has it" in t
    ui.on_key(ord("s"))
    assert ui.bus_sort == "state"
    ui.on_key(ord("t"))
    assert ui.mode == "routes" and "Buses" in screen(ui)


def test_f_on_a_bus_asks_it_next_and_a_listed_bus_cannot_be_asked(world, tmp_path):
    c, fleet = lane_world(world, tmp_path)
    ui = CollectUI(c, fleet)
    ui.on_key(ord("t"))
    ui.sort = "due"
    rows = ui.bus_rows(c.view())
    listed = next(i for i, r in enumerate(rows) if r.listed_now)
    ui.cursor = listed
    ui.on_key(ord("f"))
    assert "is listed by a route now" in screen(ui)
    free = next(i for i, r in enumerate(rows) if not r.listed_now)
    ui.cursor = free
    ui.on_key(ord("f"))
    assert "will be asked when no route is due" in screen(ui)
    assert c.lane.slots[rows[free].key].next_due < 0


def test_once_also_asks_each_fleet_bus_once(world, tmp_path):
    c, fleet = lane_world(world, tmp_path)  # a fresh collector below does the one-time run
    again = world.make(groups("71/1sh"), fleet=fleet, gap_s=2)
    again.run_once(on_wait=lambda: setattr(world, "t", world.t + 1))
    assert again.view().lane.probes == 2
    from amts.collect_ui import _summary

    assert any("buses without a trip: 2 asked" in line for line in _summary(again))


def test_no_idle_option_and_idle_max(masters, make_client, capsys):
    client, seen = make_client()
    main(["collect", "--once", "--limit", "1", "--plain", "--no-idle"], client=client, masters=masters)
    assert "buses without a trip: not asked about" in capsys.readouterr().out
    client, seen = make_client()
    main(["collect", "--once", "--limit", "1", "--plain", "--idle-max", "5"], client=client, masters=masters)
    assert "buses without a trip:" in capsys.readouterr().out


def test_once_ends_even_when_the_pass_takes_longer_than_a_bus_interval(world, tmp_path):
    """Real life: 60 buses at 4 s each is 4 minutes, but a moving bus is due again after 45 s. --once must still end."""
    from test_collector import bus_body
    from test_lane import iso

    fleet = Fleet(tmp_path / "fleet.db")
    for i in range(10):
        fleet.record([("71/1sh", f"ABAC-{90 + i}", 1700 + i)], "route", when=iso(T0 - 3600 - i))
        world.vehicle_bodies[1700 + i] = bus_body(f"ABAC-{90 + i}", 1700 + i, 23.0, 72.6, "25-12-2026 13:59:40")
    c = world.make(groups("71/1sh"), fleet=fleet, gap_s=2)
    steps = {"n": 0}

    def wait():
        steps["n"] += 1
        assert steps["n"] < 500, "run_once did not end"
        world.t += 100  # far longer than any bus interval or route interval

    asked_before = len(world.asked)
    c.run_once(on_wait=wait)
    assert set(range(1700, 1710)) <= set(world.asked_buses)
    assert len(world.asked_buses) == len(set(world.asked_buses))  # no bus twice
    assert len(world.asked) - asked_before == 1  # the route was asked once, never again


def test_once_asks_only_routes_unless_idle_max_is_given(masters, make_client, capsys):
    client, seen = make_client()
    main(["collect", "--once", "--limit", "1", "--plain"], client=client, masters=masters)
    assert "buses without a trip: not asked about" in capsys.readouterr().out
