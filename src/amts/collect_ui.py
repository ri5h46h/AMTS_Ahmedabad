"""The collector screen (``amts collect``) and its plain-text mode.

    amts collect                 screen: counts, route table, recent events
    amts collect --plain         one text line per request, for tmux or a log file
    amts collect --once          ask about every route once, print a summary, exit
    amts collect --once --limit 10 --plain     a small first trial

Keys on the screen: p pause / resume   f fetch the selected route next   + / - faster / slower
                    s change sort   Up/Down PgUp/PgDn Home/End   q quit
"""

from __future__ import annotations

import curses
import os
import time
from datetime import datetime
from typing import Any

from amts.api import IST, AmtsClient
from amts.collector import (
    ACTIVE_S,
    FRESH_S,
    STALE_S,
    Collector,
    RouteState,
    Stats,
    acquire_lock,
    build_groups,
    gps_age,
    natural_key,
    order_groups,
    release_lock,
    running_buses,
)
from amts.fleet import Fleet
from amts.masters import Masters
from amts.tui import ESC, CursesScreen, fit

SORTS = ("buses", "due", "name", "problems")
GAP_STEPS = [2, 3, 4, 5, 6, 8, 10, 15, 20, 30, 45, 60, 90, 120]


def dur(seconds: float) -> str:
    seconds = max(0, round(seconds))
    if seconds < 90:
        return f"{seconds}s"
    if seconds < 5400:
        return f"{seconds / 60:.0f}m"
    return f"{seconds / 3600:.1f}h"


def clock_text(seconds: float) -> str:
    seconds = int(seconds)
    return f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


def size_text(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return ""


class CollectUI:
    def __init__(self, collector: Collector, fleet: Fleet | None = None) -> None:
        self.c = collector
        self.fleet = fleet
        self.sort = "buses"
        self.cursor = 0
        self.top = 0
        self.quit = False
        self.message = ""
        self.message_until = 0.0
        self._registry: tuple[float, str] = (0.0, "")

    def say(self, text: str) -> None:
        self.message, self.message_until = text, time.time() + 5

    # ---- data for the screen ----

    def rows(self, stats: Stats) -> list[RouteState]:
        key = {
            "buses": lambda s: (-len(s.buses), natural_key(s.group.base)),
            "due": lambda s: s.next_due,
            "name": lambda s: natural_key(s.group.base),
            "problems": lambda s: (-s.failures, natural_key(s.group.base)),
        }[self.sort]
        return sorted(stats.routes, key=key)

    def registry_text(self) -> str:
        if self.fleet is None:
            return ""
        now = time.time()
        if now - self._registry[0] > 10:
            rows = self.fleet.all()
            text = f"registry: {len({r.regno.lower() for r in rows})} buses on {len({r.route_no for r in rows})} routes"
            self._registry = (now, text if not self.fleet.error else f"registry problem: {self.fleet.error}")
        return self._registry[1]

    # ---- keys ----

    def on_key(self, k: int) -> None:
        if k in (-1, curses.KEY_RESIZE):
            return
        stats = self.c.view()
        rows = self.rows(stats)
        n = len(rows)
        if k in (ord("q"), ESC):
            self.quit = True
        elif k == ord("p"):
            self.c.resume() if stats.paused else self.c.pause("paused by you")
        elif k in (ord("+"), ord("=")):
            self._gap(stats, -1)
        elif k in (ord("-"), ord("_")):
            self._gap(stats, +1)
        elif k == ord("s"):
            self.sort = SORTS[(SORTS.index(self.sort) + 1) % len(SORTS)]
            self.cursor = self.top = 0
        elif k == ord("f") and rows:
            base = rows[min(self.cursor, n - 1)].group.base
            self.c.fetch_now(base)
            self.say(f"{base} will be asked next (after the gap)")
        elif k in (curses.KEY_UP, ord("k")):
            self.cursor = max(0, self.cursor - 1)
        elif k in (curses.KEY_DOWN, ord("j")):
            self.cursor = min(max(0, n - 1), self.cursor + 1)
        elif k == curses.KEY_PPAGE:
            self.cursor = max(0, self.cursor - 10)
        elif k == curses.KEY_NPAGE:
            self.cursor = min(max(0, n - 1), self.cursor + 10)
        elif k == curses.KEY_HOME:
            self.cursor = 0
        elif k == curses.KEY_END:
            self.cursor = max(0, n - 1)

    def _gap(self, stats: Stats, direction: int) -> None:
        steps = GAP_STEPS
        i = min(range(len(steps)), key=lambda j: abs(steps[j] - stats.gap_s))
        self.c.set_gap(steps[min(max(i + direction, 0), len(steps) - 1)])

    # ---- drawing ----

    def draw(self, scr: Any) -> None:
        scr.clear()
        h, w = scr.size()
        if h < 12 or w < 60:
            scr.put(0, 0, "terminal too small", "warn")
            return
        st = self.c.view()
        now = st.now
        t = st.totals
        running = running_buses(st.routes, now)
        ages = [gps_age(b, now) for b in running]
        fresh = sum(1 for a in ages if a is not None and a <= FRESH_S)
        stale = sum(1 for a in ages if a is None or a > STALE_S)
        fetched_once = [r for r in st.routes if r.last_fetch is not None]
        with_buses = sum(1 for r in st.routes if r.buses)
        overdue = sum(1 for r in st.routes if r.next_due < now - 60)
        oldest = max((now - r.last_fetch for r in fetched_once if r.buses), default=None)

        if st.paused:
            state, style = f"PAUSED: {st.stop_reason}" if st.stop_reason else "PAUSED", "warn"
        elif st.breaker_until > now:
            state, style = f"RESTING after repeated failures, {dur(st.breaker_until - now)} left", "warn"
        else:
            state, style = "RUNNING", "ok"
        done = t.ok + t.failed
        avg = f"{t.seconds / done:.1f} s" if done else "-"
        per_min = f"{st.recent_requests / 5:.1f}/min" if now - st.started >= 60 else f"{st.recent_requests} so far"
        doing = f"asking {st.current} ({dur(now - st.current_since)})" if st.current else "waiting"

        scr.put(
            0,
            0,
            fit(
                f" AMTS collector | up {clock_text(now - st.started)} | gap {st.gap_s:g} s | routes with buses every {dur(st.active_s)} | {st.files}",
                w,
            ),
            "hdr",
        )
        scr.put(1, 0, fit(f"State     {state}", w), style)
        scr.put(
            2,
            0,
            fit(
                f"Requests  {t.ok} ok, {t.failed} failed | {per_min} (last 5 min) | {size_text(st.bytes_in)} received | average {avg} | {doing}",
                w,
            ),
        )
        scr.put(
            3,
            0,
            fit(
                f"Routes    {len(st.routes)} in all | asked at least once {len(fetched_once)} | with buses now {with_buses} | overdue {overdue} | oldest data with buses {dur(oldest) if oldest is not None else '-'}",
                w,
            ),
        )
        scr.put(
            4,
            0,
            fit(
                f"Buses     {len(running)} running now | GPS fresh {fresh} | stale {stale} | seen this session {st.buses_seen}   {self.registry_text()}",
                w,
            ),
        )
        scr.put(
            5,
            0,
            fit(
                f"Saved     {st.rows_today} rows today ({size_text(st.file_bytes)}) | repeated fixes skipped {t.duplicate} | stale flagged {t.stale} | bad position {t.bad_position} | outside area {t.outside_area} | gps jumps {t.gps_jump}",
                w,
            ),
        )

        ev_n = min(6, max(0, h - 20))
        table_top = 7
        table_bottom = h - 1 - (ev_n + 1 if ev_n else 0)
        scr.put(
            6,
            0,
            fit(
                f"  {'Route':<12} {'Buses':>5}  {'Asked':>9}  {'Next':>8}  {'Every':>6}  Note (sorted by {self.sort}; s changes)",
                w,
            ),
            "dim",
        )
        rows = self.rows(st)
        height = max(1, table_bottom - table_top)
        self.cursor = min(self.cursor, max(0, len(rows) - 1))
        if self.cursor < self.top:
            self.top = self.cursor
        if self.cursor >= self.top + height:
            self.top = self.cursor - height + 1
        for i, r in enumerate(rows[self.top : self.top + height]):
            idx = self.top + i
            asked = f"{dur(now - r.last_fetch)} ago" if r.last_fetch is not None else "never"
            nxt = "due" if r.next_due <= now else f"in {dur(r.next_due - now)}"
            every = dur(r.interval) if r.interval else "-"
            note = (
                r.last_error
                if r.failures
                else ("manual" if r.manual else (f"{r.group.variants} variants" if r.group.variants > 2 else ""))
            )
            style = "sel" if idx == self.cursor else ("warn" if r.failures else ("bold" if r.buses else "dim"))
            line = f"{r.group.base:<12} {len(r.buses):>5}  {asked:>9}  {nxt:>8}  {every:>6}  {note}"
            scr.put(
                table_top + i, 0, fit("  " + line, w).ljust(w) if idx == self.cursor else fit("  " + line, w), style
            )
        if ev_n:
            scr.put(table_bottom, 0, fit("Recent", w), "dim")
            for i, (when, text) in enumerate(st.events[-ev_n:]):
                stamp = datetime.fromtimestamp(when, IST).strftime("%H:%M:%S")
                bad = "FAILED" in text or "problem" in text or "stopped" in text or "resting" in text
                scr.put(table_bottom + 1 + i, 0, fit(f"  {stamp}  {text}", w), "warn" if bad else "")
        if self.message and time.time() < self.message_until:
            scr.put(h - 1, 0, fit(self.message, w), "warn")
        else:
            scr.put(
                h - 1,
                0,
                fit("p pause  f ask selected route next  +/- faster/slower  s sort  Up/Down  q quit", w),
                "dim",
            )


def _summary(c: Collector) -> list[str]:
    st = c.view()
    t = st.totals
    running = running_buses(st.routes, st.now)
    return [
        f"routes asked {sum(1 for r in st.routes if r.last_fetch is not None)} of {len(st.routes)}; "
        f"requests {t.ok} ok, {t.failed} failed; received {size_text(st.bytes_in)}",
        f"buses listed now {len(running)}; seen {st.buses_seen}; rows saved this session {c.session_rows} "
        f"(repeated {t.duplicate}, stale {t.stale}, bad position {t.bad_position}, outside area {t.outside_area}, gps jumps {t.gps_jump})",
        f"positions file: {st.files}",
    ]


def run_collect(client: AmtsClient, masters: Masters, args: Any) -> int:
    rows = masters.rows("routes")
    if not rows:
        print("no saved route list yet: run  amts refresh  first")
        return 1
    root = masters.root.parent
    fleet = Fleet(root / "fleet.db")
    groups = order_groups(build_groups(rows), fleet, time.time())
    if args.only:
        wanted = [w.strip() for w in args.only.split(",") if w.strip()]
        known = {g.base.lower() for g in groups}
        missing = [w for w in wanted if w.lower() not in known]
        groups = [g for g in groups if g.base.lower() in {w.lower() for w in wanted}]
        if missing:
            print(f"not found in the saved route list: {', '.join(missing)}")
        if not groups:
            print(f"none of these routes found: {args.only}")
            return 1
    if args.limit:
        groups = groups[: args.limit]
    problem = acquire_lock(root)
    if problem:
        print(problem)
        return 1
    plain = args.plain or args.once
    # A few chosen routes are asked every minute; a sweep of all routes can't keep up with that, so it keeps 3 minutes.
    every = args.every if args.every else (60.0 if args.only else ACTIVE_S)
    collector = Collector(
        client, groups, root, fleet=fleet, gap_s=args.gap, active_s=every, on_event=print if plain else None
    )
    try:
        if args.once:
            started = time.time()
            collector.run_once()
            print()
            for line in _summary(collector):
                print(line)
            print(f"took {time.time() - started:.0f} s")
            st = collector.view()
            return 1 if st.paused or st.totals.failed and not st.totals.ok else 0
        collector.start()
        if plain:
            try:
                while True:
                    time.sleep(1)
            except KeyboardInterrupt:
                pass
            print()
            for line in _summary(collector):
                print(line)
            return 0
        os.environ.setdefault("ESCDELAY", "25")
        ui = CollectUI(collector, fleet)

        def loop(stdscr: Any) -> None:
            try:
                curses.curs_set(0)
            except curses.error:
                pass
            stdscr.timeout(250)
            scr = CursesScreen(stdscr)
            while not ui.quit:
                ui.draw(scr)
                scr.refresh()
                ui.on_key(stdscr.getch())

        curses.wrapper(loop)
        print("collector stopped")
        for line in _summary(collector):
            print(line)
        return 0
    except KeyboardInterrupt:
        return 130
    finally:
        collector.stop()
        release_lock(root)


__all__ = ["CollectUI", "run_collect"]
