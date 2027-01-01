"""Accounts, sessions and the login lock (src/amts/web/auth.py). A fake clock; nothing waits for real."""

import sqlite3
import stat

import pytest

from amts.web.auth import SESSION_S, AuthError, AuthStore
from amts.web.limits import Limits

GOOD = "correct horse battery"
OTHER = "a completely different phrase"


class Clock:
    def __init__(self):
        self.t = 1_800_000_000.0

    def __call__(self):
        return self.t


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def store(tmp_path, clock):
    return AuthStore(tmp_path, limits=Limits(login_fails_pair=3, login_fails_name=6, login_fails_ip=5), clock=clock)


def test_no_accounts_until_one_is_made(store):
    assert store.has_users() is False
    store.add_user("Boss", GOOD, "admin")
    assert store.has_users() is True
    assert [u["name"] for u in store.list_users()] == ["Boss"]


def test_names_and_passwords_are_checked(store):
    for bad in ("", "a b", "x" * 65, "na/me", "-lead"):
        with pytest.raises(AuthError):
            store.add_user(bad, GOOD)
    with pytest.raises(AuthError, match="12"):
        store.add_user("vic", "short")
    with pytest.raises(AuthError):
        store.add_user("vic", "vic" * 2 + "vic" * 2)  # the name repeated is no password
    with pytest.raises(AuthError):
        store.add_user("vic", GOOD, "root")
    store.add_user("vic", GOOD)
    with pytest.raises(AuthError, match="already"):
        store.add_user("vic", OTHER)


def test_the_password_is_stored_as_an_argon2_hash_and_the_file_is_private(tmp_path, store):
    store.add_user("vic", GOOD)
    raw = sqlite3.connect(tmp_path / "users.db").execute("SELECT pw_hash FROM users").fetchone()[0]
    assert raw.startswith("$argon2id$") and GOOD not in raw
    assert stat.S_IMODE((tmp_path / "users.db").stat().st_mode) == 0o600


def test_login_right_wrong_unknown_and_disabled_all_look_alike_when_they_fail(store):
    store.add_user("vic", GOOD)
    assert store.verify_login("vic", GOOD, "1.1.1.1").user.name == "vic"
    assert store.verify_login("Vic", GOOD, "1.1.1.1").user.name == "vic"  # a phone keyboard capitalises: not an error
    wrong = store.verify_login("vic", OTHER, "1.1.1.1")
    unknown = store.verify_login("nobody", OTHER, "1.1.1.1")
    assert wrong.user is None and unknown.user is None
    store.add_user("boss", GOOD, "admin")
    store.set_disabled("vic", True)
    assert store.verify_login("vic", GOOD, "2.2.2.2").user is None


def test_a_session_token_is_kept_only_as_a_hash_and_ends_when_asked(tmp_path, store):
    user = store.add_user("vic", GOOD)
    token = store.new_session(user, "1.1.1.1", "phone")
    assert store.session_user(token).name == "vic"
    db = sqlite3.connect(tmp_path / "users.db")
    assert token not in str(db.execute("SELECT * FROM sessions").fetchall())
    store.end_session(token)
    assert store.session_user(token) is None
    assert store.session_user("") is None and store.session_user("x" * 500) is None


def test_a_session_lasts_30_days_from_the_last_use(store, clock):
    token = store.new_session(store.add_user("vic", GOOD))
    clock.t += SESSION_S - 100
    assert store.session_user(token) is not None  # touched: the 30 days start again
    clock.t += SESSION_S - 100
    assert store.session_user(token) is not None
    clock.t += SESSION_S + 100
    assert store.session_user(token) is None


def test_disabling_or_a_new_password_ends_every_session(store):
    user = store.add_user("vic", GOOD)
    a, b = store.new_session(user), store.new_session(user)
    store.set_password("vic", OTHER)
    assert store.session_user(a) is None and store.session_user(b) is None
    c = store.new_session(user)
    store.set_disabled("vic", True)
    assert store.session_user(c) is None
    assert store.revoke_by_name("vic") == 0


def test_changing_your_own_password_needs_the_old_one_and_keeps_only_this_device(store):
    user = store.add_user("vic", GOOD)
    here, there = store.new_session(user), store.new_session(user)
    with pytest.raises(AuthError, match="current"):
        store.change_own_password(user, "not it at all!!", OTHER, keep_token=here)
    with pytest.raises(AuthError, match="12"):
        store.change_own_password(user, GOOD, "tiny", keep_token=here)
    store.change_own_password(user, GOOD, OTHER, keep_token=here)
    assert store.session_user(here) is not None and store.session_user(there) is None
    assert store.verify_login("vic", OTHER, "9.9.9.9").user is not None
    assert store.verify_login("vic", GOOD, "9.9.9.9").user is None


def test_the_lock_counts_a_name_the_same_whatever_its_capitals(store):
    store.add_user("boss", GOOD, "admin")
    for n in ("boss", "BOSS", "Boss"):
        store.verify_login(n, OTHER, "6.6.6.6")
    assert store.verify_login("bOSS", GOOD, "6.6.6.6").blocked_s > 0


def test_wrong_passwords_lock_that_name_from_that_address_only(store, clock):
    store.add_user("boss", GOOD, "admin")
    for _ in range(3):
        r = store.verify_login("boss", OTHER, "6.6.6.6")
    assert r.user is None and r.blocked_s > 0
    # the right password from the locked pair does not get in either
    assert store.verify_login("boss", GOOD, "6.6.6.6").blocked_s > 0
    # the real owner, from his own address, is not locked out by a stranger
    assert store.verify_login("boss", GOOD, "7.7.7.7").user is not None
    clock.t += 15 * 60 + 1
    assert store.verify_login("boss", GOOD, "6.6.6.6").user is not None


def test_guessing_one_name_from_many_addresses_locks_the_name(store):
    store.add_user("boss", GOOD, "admin")
    for i in range(6):
        store.verify_login("boss", OTHER, f"10.0.0.{i}")
    assert store.verify_login("boss", GOOD, "10.0.0.99").blocked_s > 0


def test_one_address_trying_many_names_is_locked(store):
    for i in range(5):
        store.verify_login(f"guess{i}", OTHER, "8.8.8.8")
    assert store.verify_login("boss", GOOD, "8.8.8.8").blocked_s > 0


def test_unlock_clears_a_name_or_everybody(store):
    store.add_user("boss", GOOD, "admin")
    for _ in range(3):
        store.verify_login("boss", OTHER, "6.6.6.6")
    assert store.unlock("boss") > 0
    assert store.verify_login("boss", GOOD, "6.6.6.6").user is not None
    for _ in range(3):
        store.verify_login("boss", OTHER, "6.6.6.6")
    assert store.unlock() > 0
    assert store.verify_login("boss", GOOD, "6.6.6.6").user is not None


def test_the_login_lock_can_be_switched_off_with_zero(tmp_path, clock):
    s = AuthStore(tmp_path, limits=Limits(login_fails_pair=0, login_fails_name=0, login_fails_ip=0), clock=clock)
    s.add_user("boss", GOOD, "admin")
    for _ in range(40):
        s.verify_login("boss", OTHER, "6.6.6.6")
    assert s.verify_login("boss", GOOD, "6.6.6.6").user is not None


def test_the_last_admin_cannot_be_removed_disabled_or_demoted(store):
    store.add_user("boss", GOOD, "admin")
    store.add_user("vic", GOOD)
    for act in (
        lambda: store.set_role("boss", "viewer"),
        lambda: store.set_disabled("boss", True),
        lambda: store.remove("boss"),
    ):
        with pytest.raises(AuthError, match="only admin"):
            act()
    store.add_user("boss2", GOOD, "admin")
    store.set_role("boss", "viewer")  # now allowed: boss2 is still an admin
    store.remove("vic")
    assert sorted(u["name"] for u in store.list_users()) == ["boss", "boss2"]


def test_an_unknown_name_is_a_clear_error(store):
    with pytest.raises(AuthError, match="no account"):
        store.set_password("ghost", GOOD)
