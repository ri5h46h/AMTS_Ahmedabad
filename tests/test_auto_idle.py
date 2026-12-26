# ruff: noqa: F811, F401
"""The explorer checks the missing buses of the route on screen by itself, one bus every few seconds."""

import time
from pathlib import Path

import pytest
from test_route_screen import app, bus_trip_answer, key, open_route, server, text  # noqa: F401 (fixtures)

from amts.tui import AUTO_STEPS, App, main


def asked(server):
    return [b["vehicleregno"] for p, b in server["calls"] if p.endswith("GetVehicleTripDetails_v2")]


def seed(app, *buses):
    for regno, vid, seen in buses:
        app.fleet.record([("71/1sh", regno, vid)], "route", when=seen)


def test_one_bus_per_tick_and_the_one_checked_longest_ago_goes_first(app, server):
    seed(
        app,
        ("ABAC-60", 1660, "2026-12-25T10:00:00+05:30"),
        ("ABAC-61", 1661, "2026-12-25T12:00:00+05:30"),
        ("ABAC-62", 1662, "2026-12-25T11:00:00+05:30"),
    )
    open_route(app)
    assert app.auto_tick() and asked(server) == ["ABAC-61"]  # the newest first
    assert not app.auto_tick()  # not yet: the gap has not passed
    for expected in ("ABAC-62", "ABAC-60", "ABAC-61"):  # then each bus once, then the oldest check again
        app.auto_next = 0
        assert app.auto_tick()
        assert asked(server)[-1] == expected
    assert len(asked(server)) == 4


def test_the_gap_is_kept_between_checks(app, server):
    seed(app, ("ABAC-60", 1660, "2026-12-25T10:00:00+05:30"))
    open_route(app)
    app.auto_tick()
    assert app.auto_next > time.time() + 15 and not app.auto_tick()


def test_automatic_checks_do_not_write_the_idle_log_but_i_does(app, server):
    seed(app, ("ABAC-60", 1660, "2026-12-25T10:00:00+05:30"))
    open_route(app)
    app.auto_tick()
    assert not (app.tmp / "logs" / "idle_checks.csv").exists()
    key(app, "i")
    for _ in range(100):
        if not app.idle_running:
            break
        time.sleep(0.02)
    assert (app.tmp / "logs" / "idle_checks.csv").exists()


def test_a_switches_it_and_brackets_change_the_seconds(app, server):
    seed(app, ("ABAC-60", 1660, "2026-12-25T10:00:00+05:30"))
    open_route(app)
    assert app.auto_idle and app.auto_gap == 20
    key(app, "]")
    assert app.auto_gap == 25
    key(app, "[", "[")
    assert app.auto_gap == 15
    for _ in range(10):
        key(app, "[")
    assert app.auto_gap == AUTO_STEPS[0]
    key(app, "a")
    assert not app.auto_idle
    app.auto_next = 0
    assert not app.auto_tick() and asked(server) == []
    key(app, "a")
    assert app.auto_idle and app.auto_next > time.time()


def test_it_runs_only_on_a_route_or_its_map(app, server):
    seed(app, ("ABAC-60", 1660, "2026-12-25T10:00:00+05:30"))
    open_route(app)
    app.back()  # home
    app.auto_next = 0
    assert not app.auto_tick()
    open_route(app)
    app.auto_next = 0
    key(app, "m")
    assert app.view.mode == "map" and app.auto_tick()


def test_the_route_screen_says_what_the_auto_check_is_doing(app, server):
    seed(app, ("ABAC-60", 1660, "2026-12-25T10:00:00+05:30"), ("ABAC-61", 1661, "2026-12-25T11:00:00+05:30"))
    open_route(app)
    t = text(app)
    assert "auto-check ON: one bus every 20 s, all 2 take about 40 s" in t
    app.auto_tick()
    assert "auto: checked ABAC-61" in text(app)
    key(app, "a")
    assert "auto-check OFF" in text(app)


def test_at_most_fifteen_buses_are_watched(app, server):
    seed(app, *[(f"ABAC-{i}", 1000 + i, f"2026-12-25T{i % 24:02d}:00:00+05:30") for i in range(30, 50)])
    open_route(app)
    assert len(app.watch_list("71/1sh")) == 15


def test_a_bus_found_with_a_trip_is_recorded_under_its_route(app, server):
    seed(app, ("ABAC-66", 1666, "2026-12-25T10:00:00+05:30"))
    server["trip"]["ABAC-66"] = bus_trip_answer("ABAC-66", lat=23.07, lon=72.55, with_trip=True)
    open_route(app)
    assert app.auto_tick()
    r = app.idle["71/1sh"]["abac66"]
    assert r.has_trip and "ABAC-66" in {s.regno for s in app.fleet.buses_of("71/1sh")}


def test_a_zero_turns_it_off_from_the_start(tmp_path, server):
    import httpx

    from amts.api import AmtsClient
    from amts.masters import Masters

    client = AmtsClient(transport=httpx.MockTransport(server["handler"]), min_interval=0, sleep=lambda s: None)
    a = App(client, Masters(tmp_path / "m"), auto_idle_s=0)
    assert not a.auto_idle
    assert App(client, Masters(tmp_path / "m"), auto_idle_s=45).auto_gap == 45
    assert App(client, Masters(tmp_path / "m"), auto_idle_s=3).auto_gap == AUTO_STEPS[0]


def test_help_mentions_the_new_keys(app):
    app.go("help")
    t = text(app, 60, 120)
    assert "a  automatic check" in t and "idle_checks.csv" in t


def test_cli_option_is_accepted(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("AMTS_DATA_DIR", str(tmp_path))
    with pytest.raises(SystemExit) as e:
        main(["--help"])
    assert e.value.code == 0 and "--auto-idle" in capsys.readouterr().out
    assert Path(tmp_path).exists()
