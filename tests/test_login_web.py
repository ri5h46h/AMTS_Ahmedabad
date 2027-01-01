# ruff: noqa: F811, F401
"""The login in front of the web dashboard, end to end on the same fixtures as test_web.py.

Open mode (no account, nothing forced) is what every other web test runs in; these switch login on."""

import time

import pytest
from fastapi.testclient import TestClient
from test_route_screen import server  # noqa: F401 (fixture)
from test_web import NOW, backend, route_calls  # noqa: F401 (fixtures)

from amts.web.app import create_app
from amts.web.auth import AuthStore
from amts.web.limits import Limits

GOOD = "correct horse battery"
ROUTE = {"route": "71/1sh"}


class Clock:
    """One clock for the backend and the limiter, so a test can move time."""

    def __init__(self):
        self.t = NOW.timestamp()

    def __call__(self):
        return self.t


def make_app(backend, *, limits=None, clock=None, **kw):
    clock = clock or Clock()
    backend.clock = clock
    return create_app(backend, require_login=True, limits=limits or Limits(), clock=clock, **kw)


def accounts(backend):
    store = AuthStore(backend.root)
    store.add_user("boss", GOOD, "admin")
    store.add_user("vic", GOOD, "viewer")
    return store


def sign_in(app, name, *, base="http://testserver"):
    c = TestClient(app, base_url=base)
    r = c.post("/api/auth/login", json={"name": name, "password": GOOD})
    assert r.status_code == 200, r.text
    return c


@pytest.fixture
def secured(backend):
    accounts(backend)
    app = make_app(backend)
    with TestClient(app) as anon:  # running this one starts the app (and closes it at the end)
        yield app, anon


# ---------------------------------------------------------------- open mode
def test_with_no_account_and_nothing_forced_the_dashboard_is_open_and_unlimited(backend):
    with TestClient(create_app(backend, limits=Limits(local_per_min=1))) as c:
        me = c.get("/api/auth/me").json()
        assert me["required"] is False and me["authenticated"] is True and me["role"] == "admin"
        assert c.get("/login", follow_redirects=False).status_code == 303
        for _ in range(5):
            assert c.get("/api/status").status_code == 200
        assert c.get("/api/health").status_code == 200 and c.get("/collector").status_code == 200


def test_the_first_account_switches_login_on_without_a_restart(backend):
    with TestClient(create_app(backend)) as c:
        assert c.get("/api/lists").status_code == 200
        accounts(backend)
        assert c.get("/api/lists").status_code == 401


def test_require_login_with_no_account_lets_nobody_in_and_says_why(backend):
    with TestClient(make_app(backend)) as c:
        me = c.get("/api/auth/me").json()
        assert me["required"] is True and me["no_accounts"] is True and me["authenticated"] is False
        assert c.get("/api/status").status_code == 401


# ---------------------------------------------------------------- who gets in
def test_signed_out_pages_go_to_the_sign_in_page_and_the_api_says_401(secured):
    _, c = secured
    r = c.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    r = c.get("/collector", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login?next=/collector"
    assert c.get("/api/status").status_code == 401
    assert c.post("/api/collector/start").status_code == 401
    for path in ("/docs", "/openapi.json", "/static/dashboard.js", "/static/common.js", "/static/account.js"):
        assert c.get(path, follow_redirects=False).status_code in (303, 401), path


def test_only_the_sign_in_page_and_its_three_files_are_open(secured):
    _, c = secured
    page = c.get("/login")
    assert page.status_code == 200 and "Sign in" in page.text and page.headers["cache-control"] == "no-store"
    import re

    assets = re.findall(r'(?:src|href)="(/static/[^"]+)"', page.text)
    assert sorted(assets) == ["/static/login.js", "/static/theme-init.js", "/static/theme.css"]
    assert all(c.get(a).status_code == 200 for a in assets)
    assert c.get("/api/auth/me").status_code == 200


def test_a_wrong_name_and_a_wrong_password_get_the_same_answer(secured):
    _, c = secured
    a = c.post("/api/auth/login", json={"name": "vic", "password": "not the password"})
    b = c.post("/api/auth/login", json={"name": "ghost", "password": "not the password"})
    assert a.status_code == b.status_code == 401 and a.json() == b.json() == {"detail": "Wrong name or password."}
    assert "set-cookie" not in a.headers


def test_signing_in_opens_the_dashboard_and_signing_out_closes_it(secured):
    app, _ = secured
    c = sign_in(app, "vic")
    me = c.get("/api/auth/me").json()
    assert me["name"] == "vic" and me["role"] == "viewer" and me["authenticated"] is True
    assert c.get("/").status_code == 200 and c.get("/api/status").status_code == 200
    assert c.get("/login", follow_redirects=False).headers["location"] == "/"
    assert c.post("/api/auth/logout").json() == {"ok": True}
    assert c.get("/api/status").status_code == 401


def test_login_sends_you_on_only_to_a_path_on_this_server(secured):
    app, _ = secured
    c = sign_in(app, "vic")
    for bad in ("//evil.example", "https://evil.example", "/\\evil.example", "javascript:alert(1)", "/x:y"):
        assert c.get("/login", params={"next": bad}, follow_redirects=False).headers["location"] == "/", bad
    assert c.get("/login", params={"next": "/collector"}, follow_redirects=False).headers["location"] == "/collector"


def test_too_many_wrong_passwords_lock_the_pair_with_a_retry_time(backend):
    accounts(backend)
    app = make_app(backend, limits=Limits(login_fails_pair=3))
    with TestClient(app) as c:
        for _ in range(3):
            r = c.post("/api/auth/login", json={"name": "vic", "password": "not the password"})
        assert r.status_code == 429 and int(r.headers["retry-after"]) >= 60 and "minute" in r.json()["detail"]
        r = c.post("/api/auth/login", json={"name": "vic", "password": GOOD})
        assert r.status_code == 429  # the right one is refused while locked


def test_a_disabled_account_and_a_removed_one_lose_their_open_session(secured, backend):
    app, _ = secured
    store = AuthStore(backend.root)
    c = sign_in(app, "vic")
    store.set_disabled("vic", True)
    assert c.get("/api/status").status_code == 401
    store.set_disabled("vic", False)
    assert c.get("/api/status").status_code == 401  # the session stays ended; signing in again is needed
    c = sign_in(app, "vic")
    store.remove("vic")
    assert c.get("/api/status").status_code == 401


# ---------------------------------------------------------------- viewer and admin
ADMIN_ONLY_GET = ["/api/health", "/api/check", "/api/collector", "/api/limits", "/docs", "/openapi.json"]


def test_a_viewer_gets_the_dashboard_but_not_the_admin_parts(secured):
    app, _ = secured
    v = sign_in(app, "vic")
    for path in ("/api/status", "/api/lists", "/api/fleet", "/api/stops", "/api/history/days", "/api/buses/search"):
        params = {"q": "66"} if path in ("/api/stops", "/api/buses/search") else None
        assert v.get(path, params=params).status_code == 200, path
    for path in ADMIN_ONLY_GET:
        assert v.get(path).status_code == 403, path
    for path in ("/api/check/start", "/api/lists/refresh", "/api/collector/start", "/api/collector/stop"):
        assert v.post(path).status_code == 403, path
    assert v.get("/api/history/download", params={"kind": "positions", "day": "2026-12-26"}).status_code == 403
    r = v.get("/collector", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"


def test_an_admin_gets_everything(secured):
    app, _ = secured
    a = sign_in(app, "boss")
    for path in ("/api/health", "/api/collector", "/docs", "/collector", "/api/check"):
        assert a.get(path).status_code == 200, path
    limits = a.get("/api/limits").json()
    assert limits["file"] == "data/limits.json" and {r["name"] for r in limits["limits"]} >= {"amc_per_min", "enabled"}


def test_the_pages_carry_the_account_parts(secured):
    app, _ = secured
    c = sign_in(app, "boss")
    for url in ("/", "/collector"):
        assert "/static/account.js" in c.get(url).text
    html = c.get("/").text
    assert 'class="navlink adminonly" href="/collector"' in html and 'id="tab-check" class="adminonly"' in html


# ---------------------------------------------------------------- the cookie and the browser rules
def test_the_cookie_is_http_only_same_site_and_secure_over_https(backend):
    accounts(backend)
    with TestClient(make_app(backend), base_url="https://testserver") as c:
        r = c.post("/api/auth/login", json={"name": "vic", "password": GOOD})
        cookie = r.headers["set-cookie"]
        assert cookie.startswith("__Host-amts_session=")
        assert all(word in cookie for word in ("HttpOnly", "Secure", "Path=/", "SameSite=lax", "Max-Age=2592000"))
        assert "Domain" not in cookie
        assert c.get("/api/auth/me").json()["name"] == "vic"
        assert "max-age=" in c.get("/").headers["strict-transport-security"]


def test_over_plain_http_the_cookie_has_the_plain_name_and_no_secure_flag(secured):
    app, _ = secured
    r = TestClient(app).post("/api/auth/login", json={"name": "vic", "password": GOOD})
    cookie = r.headers["set-cookie"]
    assert cookie.startswith("amts_session=") and "Secure" not in cookie and "HttpOnly" in cookie


def test_a_request_started_by_another_website_is_refused_even_with_the_cookie(secured):
    app, _ = secured
    c = sign_in(app, "boss")
    evil = {"Origin": "https://evil.example"}
    assert c.post("/api/collector/stop", headers=evil).status_code == 403
    assert c.post("/api/auth/logout", headers=evil).status_code == 403
    assert c.post("/api/collector/stop", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert c.post("/api/auth/login", json={"name": "vic", "password": GOOD}, headers=evil).status_code == 403
    assert c.get("/api/status", headers=evil).status_code == 200  # reading is not a change
    assert c.post("/api/collector/stop", headers={"Origin": "http://testserver"}).status_code != 403
    assert c.get("/api/auth/me").json()["authenticated"] is True  # nothing above signed him out


def test_every_answer_has_the_safety_headers_and_auth_answers_are_not_cached(secured):
    _, c = secured
    r = c.get("/api/auth/me")
    assert r.headers["x-content-type-options"] == "nosniff" and r.headers["x-frame-options"] == "DENY"
    assert r.headers["referrer-policy"] == "same-origin" and r.headers["cache-control"] == "no-store"
    assert c.get("/api/status").headers["x-frame-options"] == "DENY"  # also on a 401


# ---------------------------------------------------------------- own password
def test_changing_your_own_password_checks_the_old_one_and_signs_out_other_devices(secured):
    app, _ = secured
    phone, laptop = sign_in(app, "vic"), sign_in(app, "vic")
    new = "a brand new long password"
    r = phone.post("/api/auth/password", json={"current": "wrong wrong wrong", "new": new})
    assert r.status_code == 400 and "current password" in r.json()["detail"]
    assert phone.post("/api/auth/password", json={"current": GOOD, "new": "short"}).status_code == 400
    assert phone.post("/api/auth/password", json={"current": GOOD, "new": new}).json() == {"ok": True}
    assert phone.get("/api/status").status_code == 200 and laptop.get("/api/status").status_code == 401
    assert TestClient(app).post("/api/auth/login", json={"name": "vic", "password": new}).status_code == 200


def test_there_is_no_password_to_change_in_open_mode(backend):
    with TestClient(create_app(backend)) as c:
        assert c.post("/api/auth/password", json={"current": "x", "new": "y" * 14}).status_code == 400


# ---------------------------------------------------------------- the limits, on a viewer only
def test_a_viewer_is_stopped_with_429_and_a_retry_time_but_an_admin_is_not(backend):
    accounts(backend)
    app = make_app(backend, limits=Limits(local_per_min=5))
    with TestClient(app):
        v, a = sign_in(app, "vic"), sign_in(app, "boss")
        codes = [v.get("/api/status").status_code for _ in range(8)]
        assert codes == [200] * 5 + [429] * 3
        r = v.get("/api/status")
        assert int(r.headers["retry-after"]) >= 1 and r.json()["busy"] is True and r.json()["retry_after_s"] >= 1
        assert all(a.get("/api/status").status_code == 200 for _ in range(40))
        assert v.get("/api/auth/me").status_code == 200  # signing in and "who am I" are never limited
        assert v.get("/login", follow_redirects=False).status_code == 303  # pages are not counted


def test_another_viewer_is_not_slowed_by_the_first(backend):
    accounts(backend)
    AuthStore(backend.root).add_user("vera", GOOD, "viewer")
    app = make_app(backend, limits=Limits(local_per_min=2))
    with TestClient(app):
        v1, v2 = sign_in(app, "vic"), sign_in(app, "vera")
        assert [v1.get("/api/status").status_code for _ in range(3)] == [200, 200, 429]
        assert v2.get("/api/status").status_code == 200


def test_switching_the_request_limits_off_frees_the_viewer_but_not_the_login_lock(backend):
    accounts(backend)
    app = make_app(backend, limits=Limits(enabled=False, local_per_min=1, login_fails_pair=2))
    with TestClient(app) as c:
        v = sign_in(app, "vic")
        assert all(v.get("/api/status").status_code == 200 for _ in range(20))
        for _ in range(2):
            r = c.post("/api/auth/login", json={"name": "boss", "password": "not the password"})
        assert r.status_code == 429


def test_a_viewer_sees_the_same_route_answer_an_admin_does(backend, server):
    accounts(backend)
    with TestClient(make_app(backend)) as _:
        app = _.app
        v, a = sign_in(app, "vic"), sign_in(app, "boss")
        rv, ra = v.get("/api/route", params=ROUTE), a.get("/api/route", params=ROUTE)
        assert rv.status_code == ra.status_code == 200
        buses = lambda r: [b["regno"] for d in r.json()["directions"] for b in d["buses"]]  # noqa: E731
        assert buses(rv) == buses(ra) and len(buses(rv)) == 7


def test_when_the_shared_amc_budget_is_used_up_a_viewer_gets_the_saved_answer_and_an_admin_still_asks(backend, server):
    accounts(backend)
    clock = Clock()
    app = make_app(backend, limits=Limits(amc_budget_per_min=1), clock=clock)
    with TestClient(app):
        v, a = sign_in(app, "vic"), sign_in(app, "boss")
        assert v.get("/api/route", params=ROUTE).status_code == 200
        assert len(route_calls(server)) == 1
        clock.t += 30  # the answer is now too old to reuse, and the budget (1 a minute) is used up
        again = v.get("/api/route", params=ROUTE)
        assert again.status_code == 200 and len(route_calls(server)) == 1  # the old answer, nobody was asked
        unseen = v.get("/api/route", params={"route": "101sh"})  # nothing saved for this one
        assert unseen.status_code == 429 and unseen.json()["busy"] is True and int(unseen.headers["retry-after"]) >= 1
        assert a.get("/api/route", params={"route": "101sh"}).status_code == 200  # an admin is not held back
        assert a.get("/api/route", params=ROUTE).status_code == 200
        assert len(route_calls(server)) == 3
        clock.t += 61  # a minute later the budget is there again
        assert v.get("/api/route", params={"route": "101sh"}).status_code == 200


def test_the_collector_is_not_counted_against_the_budget(backend, server):
    accounts(backend)
    app = make_app(backend, limits=Limits(amc_budget_per_min=1))
    with TestClient(app):
        # the collector (and any thread that never set who it works for) asks through the same client
        for _ in range(5):
            backend.client.gate()
        v = sign_in(app, "vic")
        assert v.get("/api/route", params=ROUTE).status_code == 200  # the viewer still has his one


def test_viewers_share_a_bus_answer_for_a_few_seconds_but_an_admin_always_gets_a_fresh_one(backend, server):
    accounts(backend)
    AuthStore(backend.root).add_user("vera", GOOD, "viewer")
    clock = Clock()
    app = make_app(backend, clock=clock)
    with TestClient(app):
        v1, v2, a = sign_in(app, "vic"), sign_in(app, "vera"), sign_in(app, "boss")
        v1.get("/api/route", params=ROUTE)
        trips = lambda: [p for p, _ in server["calls"] if p.endswith("GetVehicleTripDetails_v2")]  # noqa: E731
        ask = {"regno": "ABAC-66", "vehicle_id": 1605}
        first = v1.get("/api/bus", params=ask)
        assert first.status_code == 200 and len(trips()) == 1
        assert v2.get("/api/bus", params=ask).status_code == 200 and len(trips()) == 1  # shared: nobody was asked
        assert a.get("/api/bus", params=ask).status_code == 200 and len(trips()) == 2  # an admin always asks
        clock.t += 11  # the shared answer is now older than bus_share_s (10 s)
        assert v2.get("/api/bus", params=ask).status_code == 200 and len(trips()) == 3
