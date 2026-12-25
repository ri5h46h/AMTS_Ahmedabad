"""Saved lists: download rules, keep-old-on-failure, searching."""

import json

import httpx
import pytest

from amts.masters import Masters, age_text, default_data_dir, norm


def body(rows, **extra):
    return {"data": rows, "message": "Success", "issuccess": True, "rowcount": len(rows), **extra}


def seed(tmp_path, name, rows):
    d = tmp_path / "masters"
    d.mkdir(exist_ok=True)
    (d / f"{name}.json").write_text(json.dumps(body(rows)), encoding="utf-8")


def test_good_download_is_saved_and_recorded(tmp_path, make_client):
    client, _ = make_client()
    m = Masters(tmp_path).load()
    r = m.refresh_one(client, "routes")
    assert (r.status, r.rows) == ("updated", 3)
    assert m.count("routes") == 3
    saved = json.loads((tmp_path / "masters" / "routes.json").read_text(encoding="utf-8"))
    assert len(saved["data"]) == 3  # the raw API body is what gets stored
    meta = json.loads((tmp_path / "masters" / "meta.json").read_text(encoding="utf-8"))
    assert meta["routes"]["rows"] == 3 and meta["routes"]["last_error"] is None
    assert not list((tmp_path / "masters").glob("*.tmp"))
    assert Masters(tmp_path).load().count("routes") == 3  # survives a restart


def test_failed_download_keeps_the_old_file(tmp_path, make_client):
    seed(tmp_path, "routes", [{"strRouteId": "1", "strRouteNo": "1-D"}])
    m = Masters(tmp_path).load()
    before = (tmp_path / "masters" / "routes.json").read_text(encoding="utf-8")
    client, _ = make_client({"/WebportalTimeTable/GetAllRoutes": httpx.Response(503)})
    r = m.refresh_one(client, "routes")
    assert r.status == "kept old" and m.count("routes") == 1
    assert (tmp_path / "masters" / "routes.json").read_text(encoding="utf-8") == before
    assert "HTTP 503" in m.meta["routes"]["last_error"]
    assert m.meta["routes"].get("fetched_at") is None  # last good time is not faked


def test_failed_download_with_nothing_saved_is_reported_as_failed(tmp_path, make_client):
    client, _ = make_client({"/WebportalTimeTable/GetAllRoutes": httpx.Response(500)})
    r = Masters(tmp_path).load().refresh_one(client, "routes")
    assert r.status == "failed"


@pytest.mark.parametrize(
    ("new_body", "why"),
    [
        (body([]), "empty"),
        ({"data": None, "message": "No Data Found", "issuccess": False}, "no data"),
        ({"data": [{"a": 1}], "message": "Boom", "issuccess": False}, "failure flag"),
    ],
)
def test_bad_answers_are_not_saved(tmp_path, make_client, new_body, why):
    seed(tmp_path, "routes", [{"strRouteId": "1"}, {"strRouteId": "2"}])
    m = Masters(tmp_path).load()
    client, _ = make_client({"/WebportalTimeTable/GetAllRoutes": new_body})
    assert m.refresh_one(client, "routes").status == "kept old", why
    assert m.count("routes") == 2


def test_big_shrink_is_rejected_small_shrink_is_fine(tmp_path, make_client):
    seed(tmp_path, "routes", [{"strRouteId": str(i)} for i in range(10)])
    m = Masters(tmp_path).load()
    client, _ = make_client({"/WebportalTimeTable/GetAllRoutes": body([{"strRouteId": "x"}] * 4)})
    assert m.refresh_one(client, "routes").status == "kept old"  # 4 < half of 10
    client, _ = make_client({"/WebportalTimeTable/GetAllRoutes": body([{"strRouteId": "x"}] * 8)})
    assert m.refresh_one(client, "routes").status == "updated"  # routes really did lose 7 of 806 once


def test_refresh_all_skips_recent_lists_unless_forced(tmp_path, make_client):
    client, seen = make_client()
    m = Masters(tmp_path).load()
    first = m.refresh_all(client, force=True)
    assert [r.status for r in first] == ["updated"] * 6
    seen.clear()
    again = m.refresh_all(client, max_age_s=3600)
    assert [r.status for r in again] == ["fresh"] * 6 and seen == []
    m.refresh_all(client, max_age_s=0)  # --max-age 0 means "every start"
    assert len(seen) == 6


def test_corrupt_saved_file_is_treated_as_empty(tmp_path):
    (tmp_path / "masters").mkdir()
    (tmp_path / "masters" / "routes.json").write_text("{not json", encoding="utf-8")
    assert Masters(tmp_path).load().count("routes") == 0


def test_search_routes_ranks_prefix_first_and_sorts_naturally(tmp_path):
    rows = [
        {
            "strRouteId": "1",
            "strRouteNo": "101sh-D",
            "strFromStation": "A",
            "strToStation": "B",
            "strRouteName": "A - B",
        },
        {
            "strRouteId": "2",
            "strRouteNo": "71/1sh-D",
            "strFromStation": "Gandhinagar University",
            "strToStation": "Lal Darwaja",
            "strRouteName": "Gandhinagar University - Lal Darwaja",
        },
        {
            "strRouteId": "3",
            "strRouteNo": "71/1sh-U",
            "strFromStation": "Lal Darwaja",
            "strToStation": "Gandhinagar University",
            "strRouteName": "x",
        },
        {"strRouteId": "4", "strRouteNo": "9-D", "strFromStation": "C", "strToStation": "D", "strRouteName": "C - D"},
        {"strRouteId": "5", "strRouteNo": "10-D", "strFromStation": "E", "strToStation": "F", "strRouteName": "E - F"},
    ]
    seed(tmp_path, "routes", rows)
    m = Masters(tmp_path).load()
    assert [r["strRouteNo"] for r in m.search_routes("71/1sh")] == ["71/1sh-D", "71/1sh-U"]
    assert [r["strRouteNo"] for r in m.search_routes("71 1sh")][:2] == ["71/1sh-D", "71/1sh-U"]  # spaces ignored
    # prefix matches first, in natural order (10 before 101); then "contains" matches
    assert [r["strRouteNo"] for r in m.search_routes("1")] == ["10-D", "101sh-D", "71/1sh-D", "71/1sh-U"]
    assert [r["strRouteNo"] for r in m.search_routes("9")][0] == "9-D"
    assert m.search_routes("lal darwaja")  # also finds by stop name
    assert m.search_routes("") == [] and m.search_routes("zzzz") == []


def test_search_vehicles_ignores_dashes_and_case(tmp_path):
    seed(
        tmp_path,
        "vehicles",
        [
            {"vehicleid": 1, "vehicleregno": "ABAC-64"},
            {"vehicleid": 2, "vehicleregno": "MH 1 2 AB 1234"},
            {"vehicleid": 3, "vehicleregno": "AEEV165"},
        ],
    )
    m = Masters(tmp_path).load()
    assert [v["vehicleid"] for v in m.search_vehicles("abac64")] == [1]
    assert [v["vehicleid"] for v in m.search_vehicles("mh12ab")] == [2]
    assert m.find_vehicle("AEEV-165")["vehicleid"] == 3
    assert m.find_vehicle("nope") is None


def test_search_stations_by_name_code_and_id(tmp_path):
    seed(
        tmp_path,
        "stations",
        [
            {"stationid": 1437, "stationCode": "1100", "displaysationname": "Lal Darwaja", "sationname": "Lal Darwaja"},
            {
                "stationid": 561,
                "stationCode": "1608",
                "displaysationname": "Karnavati Club",
                "sationname": "Karnavati Club",
            },
            {"stationid": 1497, "stationCode": "1200", "displaysationname": "Manavnagar", "sationname": "Manavnagar"},
        ],
    )
    m = Masters(tmp_path).load()
    assert [s["stationid"] for s in m.search_stations("lal dar")] == [1437]
    assert [s["stationid"] for s in m.search_stations("1608")] == [561]  # station code
    assert [s["stationid"] for s in m.search_stations("1497")] == [1497]  # master ID
    assert [s["stationid"] for s in m.search_stations("club")] == [561]  # inside the name


def test_exact_stop_name_comes_before_longer_names(tmp_path):
    seed(
        tmp_path,
        "stations",
        [
            {
                "stationid": 3786,
                "stationCode": "1",
                "displaysationname": "Lal Darwaja Depot",
                "sationname": "Lal Darwaja Depot",
            },
            {"stationid": 1437, "stationCode": "2", "displaysationname": "Lal Darwaja", "sationname": "Lal Darwaja"},
            {
                "stationid": 9,
                "stationCode": "3",
                "displaysationname": "Lal Darwaja Bus Stand",
                "sationname": "Lal Darwaja Bus Stand",
            },
        ],
    )
    m = Masters(tmp_path).load()
    assert [s["stationid"] for s in m.search_stations("lal darwaja")] == [
        1437,
        3786,
        9,
    ]  # exact match first, then shorter names first
    assert [s["stationid"] for s in m.search_stations("lal darwaja d")] == [3786]


def test_helpers(monkeypatch, tmp_path):
    assert norm("ABAC-64 ") == "abac64"
    assert age_text(None) == "never" and age_text(30) == "30s ago" and age_text(7200) == "2.0h ago"
    monkeypatch.setenv("AMTS_DATA_DIR", str(tmp_path))
    assert default_data_dir() == tmp_path
