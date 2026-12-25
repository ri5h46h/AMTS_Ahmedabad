import csv

from amts.fleet import Fleet, base_route_no, log_idle, plate_key


def test_plate_and_route_keys():
    assert plate_key("ABAC-66") == plate_key("abac66") == "abac66"
    assert plate_key("T314 2") == "t3142"
    assert base_route_no("71/1sh-D") == "71/1sh"
    assert base_route_no("71/1sh-U-VG") == "71/1sh"
    assert base_route_no("103-U-GS") == "103"
    assert base_route_no("71/1sh") == "71/1sh"
    assert base_route_no("D-12") == "D-12"  # a number that merely contains -D is not cut


def test_record_counts_and_keeps_first_seen(tmp_path):
    f = Fleet(tmp_path / "fleet.db")
    f.record([("71/1sh-D", "ABAC-66", 1605)], "route", when="2026-12-25T10:00:00+05:30")
    f.record([("71/1sh-U", "abac66", None)], "route", when="2026-12-25T11:00:00+05:30")
    (row,) = f.buses_of("71/1sh")
    assert row.regno == "abac66" and row.times_seen == 2
    assert row.first_seen.startswith("2026-12-25T10") and row.last_seen.startswith("2026-12-25T11")
    assert row.vehicle_id == 1605  # a later sighting without an ID does not erase it


def test_a_bus_on_two_routes_keeps_both_rows(tmp_path):
    f = Fleet(tmp_path / "fleet.db")
    f.record([("71/1sh", "ABAC-66", 1605)], "route", when="2026-12-01T09:00:00+05:30")
    f.record([("101sh", "ABAC-66", 1605)], "board", when="2026-12-20T09:00:00+05:30")
    routes = f.routes_of("ABAC66")
    assert [r.route_no for r in routes] == ["101sh", "71/1sh"]  # most recent first
    assert [r.regno for r in f.buses_of("71/1sh")] == ["ABAC-66"]  # still on the first route too


def test_bad_rows_are_skipped_and_errors_do_not_raise(tmp_path):
    f = Fleet(tmp_path / "fleet.db")
    f.record([("", "ABAC-1", 1), ("71", "", 2), ("71", "--", 3)], "route")
    assert f.all() == []
    broken = Fleet(tmp_path / "is_a_dir")
    (tmp_path / "is_a_dir").mkdir()
    broken.record([("71", "ABAC-1", 1)], "route")
    assert broken.error
    assert broken.all() == []


def test_csv_export_and_idle_log(tmp_path):
    f = Fleet(tmp_path / "fleet.db")
    f.record([("71/1sh", "ABAC-66", 1605), ("71/1sh", "AEEV-17", 1700)], "route")
    out = tmp_path / "out" / "fleet.csv"
    assert f.export_csv(out) == 2
    rows = list(csv.DictReader(out.open(encoding="utf-8")))
    assert [r["regno"] for r in rows] == ["ABAC-66", "AEEV-17"] and rows[0]["vehicle_id"] == "1605"

    log = tmp_path / "logs" / "idle.csv"
    log_idle(log, ["t", "71/1sh", "ABAC-66", False, "", "", 1, 2, 3, "x", 4, 5, "y"])
    log_idle(log, ["t2"] + [""] * 12)
    lines = log.read_text(encoding="utf-8").splitlines()
    assert lines[0].startswith("checked_at,route_no") and len(lines) == 3
