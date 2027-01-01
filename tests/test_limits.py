"""The request limits (src/amts/web/limits.py) and the terminal commands for accounts and limits."""

import json
import threading

import pytest

from amts.api import TooBusy
from amts.web.limits import DOC, Limiter, Limits, Windows, current_actor, describe, load_limits
from amts.web.users_cli import run_limits, run_user


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def clock():
    return Clock()


# ---------------------------------------------------------------- the counters
def test_a_window_allows_its_number_then_says_how_long_to_wait(clock):
    w = Windows(clock)
    assert [w.hit("a", 3) for _ in range(3)] == [0, 0, 0]
    wait = w.hit("a", 3)
    assert 1 <= wait <= 60
    assert w.hit("b", 3) == 0  # another key has its own count
    clock.t += 61
    assert w.hit("a", 3) == 0


def test_zero_means_no_limit(clock):
    w = Windows(clock)
    assert all(w.hit("a", 0) == 0 for _ in range(500))


# ---------------------------------------------------------------- one viewer's requests
def test_a_viewer_is_limited_per_minute_and_each_viewer_on_their_own(clock):
    lim = Limiter(Limits(local_per_min=3), clock)
    assert all(lim.admit(1, "local").ok for _ in range(3))
    refused = lim.admit(1, "local")
    assert not refused.ok and refused.retry_after_s >= 1 and "Too many" in refused.message
    assert lim.admit(2, "local").ok


def test_amc_and_board_requests_count_on_their_own_lists(clock):
    lim = Limiter(Limits(local_per_min=1, amc_per_min=2, board_per_min=1, amc_in_flight=0, board_in_flight=0), clock)
    assert lim.admit(1, "local").ok
    assert lim.admit(1, "amc").ok and lim.admit(1, "amc").ok and not lim.admit(1, "amc").ok
    assert lim.admit(1, "board").ok and not lim.admit(1, "board").ok


def test_only_so_many_requests_may_be_running_at_once_and_release_frees_the_place(clock):
    lim = Limiter(Limits(amc_in_flight=2, board_in_flight=1, amc_per_min=0, board_per_min=0), clock)
    a, b = lim.admit(1, "amc"), lim.admit(1, "amc")
    assert a.ok and b.ok and not lim.admit(1, "amc").ok
    assert lim.admit(2, "amc").ok  # another viewer is not affected
    a.release()
    a.release()  # twice is harmless
    c = lim.admit(1, "amc")
    assert c.ok
    board = lim.admit(1, "board")
    assert board.ok
    second = lim.admit(1, "board")
    assert not second.ok and "One stop board at a time" in second.message
    board.release()
    assert lim.admit(1, "board").ok


def test_a_refused_request_does_not_keep_its_place(clock):
    lim = Limiter(Limits(amc_in_flight=1, amc_per_min=1), clock)
    first = lim.admit(1, "amc")
    assert first.ok
    first.release()
    assert not lim.admit(1, "amc").ok  # over the per-minute number, so refused...
    assert lim._running == {}  # ...and it did not leave a running request behind


def test_the_master_switch_and_zero_turn_limits_off(clock):
    off = Limiter(Limits(enabled=False, local_per_min=1, amc_budget_per_min=1), clock)
    assert all(off.admit(1, "local").ok for _ in range(50))
    off_budget = current_actor.set("viewer")
    try:
        for _ in range(50):
            off.gate()
    finally:
        current_actor.reset(off_budget)


# ---------------------------------------------------------------- the shared budget
def test_the_budget_stops_viewers_but_never_admins_or_the_collector(clock):
    lim = Limiter(Limits(amc_budget_per_min=3), clock)

    def calls(actor, n):
        tok = current_actor.set(actor)
        try:
            for _ in range(n):
                lim.gate()
        finally:
            current_actor.reset(tok)

    calls("admin", 40)  # not counted
    assert current_actor.get() == "system"  # the default: a thread nobody labelled, like the collector's
    for _ in range(40):
        lim.gate()  # the collector: not counted either
    calls("viewer", 3)
    with pytest.raises(TooBusy) as caught:
        calls("viewer", 1)
    assert caught.value.retry_after_s >= 1
    calls("admin", 5)  # still free
    clock.t += 61
    calls("viewer", 1)


def test_the_actor_reaches_a_handler_run_in_a_worker_thread(clock):
    lim = Limiter(Limits(amc_budget_per_min=1), clock)
    seen = []

    def work():
        try:
            lim.gate()
            seen.append("ok")
        except TooBusy:
            seen.append("busy")

    tok = current_actor.set("viewer")
    try:
        import contextvars

        for _ in range(2):
            ctx = contextvars.copy_context()
            t = threading.Thread(target=ctx.run, args=(work,))
            t.start()
            t.join()
    finally:
        current_actor.reset(tok)
    assert seen == ["ok", "busy"]


def test_sharing_applies_to_viewers_only(clock):
    lim = Limiter(Limits(bus_share_s=10, board_share_s=30), clock)
    assert lim.share_s("bus") == 0 and lim.share_s("board") == 0  # admin / collector: always fresh
    tok = current_actor.set("viewer")
    try:
        assert lim.share_s("bus") == 10 and lim.share_s("board") == 30
    finally:
        current_actor.reset(tok)


# ---------------------------------------------------------------- the settings file
def test_defaults_when_there_is_no_file(tmp_path):
    lim, source = load_limits(tmp_path, env={})
    assert lim == Limits() and source == {}


def test_the_file_changes_only_the_numbers_it_names(tmp_path):
    (tmp_path / "limits.json").write_text(json.dumps({"amc_per_min": 60, "board_per_min": 0, "bus_share_s": 2.5}))
    lim, source = load_limits(tmp_path, env={})
    assert (lim.amc_per_min, lim.board_per_min, lim.bus_share_s, lim.local_per_min) == (60, 0, 2.5, 120)
    assert source["amc_per_min"] == "limits.json" and "local_per_min" not in source
    rows = {r["name"]: r for r in describe(lim, source)}
    assert rows["board_per_min"]["off"] is True and rows["amc_per_min"]["from"] == "limits.json"


def test_enabled_false_and_the_environment_switch_all_request_limits_off(tmp_path):
    (tmp_path / "limits.json").write_text('{"enabled": false}')
    assert load_limits(tmp_path, env={})[0].enabled is False
    (tmp_path / "limits.json").unlink()
    lim, source = load_limits(tmp_path, env={"AMTS_LIMITS": "off"})
    assert lim.enabled is False and "AMTS_LIMITS" in source["enabled"]


def test_the_environment_switch_does_not_touch_the_login_lock(tmp_path):
    lim, _ = load_limits(tmp_path, env={"AMTS_LIMITS": "off"})
    assert lim.login_fails_pair == Limits().login_fails_pair > 0


@pytest.mark.parametrize(
    "text, word",
    [
        ('{"amc_per_minute": 5}', "amc_per_minute"),
        ('{"amc_per_min": "many"}', "amc_per_min"),
        ('{"amc_per_min": -1}', "amc_per_min"),
        ('{"enabled": 3}', "enabled"),
        ("[1, 2]", "object"),
        ("{not json", "json"),
    ],
)
def test_a_mistake_in_the_file_is_named_not_ignored(tmp_path, text, word):
    (tmp_path / "limits.json").write_text(text)
    with pytest.raises(ValueError, match=word):
        load_limits(tmp_path, env={})


def test_every_limit_is_documented_and_listed():
    rows = describe(Limits())
    assert [r["name"] for r in rows] == list(DOC) == [f for f in Limits.__dataclass_fields__]
    assert all(r["what"] and "from" in r for r in rows)


# ---------------------------------------------------------------- the terminal commands
def capture():
    lines = []
    return lines, lines.append


GOOD = "correct horse battery"


def test_amts_limits_lists_everything_and_says_who_is_exempt(tmp_path):
    lines, out = capture()
    assert run_limits(root=tmp_path, out=out) == 0
    text = "\n".join(lines)
    for name in DOC:
        assert name in text
    assert "NOT to admin accounts" in text and "limits.json" in text and "AMTS_LIMITS=off" in text


def test_amts_limits_reports_a_broken_file(tmp_path):
    (tmp_path / "limits.json").write_text('{"nope": 1}')
    lines, out = capture()
    assert run_limits(root=tmp_path, out=out) == 1 and "nope" in lines[0]


def user_cmd(tmp_path, *rest, role=None, passwords=(GOOD, GOOD), confirm=""):
    lines, out = capture()
    answers = iter(passwords)
    code = run_user(list(rest), role, root=tmp_path, ask=lambda _p: next(answers), confirm=lambda _p: confirm, out=out)
    return code, "\n".join(lines)


def test_user_commands_make_list_change_and_remove_accounts(tmp_path):
    code, text = user_cmd(tmp_path, "list")
    assert code == 0 and "No accounts yet" in text
    code, text = user_cmd(tmp_path, "add", "boss", role="admin")
    assert code == 0 and "first account" in text
    code, text = user_cmd(tmp_path, "add", "vic")
    assert code == 0 and "viewer" in text
    code, text = user_cmd(tmp_path, "add", "vic")
    assert code == 1 and "already" in text
    code, text = user_cmd(tmp_path, "list")
    assert "boss" in text and "vic" in text and "active" in text
    assert user_cmd(tmp_path, "disable", "vic")[0] == 0 and "disabled" in user_cmd(tmp_path, "list")[1]
    assert user_cmd(tmp_path, "enable", "vic")[0] == 0
    assert user_cmd(tmp_path, "role", "vic", "admin")[0] == 0
    assert user_cmd(tmp_path, "role", "vic", "viewer")[0] == 0
    assert user_cmd(tmp_path, "signout", "vic")[0] == 0
    assert user_cmd(tmp_path, "unlock")[0] == 0 and user_cmd(tmp_path, "unlock", "vic")[0] == 0
    code, text = user_cmd(tmp_path, "remove", "vic", confirm="vick")
    assert code == 1 and "Nothing was deleted" in text
    assert user_cmd(tmp_path, "remove", "vic", confirm="vic")[0] == 0
    code, text = user_cmd(tmp_path, "remove", "boss", confirm="boss")
    assert code == 1 and "only admin" in text


def test_a_password_that_does_not_match_or_is_too_short_saves_nothing(tmp_path):
    code, text = user_cmd(tmp_path, "add", "boss", role="admin", passwords=(GOOD, GOOD + "x"))
    assert code == 1 and "not the same" in text
    code, text = user_cmd(tmp_path, "add", "boss", role="admin", passwords=("short", "short"))
    assert code == 1 and "12" in text
    assert "No accounts yet" in user_cmd(tmp_path, "list")[1]


def test_user_command_without_an_action_or_a_name_explains(tmp_path):
    code, text = user_cmd(tmp_path)
    assert code == 0 and "amts user add" in text
    assert user_cmd(tmp_path, "nonsense")[0] == 2
    code, text = user_cmd(tmp_path, "add")
    assert code == 2 and "needs a name" in text
    assert user_cmd(tmp_path, "role", "boss", "emperor")[0] == 2
