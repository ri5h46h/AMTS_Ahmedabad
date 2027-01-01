"""The web dashboard and its API (FastAPI).

Start it from the project folder:

    uv run amts web                              the usual way (options: --port, --host, --no-refresh)
    uv run uvicorn amts.web.app:app --reload     the same app, started by uvicorn itself

Then open  http://127.0.0.1:8000/        the dashboard (map, route and bus views, fleet, stop board, history)
           http://127.0.0.1:8000/collector   the collector page (a switch, OFF every time the dashboard starts)
           http://127.0.0.1:8000/docs        every endpoint, with a "Try it out" button

All the work is done in service.py, collect_service.py and history.py. This file only turns them into URLs.
"""

from __future__ import annotations

import os
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any

from fastapi import FastAPI, Query, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from amts.api import TooBusy
from amts.collector import DEFAULT_GAP_S, MAX_GAP_S, MIN_ACTIVE_S, MIN_GAP_S
from amts.lane import IDLE_MAX_BUSES
from amts.web.auth import COOKIE_PLAIN, COOKIE_SECURE, SESSION_S, AuthError, AuthStore
from amts.web.guard import GuardMiddleware, client_ip
from amts.web.history import valid_day
from amts.web.limits import MAX_PASSWORD_HINT, Limiter, Limits, describe, load_limits
from amts.web.service import Backend, BadRequest, NotFound, WebError

STATIC = Path(__file__).parent / "static"


def safe_next(target: str) -> str:
    """Where to go after signing in: only a path on this server, never another address."""
    if (
        target.startswith("/")
        and not target.startswith("//")
        and "\\" not in target
        and ":" not in target.split("?")[0]
    ):
        return target
    return "/"


AREA = (22.5, 23.8, 72.0, 73.2)  # lat min, lat max, lon min, lon max: the same box the collector uses

DESCRIPTION = """
**AMTS Ahmedabad bus dashboard** (research project). The data comes from the open API behind amdavadone.in, which is
not GTFS. Nothing here is an official AMC service.

* `/api/route`, `/api/bus`, `/api/stops/board` ask the AMC server (one request at a time, at least 2 s apart; a route
  answer younger than 10 s is reused, and so is every answer the collector just got).
* `/api/fleet` and `/api/history/*` only read the files the collector saved (`data/positions`, `data/health`).
* `/api/collector/*` is the collector: **OFF every time the dashboard starts**. Turn it on only with permission to
  collect from AMC; a few chosen routes, not the whole city, are the default.
* Positions that are not from the server (our own guesses) are always marked as guesses.
"""

TAGS = [
    {"name": "overview", "description": "Is everything loaded and answering?"},
    {"name": "routes", "description": "Search routes, open one: stops, live buses, progress along the line."},
    {"name": "buses", "description": "Search a number plate, ask about one bus, read what is saved about it."},
    {"name": "stops", "description": "Stops and the arrival board of a stop."},
    {"name": "fleet", "description": "Today's buses as the collector saved them (reads a file, asks nobody)."},
    {"name": "history", "description": "Saved days: numbers by hour and route, one bus's trail, file download."},
    {"name": "collector", "description": "The collector switch and its numbers."},
    {"name": "account", "description": "Sign in, sign out, change your own password, who am I."},
]


class LoginBody(BaseModel):
    name: str = Field(max_length=64)
    password: str = Field(max_length=MAX_PASSWORD_HINT)


class PasswordBody(BaseModel):
    current: str = Field(max_length=MAX_PASSWORD_HINT)
    new: str = Field(max_length=MAX_PASSWORD_HINT)


class CollectorStart(BaseModel):
    routes: list[str] = Field(
        default_factory=list,
        description="Route numbers to collect, e.g. ['71/1sh', '66/3', '72']. Empty + all_routes=false is refused.",
    )
    all_routes: bool = Field(
        False, description="Collect every route (a slow sweep of the whole city). Needs routes to be empty."
    )
    gap_s: float = Field(DEFAULT_GAP_S, ge=MIN_GAP_S, le=MAX_GAP_S, description="Seconds to wait after each request")
    every_s: float | None = Field(
        None,
        ge=MIN_ACTIVE_S,
        le=3600,
        description="Seconds before a route that has buses is asked again (default 60 for chosen routes, 180 for all)",
    )
    idle: bool = Field(
        True, description="Also ask about buses of the chosen routes that have no trip (one request each)"
    )
    idle_max: int = Field(IDLE_MAX_BUSES, ge=1, le=200, description="Most such buses to look after")

    model_config = {
        "json_schema_extra": {
            "examples": [{"routes": ["71/1sh", "66/3", "72"], "gap_s": 4, "every_s": 60, "idle": True, "idle_max": 60}]
        }
    }


def create_app(
    backend: Backend | None = None,
    *,
    auto_refresh: bool | None = None,
    require_login: bool | None = None,
    limits: Limits | None = None,
    clock: Callable[[], float] = time.time,
) -> FastAPI:
    """Make the app. Tests pass a ready backend; otherwise one is made at start-up (and closed at shutdown).

    Login: required when an account exists (data/users.db) or `require_login` / AMTS_REQUIRE_LOGIN is set; with no
    accounts and neither set it is open, as it was before login existed (see guard.py).
    """
    login_forced = (
        require_login
        if require_login is not None
        else os.environ.get("AMTS_REQUIRE_LOGIN", "").strip().lower() in ("1", "true", "yes", "on")
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if backend is not None:
            app.state.backend = backend
        else:
            refresh = auto_refresh if auto_refresh is not None else os.environ.get("AMTS_WEB_NO_REFRESH", "") == ""
            app.state.backend = Backend(auto_refresh=refresh)
        be = app.state.backend
        if limits is not None:
            app.state.limits, app.state.limits_source = limits, {}
        else:
            app.state.limits, app.state.limits_source = load_limits(be.root)
        app.state.auth = AuthStore(be.root, limits=app.state.limits, clock=clock)
        app.state.limiter = be.limiter = Limiter(app.state.limits, clock=clock)
        be.client.gate = app.state.limiter.gate  # the shared budget for viewers; admins and the collector pass freely
        try:
            yield
        finally:
            be.client.gate = None
            be.limiter = None
            be.close()

    app = FastAPI(
        title="AMTS Ahmedabad bus dashboard",
        version="0.1",
        description=DESCRIPTION,
        openapi_tags=TAGS,
        lifespan=lifespan,
    )

    app.add_middleware(GuardMiddleware, require_login=login_forced)

    def b(request: Request) -> Backend:
        return request.app.state.backend

    @app.exception_handler(WebError)
    async def web_error(_request: Request, exc: WebError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=exc.status)

    @app.exception_handler(TooBusy)
    async def too_busy(_request: Request, exc: TooBusy) -> JSONResponse:
        wait = max(1, round(exc.retry_after_s))
        return JSONResponse(
            {"detail": str(exc), "busy": True, "retry_after_s": wait},
            status_code=429,
            headers={"Retry-After": str(wait)},
        )

    # ------------------------------------------------------------------ pages

    @app.get("/", include_in_schema=False)
    def page_home() -> FileResponse:
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})

    @app.get("/collector", include_in_schema=False)
    def page_collector() -> FileResponse:
        return FileResponse(STATIC / "collector.html", headers={"Cache-Control": "no-cache"})

    @app.get("/login", include_in_schema=False)
    def page_login(request: Request, next: str = "") -> Response:
        if not request.state.required or request.state.user is not None:
            return RedirectResponse(safe_next(next), status_code=303)
        return FileResponse(STATIC / "login.html", headers={"Cache-Control": "no-store"})

    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    # ------------------------------------------------------------------ account

    def cookie_name(request: Request) -> str:
        return COOKIE_SECURE if request.url.scheme == "https" else COOKIE_PLAIN

    @app.get("/api/auth/me", tags=["account"], summary="Who am I? (open to everybody; says whether login is needed)")
    def auth_me(request: Request) -> dict[str, Any]:
        user = request.state.user
        required = bool(request.state.required)
        return {
            "required": required,
            "authenticated": user is not None or not required,
            "name": user.name if user else None,
            "role": user.role if user else ("admin" if not required else None),
            "no_accounts": required and not request.app.state.auth.has_users(),
        }

    @app.post("/api/auth/login", tags=["account"], summary="Sign in with a name and a password")
    def auth_login(request: Request, body: LoginBody) -> JSONResponse:
        store: AuthStore = request.app.state.auth
        ip = client_ip(request.scope)
        result = store.verify_login(body.name, body.password, ip)
        if result.user is None and result.blocked_s > 0:
            wait = max(1, round(result.blocked_s))
            mins = max(1, round(wait / 60))
            return JSONResponse(
                {
                    "detail": f"Too many wrong passwords. Try again in {mins} minute{'s' if mins != 1 else ''}.",
                    "blocked": True,
                    "retry_after_s": wait,
                },
                status_code=429,
                headers={"Retry-After": str(wait)},
            )
        if result.user is None:
            return JSONResponse({"detail": "Wrong name or password."}, status_code=401)
        token = store.new_session(result.user, ip, request.headers.get("user-agent", ""))
        response = JSONResponse({"name": result.user.name, "role": result.user.role})
        response.set_cookie(
            cookie_name(request), token, max_age=SESSION_S, path="/", httponly=True, samesite="lax",
            secure=request.url.scheme == "https",
        )  # fmt: skip
        return response

    @app.post("/api/auth/logout", tags=["account"], summary="Sign out (this device only)")
    def auth_logout(request: Request) -> JSONResponse:
        request.app.state.auth.end_session(request.state.token if hasattr(request.state, "token") else None)
        response = JSONResponse({"ok": True})
        for name in (COOKIE_PLAIN, COOKIE_SECURE):
            response.delete_cookie(name, path="/")
        return response

    @app.post(
        "/api/auth/password", tags=["account"], summary="Change your own password (your other devices are signed out)"
    )
    def auth_password(request: Request, body: PasswordBody) -> dict[str, Any]:
        user = request.state.user
        if user is None:
            raise BadRequest("There is no account to change: the dashboard is open because no account exists yet.")
        try:
            request.app.state.auth.change_own_password(user, body.current, body.new, keep_token=request.state.token)
        except AuthError as exc:
            raise BadRequest(str(exc)) from exc
        return {"ok": True}

    @app.get(
        "/api/limits",
        tags=["account"],
        summary="The request limits in force (admin only). Change them in data/limits.json",
    )
    def limits_in_force(request: Request) -> dict[str, Any]:
        return {
            "limits": describe(request.app.state.limits, request.app.state.limits_source),
            "file": "data/limits.json",
        }

    # ------------------------------------------------------------------ overview

    @app.get(
        "/api/status", tags=["overview"], summary="Small status for the header: saved lists, today's file, collector"
    )
    def status(request: Request) -> dict[str, Any]:
        return b(request).status()

    @app.get("/api/health", tags=["overview"], summary="What is loaded: saved lists, registry, data folder")
    def health(request: Request) -> dict[str, Any]:
        be = b(request)
        return {
            "data_dir": str(be.root),
            "lists": be.masters_info(),
            "registry": {"sightings": len(be.fleet.all()), "error": be.fleet.error},
            "routes_known": len(be.groups()),
            "days_saved": len(be.history.day_names()),
            "collector": be.collector.brief(),
            "status": be.status(),
        }

    @app.get("/api/lists", tags=["overview"], summary="The saved lists (routes, stops, vehicles ...): rows and age")
    def lists(request: Request) -> dict[str, Any]:
        return b(request).masters_info()

    @app.post(
        "/api/lists/refresh",
        tags=["overview"],
        summary="Download the saved lists again (in the background)",
        description="Without `force`, only lists older than 6 hours are downloaded. Each list is checked before it replaces the old one.",
    )
    def lists_refresh(request: Request, force: bool = Query(False)) -> dict[str, Any]:
        return b(request).refresh_masters(force=force)

    @app.get("/api/check", tags=["overview"], summary="Result of the last API check")
    def check(request: Request) -> dict[str, Any]:
        return b(request).api_check_state()

    @app.post(
        "/api/check/start",
        tags=["overview"],
        summary="Ask every endpoint once and report OK / NO DATA / WARN / FAIL (like `amts status`)",
        description="About 15 requests, one every 2 s. Refused while the collector is on.",
    )
    def check_start(request: Request) -> dict[str, Any]:
        return b(request).start_api_check()

    # ------------------------------------------------------------------ routes

    @app.get("/api/routes", tags=["routes"], summary="Search routes by number or by a stop name in the route name")
    def routes(
        request: Request,
        q: Annotated[str, Query(min_length=1, description="e.g. 71, 101sh, 'iskcon'")],
        limit: int = Query(12, ge=1, le=50),
    ) -> list[dict[str, Any]]:
        return b(request).search_routes(q, limit)

    @app.get(
        "/api/route",
        tags=["routes"],
        summary="One route: both directions with stops, live buses, progress along the line, and buses missing from the list",
        description=(
            "Asks the AMC server unless an answer younger than `max_age_s` exists (the collector's answers count). "
            "`shapes=true` also loads the route line (kept on disk for 30 days) to work out progress; the first time for a "
            "route this takes a few extra requests. `line=true` adds the line itself as [lat, lon] points. "
            "`missing` lists buses seen on this route before that route tracking does not list now."
        ),
    )
    def route(
        request: Request,
        route: Annotated[str, Query(description="route number without direction, e.g. 71/1sh")],
        max_age_s: float = Query(10.0, ge=0, le=3600),
        shapes: bool = Query(True),
        line: bool = Query(False),
    ) -> dict[str, Any]:
        return b(request).route_live(route, max_age_s=max_age_s, shapes=shapes, line=line)

    @app.get(
        "/api/route/variants",
        tags=["routes"],
        summary="The route records behind one route number (-D, -U, short runs ...)",
    )
    def route_variants(request: Request, route: str = Query(...)) -> dict[str, Any]:
        return b(request).route_variants(route)

    @app.post(
        "/api/route/check",
        tags=["routes"],
        summary="Ask about ONE bus of this route that route tracking does not list, and say what it seems to be doing",
        description="One request. The answer is our guess from GPS positions (moving or parked, on the line or not).",
    )
    def route_check(request: Request, route: str = Query(...), regno: str = Query(...)) -> dict[str, Any]:
        return b(request).check_missing(route, regno)

    # ------------------------------------------------------------------ buses

    @app.get("/api/buses/search", tags=["buses"], summary="Find a bus by its number plate (whole plate or last digits)")
    def buses_search(
        request: Request,
        q: Annotated[str, Query(min_length=1, description="e.g. ABAC-66 or 66")],
        limit: int = Query(10, ge=1, le=50),
    ) -> list[dict[str, Any]]:
        return b(request).search_buses(q, limit)

    @app.get(
        "/api/bus",
        tags=["buses"],
        summary="One bus: what the server says now, where it is, which route line fits, and what is saved about it",
        description=(
            "One request to the server (skipped with `ask=false`). A bus with no trip still has a position; `assessment` is "
            "our guess (moving or parked, on the line or not) and is marked so."
        ),
    )
    def bus(
        request: Request,
        regno: Annotated[str, Query(description="number plate, e.g. ABAC-66")],
        vehicle_id: int | None = Query(
            None, description="the API's vehicle id (looked up from the saved list when missing)"
        ),
        ask: bool = Query(True),
    ) -> dict[str, Any]:
        return b(request).bus(regno, vehicle_id, ask=ask)

    @app.get("/api/bus/saved", tags=["buses"], summary="Only what is saved about a bus (no request to the server)")
    def bus_saved(request: Request, regno: str = Query(...)) -> dict[str, Any]:
        return b(request).bus_saved(regno)

    # ------------------------------------------------------------------ stops

    @app.get("/api/stops", tags=["stops"], summary="Find stops by name or code")
    def stops(
        request: Request, q: Annotated[str, Query(min_length=1)], limit: int = Query(10, ge=1, le=50)
    ) -> list[dict[str, Any]]:
        return b(request).search_stops(q, limit)

    @app.get("/api/stops/in", tags=["stops"], summary="Stops inside a map window (the page uses it when zoomed in)")
    def stops_in(
        request: Request,
        south: float = Query(..., ge=AREA[0], le=AREA[1]),
        north: float = Query(..., ge=AREA[0], le=AREA[1]),
        west: float = Query(..., ge=AREA[2], le=AREA[3]),
        east: float = Query(..., ge=AREA[2], le=AREA[3]),
        limit: int = Query(1500, ge=1, le=3000),
    ) -> list[dict[str, Any]]:
        return b(request).stops_in(south, west, north, east, limit)

    @app.get(
        "/api/stops/board",
        tags=["stops"],
        summary="The arrival board of one stop (AMC's own estimates, soonest first)",
        description="The AMC board can take 30 to 60 seconds to answer. An answer younger than 15 s is reused.",
    )
    def stop_board(
        request: Request, station_id: int = Query(..., description="`station_id` from /api/stops")
    ) -> dict[str, Any]:
        return b(request).stop_board(station_id)

    # ------------------------------------------------------------------ fleet

    @app.get(
        "/api/fleet",
        tags=["fleet"],
        summary="Today's buses, newest GPS first, from the collector's file",
        description="Asks nobody: it reads data/positions/<today>.csv.gz. There is no call that lists the whole fleet at AMC.",
    )
    def fleet(
        request: Request,
        max_age_s: float | None = Query(None, ge=0, description="leave out buses whose last GPS is older than this"),
        route: str = Query("", description="only this route number"),
        q: str = Query("", description="part of a number plate"),
    ) -> dict[str, Any]:
        return b(request).fleet_today(max_age_s=max_age_s, route=route, q=q)

    # ------------------------------------------------------------------ history

    @app.get("/api/history/days", tags=["history"], summary="Saved days: rows, buses, routes, size")
    def history_days(request: Request) -> list[dict[str, Any]]:
        return b(request).history.days()

    @app.get(
        "/api/history/day", tags=["history"], summary="One saved day: rows by hour, by route, flags, request health"
    )
    def history_day(
        request: Request, day: str = Query(..., description="YYYY-MM-DD (Indian date)", examples=["2026-12-26"])
    ) -> dict[str, Any]:
        if not valid_day(day):
            raise BadRequest("day must look like 2026-12-26")
        out = b(request).history.day(day)
        if not out["found"]:
            raise NotFound(f"no saved positions for {day}")
        return out

    @app.get(
        "/api/history/trail", tags=["history"], summary="Every saved fix of one bus on one day (for a trail on the map)"
    )
    def history_trail(
        request: Request, regno: str = Query(...), day: str = Query(..., description="YYYY-MM-DD")
    ) -> dict[str, Any]:
        if not valid_day(day):
            raise BadRequest("day must look like 2026-12-26")
        return b(request).history.trail(regno, day)

    @app.get(
        "/api/history/download",
        tags=["history"],
        summary="Download one day's file (gzip CSV, exactly as the collector wrote it)",
        response_class=FileResponse,
    )
    def history_download(
        request: Request, kind: str = Query("positions", pattern="^(positions|health)$"), day: str = Query(...)
    ) -> FileResponse:
        if not valid_day(day):
            raise BadRequest("day must look like 2026-12-26")
        be = b(request)
        if kind == "positions":
            be.collector.flush()  # rows still waiting in memory are written first
        path = be.history.path(kind, day)
        if not path.exists():
            raise NotFound(f"no {kind} file for {day}")
        return FileResponse(path, media_type="application/gzip", filename=f"amts_{kind}_{day}.csv.gz")

    # ------------------------------------------------------------------ collector

    @app.get(
        "/api/collector",
        tags=["collector"],
        summary="Everything the collector page shows: switch, totals, routes, idle buses, events",
    )
    def collector_state(request: Request) -> dict[str, Any]:
        return b(request).collector.state()

    @app.post(
        "/api/collector/start",
        tags=["collector"],
        summary="Turn recording ON for the chosen routes (it is OFF whenever the dashboard starts)",
        description=(
            "Same collector as `uv run amts collect`: one request at a time, gzip files in data/positions and data/health. "
            "Refused (409) when another collector is already running, in a terminal or in another dashboard."
        ),
    )
    def collector_start(request: Request, body: CollectorStart) -> dict[str, Any]:
        return b(request).collector.start(
            body.routes,
            all_routes=body.all_routes,
            gap_s=body.gap_s,
            every_s=body.every_s,
            idle=body.idle,
            idle_max=body.idle_max,
        )

    @app.post("/api/collector/stop", tags=["collector"], summary="Turn recording OFF (waiting rows are written first)")
    def collector_stop(request: Request) -> dict[str, Any]:
        return b(request).collector.stop()

    @app.post("/api/collector/pause", tags=["collector"], summary="Pause or resume asking (the collector stays on)")
    def collector_pause(request: Request, paused: bool = Query(True)) -> dict[str, Any]:
        return b(request).collector.pause(paused)

    @app.post("/api/collector/gap", tags=["collector"], summary="Change the pause after each request (2 to 120 s)")
    def collector_gap(request: Request, seconds: float = Query(..., ge=MIN_GAP_S, le=MAX_GAP_S)) -> dict[str, Any]:
        return b(request).collector.set_gap(seconds)

    @app.post(
        "/api/collector/every",
        tags=["collector"],
        summary="Change how often a route that has buses is asked again (10 s or more)",
    )
    def collector_every(request: Request, seconds: float = Query(..., ge=MIN_ACTIVE_S, le=3600)) -> dict[str, Any]:
        return b(request).collector.set_every(seconds)

    @app.post("/api/collector/idle", tags=["collector"], summary="Ask (or stop asking) about buses that have no trip")
    def collector_idle(request: Request, on: bool = Query(...)) -> dict[str, Any]:
        return b(request).collector.set_idle(on)

    @app.post("/api/collector/fetch", tags=["collector"], summary="Make this route the next one asked about")
    def collector_fetch(request: Request, route: str = Query(...)) -> dict[str, Any]:
        return b(request).collector.fetch_now(route)

    @app.post("/api/collector/ask-bus", tags=["collector"], summary="Make this idle bus the next one asked about")
    def collector_ask_bus(request: Request, regno: str = Query(...)) -> dict[str, Any]:
        return b(request).collector.ask_bus_now(regno)

    @app.post(
        "/api/collector/flush",
        tags=["collector"],
        summary="Write the rows that are still waiting in memory into today's file",
    )
    def collector_flush(request: Request) -> dict[str, Any]:
        return b(request).collector.flush()

    return app


app = create_app()
