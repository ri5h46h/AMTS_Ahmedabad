"""The guard: one piece of middleware in front of the whole dashboard.

For every request it answers four questions, in this order:

1. Is login required at all?  Yes when at least one account exists (data/users.db), or the server was started with
   --require-login, or it listens on a public address. No accounts and none required (your own computer): everything
   is open, exactly like before login existed, and nobody is limited.
2. Who is this?  The login cookie is looked up in the session table. Nobody: the sign-in page (for pages) or 401 (for
   the API). Only the sign-in page and its three small files are open to everybody.
3. May this role open it?  Viewers get the map, routes, buses, stops, fleet and history. Admins also get the collector,
   the API check, the lists refresh, the file downloads and /docs. Anything else an admin-only address: 403.
4. Is a viewer within the limits (limits.py)?  Admins are never limited. Too much: 429 with "Retry-After".

It also refuses a browser request that another website started (a form on a different site that tries to use your
cookie), and adds the usual safety headers to every answer.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any
from urllib.parse import parse_qs, urlsplit

from starlette.datastructures import MutableHeaders
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response

from amts.web.auth import COOKIE_PLAIN, COOKIE_SECURE, AuthStore, User
from amts.web.limits import VIEWER, Limiter, current_actor

Scope = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[MutableMapping[str, Any]]]
Send = Callable[[MutableMapping[str, Any]], Awaitable[None]]

PUBLIC_PATHS = {"/login", "/api/auth/login", "/api/auth/me"}
PUBLIC_STATIC = {"/static/theme.css", "/static/theme-init.js", "/static/login.js"}
REDIRECT_PAGES = {"/", "/collector", "/docs", "/redoc"}  # a person without a session is sent to the sign-in page
ADMIN_PATHS = {
    "/collector",
    "/docs",
    "/redoc",
    "/openapi.json",
    "/api/limits",
    "/api/health",
    "/api/check",
    "/api/check/start",
    "/api/lists/refresh",
    "/api/history/download",
}
ADMIN_PREFIXES = ("/api/collector",)
AMC_PATHS = {"/api/route", "/api/route/check", "/api/bus"}  # may reach AMC
BOARD_PATHS = {"/api/stops/board"}  # may reach AMC, and takes very long
UNSAFE = {"POST", "PUT", "PATCH", "DELETE"}


def is_admin_only(path: str) -> bool:
    return path in ADMIN_PATHS or path.startswith(ADMIN_PREFIXES)


def request_kind(path: str, query: str) -> str:
    """'amc', 'board' or 'local': which limit a viewer's request counts against."""
    if path in BOARD_PATHS:
        return "board"
    if path in AMC_PATHS:
        if path == "/api/bus" and parse_qs(query).get("ask", [""])[0].lower() in ("false", "0", "no"):
            return "local"  # /api/bus?ask=false only reads what is saved
        return "amc"
    return "local"


def cookie_names(secure: bool) -> tuple[str, ...]:
    return (COOKIE_SECURE, COOKIE_PLAIN) if secure else (COOKIE_PLAIN, COOKIE_SECURE)


def client_ip(scope: Scope) -> str:
    """The address of the browser. Behind Caddy or Tailscale on the same machine uvicorn has already put the real
    address here (it trusts X-Forwarded-For only from 127.0.0.1); a request straight from the internet cannot fake it."""
    c = scope.get("client")
    return c[0] if c else ""


def looks_cross_site(headers: dict[str, str]) -> bool:
    if headers.get("sec-fetch-site", "").lower() == "cross-site":
        return True
    origin = headers.get("origin")
    if origin is not None:
        host = headers.get("host", "").lower()
        return urlsplit(origin).netloc.lower() != host
    return False


class GuardMiddleware:
    def __init__(self, app: Callable[..., Awaitable[None]], *, require_login: bool = False) -> None:
        self.app = app
        self.require_login = require_login

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        state = scope["app"].state
        store: AuthStore | None = getattr(state, "auth", None)
        if store is None:  # the app has not started (no lifespan): nothing to guard with
            await self.app(scope, receive, send)
            return

        secure = scope.get("scheme") == "https"

        async def send_safe(message: MutableMapping[str, Any]) -> None:
            if message["type"] == "http.response.start":
                h = MutableHeaders(scope=message)
                h.setdefault("X-Content-Type-Options", "nosniff")
                h.setdefault("X-Frame-Options", "DENY")
                h.setdefault("Referrer-Policy", "same-origin")
                if secure:
                    h.setdefault("Strict-Transport-Security", "max-age=15552000")
                if scope["path"].startswith("/api/auth/") or scope["path"] == "/login":
                    h["Cache-Control"] = "no-store"
            await send(message)

        path: str = scope["path"]
        method: str = scope["method"]
        query = scope.get("query_string", b"").decode("latin1")
        required = self.require_login or store.has_users()
        scope.setdefault("state", {})

        # ---- 1. login not required: open, nobody is limited (own computer, no accounts made yet)
        if not required:
            scope["state"]["user"] = None
            scope["state"]["required"] = False
            token = current_actor.set("admin")
            try:
                await self.app(scope, receive, send_safe)
            finally:
                current_actor.reset(token)
            return

        # ---- a browser request started by another website is refused (the cookie would ride along)
        if method in UNSAFE:
            headers = {k.decode("latin1").lower(): v.decode("latin1") for k, v in scope["headers"]}
            if looks_cross_site(headers):
                await self._json(
                    scope, receive, send_safe, 403, "This request came from another website and was refused."
                )
                return

        # ---- 2. who is this?
        request = Request(scope, receive)
        cookie = ""
        for name in cookie_names(secure):
            if request.cookies.get(name):
                cookie = request.cookies[name]
                break
        user: User | None = store.session_user(cookie)
        scope["state"]["user"] = user
        scope["state"]["token"] = cookie
        scope["state"]["required"] = True

        public = path in PUBLIC_PATHS or path in PUBLIC_STATIC
        if user is None and not public:
            if method in ("GET", "HEAD") and path in REDIRECT_PAGES:
                nxt = path if path != "/" else ""
                target = "/login" + (f"?next={nxt}" if nxt else "")
                await RedirectResponse(target, status_code=303)(scope, receive, send_safe)
            else:
                await self._json(scope, receive, send_safe, 401, "Please sign in.", login=True)
            return

        # ---- 3. may this role open it?
        if user is not None and not user.is_admin and is_admin_only(path):
            if method in ("GET", "HEAD") and path == "/collector":
                await RedirectResponse("/", status_code=303)(scope, receive, send_safe)
            else:
                await self._json(scope, receive, send_safe, 403, "This needs an admin account.")
            return

        # ---- 4. limits (viewers only)
        admission = None
        limiter: Limiter | None = getattr(state, "limiter", None)
        actor = "anonymous" if user is None else user.role
        counted = path.startswith("/api/") and not path.startswith(
            "/api/auth/"
        )  # who-am-I and sign-out are never refused
        if user is not None and actor == VIEWER and limiter is not None and counted:
            admission = limiter.admit(user.id, request_kind(path, query))
            if not admission.ok:
                wait = max(1, round(admission.retry_after_s))
                await self._json(scope, receive, send_safe, 429, admission.message, retry_after_s=wait, busy=True)
                return

        token = current_actor.set(actor)
        try:
            await self.app(scope, receive, send_safe)
        finally:
            current_actor.reset(token)
            if admission is not None:
                admission.release()

    @staticmethod
    async def _json(scope: Scope, receive: Receive, send: Send, status: int, detail: str, **extra: Any) -> None:
        headers = {}
        if "retry_after_s" in extra:
            headers["Retry-After"] = str(extra["retry_after_s"])
        response: Response = JSONResponse({"detail": detail, **extra}, status_code=status, headers=headers)
        await response(scope, receive, send)
