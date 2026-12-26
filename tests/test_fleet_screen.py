# ruff: noqa: F811, F401
"""The explorer's fleet screen and city map: they only read the collector's saved positions."""

import csv
import os
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from test_route_screen import app, bus_trip_answer, key, open_route, server, text  # noqa: F401 (fixtures)

from amts import gzcsv
from amts.api import IST
from amts.collector import POSITION_COLUMNS
from amts.fleetdata import PositionFeed

NOW = datetime(2026, 12, 25, 19, 39, 30, tzinfo=IST)  # the clock the app fixture uses
DAY = "2026-12-25"


def fix(regno, seconds_ago, lat=23.03, lon=72.58, *, route="71/1sh", trip=True, vid=1660, source="route", to="Sarkhej"):
    gps = NOW - timedelta(seconds=seconds_ago)
    row = dict.fromkeys(POSITION_COLUMNS, "")
    row.update(
        fetched_at=NOW.isoformat(), gps_time=gps.isoformat(), regno=regno, vehicle_id=vid, route=route if trip else "",
        to=to, lat=lat, lon=lon, heading=90, source=source, has_trip=int(trip), last_route=route,
    )  # fmt: skip
    return [row[c] for c in POSITION_COLUMNS]


def write(path: Path, rows, header=POSITION_COLUMNS, mode="w"):
    """mode "w": a new .csv.gz with a header; mode "a": one more gzip block at the end, like the collector does."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb" if mode == "w" else "ab") as f:
        f.write(gzcsv.pack(header if mode == "w" else None, rows))


@pytest.fixture
def day_file(app):
    return app.tmp / "positions" / f"{DAY}.csv.gz"


@pytest.fixture
def fleet_app(app, day_file):
    app.feed = PositionFeed(app.tmp / "positions")
    return app


def load(app):
    app.feed.refresh(NOW, force=True)


# ---- reading the file ----


def test_the_latest_fix_of_each_bus_wins(fleet_app, day_file):
    write(day_file, [fix("ABAC-60", 300, 23.0), fix("ABAC-60", 20, 23.1), fix("ABAC-61", 40, 23.2)])
    load(fleet_app)
    got = {b.regno: b for b in fleet_app.feed.snapshot()}
    assert set(got) == {"ABAC-60", "ABAC-61"} and got["ABAC-60"].lat == 23.1


def test_an_older_fix_arriving_later_does_not_replace_a_newer_one(fleet_app, day_file):
    write(day_file, [fix("ABAC-60", 20, 23.1), fix("ABAC-60", 300, 23.0)])
    load(fleet_app)
    assert fleet_app.feed.snapshot()[0].lat == 23.1


def test_new_blocks_are_read_and_a_half_written_block_waits(fleet_app, day_file):
    write(day_file, [fix("ABAC-60", 20)])
    load(fleet_app)
    block = gzcsv.pack(None, [fix("ABAC-61", 10)])
    with day_file.open("ab") as f:
        f.write(block[: len(block) // 2])  # the collector is still writing this block
    load(fleet_app)
    assert len(fleet_app.feed.snapshot()) == 1 and not fleet_app.feed.error
    with day_file.open("ab") as f:
        f.write(block[len(block) // 2 :])  # now it is complete
    load(fleet_app)
    assert {b.regno for b in fleet_app.feed.snapshot()} == {"ABAC-60", "ABAC-61"} and not fleet_app.feed.error


def test_a_file_that_is_not_gzip_is_an_error_not_a_crash(fleet_app, day_file):
    day_file.parent.mkdir(parents=True)
    day_file.write_bytes(b"this is not gzip at all")
    load(fleet_app)
    assert fleet_app.feed.snapshot() == [] and "not readable" in fleet_app.feed.error
    key(fleet_app, "F")
    assert "not readable" in text(fleet_app)


def test_a_file_from_before_the_new_columns_counts_as_trip_rows(fleet_app, day_file):
    old = POSITION_COLUMNS[:-3]
    rows = [fix("ABAC-60", 20)]
    write(day_file, [r[: len(old)] for r in rows], header=old)
    load(fleet_app)
    b = fleet_app.feed.snapshot()[0]
    assert b.has_trip and b.source == "route"


def test_no_file_today_is_not_an_error(fleet_app):
    load(fleet_app)
    assert fleet_app.feed.snapshot() == [] and fleet_app.feed.file_age_s() is None and not fleet_app.feed.error


def test_a_file_that_was_replaced_is_read_from_the_start(fleet_app, day_file):
    write(day_file, [fix("ABAC-60", 20), fix("ABAC-61", 20), fix("ABAC-62", 20)])
    load(fleet_app)
    write(day_file, [fix("ABAC-70", 20)])  # shorter than before: the collector moved the old one aside
    load(fleet_app)
    assert [b.regno for b in fleet_app.feed.snapshot()] == ["ABAC-70"]


def test_a_new_day_starts_empty(fleet_app, day_file):
    write(day_file, [fix("ABAC-60", 20)])
    load(fleet_app)
    fleet_app.feed.refresh(NOW + timedelta(days=1), force=True)
    assert fleet_app.feed.snapshot() == []


def test_the_collector_seems_stopped_when_the_file_is_old(fleet_app, day_file):
    write(day_file, [fix("ABAC-60", 20)])
    load(fleet_app)
    assert not fleet_app.feed.collector_seems_stopped()
    old = fleet_app.feed.mtime - 3600
    os.utime(day_file, (old, old))
    load(fleet_app)
    assert fleet_app.feed.collector_seems_stopped()


# ---- the fleet screen ----


def test_f_opens_the_fleet_screen_with_every_bus(fleet_app, day_file):
    write(
        day_file,
        [
            fix("ABAC-60", 20),
            fix("ABAC-61", 4000, route="66/3", to="Naroda"),
            fix("ABAC-62", 30, trip=False, source="vehicle", route="150"),
        ],
    )
    load(fleet_app)
    key(fleet_app, "F")
    screen = text(fleet_app)
    assert "fleet (collector data)" in screen and "3 shown, 2 with a trip, 1 without" in screen
    for regno in ("ABAC-60", "ABAC-61", "ABAC-62"):
        assert regno in screen
    line = next(ln for ln in screen.splitlines() if "ABAC-62" in ln)
    assert " no " in line and "vehicle" in line
    assert next(ln for ln in screen.splitlines() if "ABAC-60" in ln).split()[1] == "71/1sh"


def test_sort_and_hide_old_fixes(fleet_app, day_file):
    write(day_file, [fix("ABAC-63", 20), fix("ABAC-61", 4000), fix("ABAC-62", 60)])
    load(fleet_app)
    key(fleet_app, "F")
    order = lambda: [b.regno for b in fleet_app.fleet_buses()]  # noqa: E731
    assert order() == ["ABAC-63", "ABAC-62", "ABAC-61"]  # newest GPS first
    key(fleet_app, "s")
    key(fleet_app, "s")
    assert order() == ["ABAC-61", "ABAC-62", "ABAC-63"]  # by bus
    key(fleet_app, "x")
    assert order() == ["ABAC-62", "ABAC-63"] and "old fixes hidden" in text(fleet_app)


def test_enter_opens_the_bus_screen(fleet_app, day_file):
    write(day_file, [fix("ABAC-60", 20, vid=1660)])
    load(fleet_app)
    key(fleet_app, "F", 10)
    assert fleet_app.view.mode == "bus" and fleet_app.view.state["regno"] == "ABAC-60"


def test_an_empty_fleet_screen_says_what_to_do(fleet_app):
    key(fleet_app, "F")
    screen = text(fleet_app)
    assert "no file for today yet" in screen and "uv run amts collect" in screen


def test_without_a_data_folder_f_says_so(app):
    key(app, "F")
    assert app.view.mode == "home" and "no data folder" in app.message


def test_a_stopped_collector_is_said_on_screen(fleet_app, day_file):
    write(day_file, [fix("ABAC-60", 20)])
    old = day_file.stat().st_mtime - 3600
    os.utime(day_file, (old, old))
    load(fleet_app)
    key(fleet_app, "F")
    assert "seems to be stopped" in text(fleet_app)


def test_esc_goes_back_and_the_fleet_screen_is_not_stacked_twice(fleet_app, day_file):
    write(day_file, [fix("ABAC-60", 20)])
    load(fleet_app)
    key(fleet_app, "F", "F")
    assert fleet_app.view.mode == "fleet"
    key(fleet_app, 27)
    assert fleet_app.view.mode == "home"
