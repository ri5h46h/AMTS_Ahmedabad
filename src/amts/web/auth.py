"""Accounts, passwords, sessions and the login lock of the dashboard.

Everything is stored in ONE small SQLite file, data/users.db (made readable by you only):

    users      name, role (admin or viewer), password hash, disabled flag
    sessions   the SHA-256 of each login cookie, who it belongs to, when it ends
    attempts   wrong passwords, for the login lock     blocks   active locks

Passwords
    Only an argon2id hash is stored (argon2-cffi defaults: 64 MiB of memory, 3 rounds, about 0.1 s per check). The
    password itself is never written anywhere, never logged, and never leaves the sign-in request.
    At least 12 characters. There are no "must contain a digit" rules: length is what matters.

Sessions
    After a correct password the server makes a random 256-bit token and puts it in a cookie (HttpOnly, SameSite=Lax,
    and Secure when the page is served over https). The database keeps only the SHA-256 of the token, so a copy of
    users.db cannot be used to sign in. A session lasts 30 days from the last visit. Signing out, disabling the
    account or changing the password ends sessions at once.

The login lock (numbers in limits.py; `uv run amts limits` lists them)
    Wrong passwords are counted for the pair (name, address), for the name from anywhere, and for the address. When a
    count reaches its number that pair, name or address is locked for a while. The name lock is set much higher than
    the pair lock, so somebody far away cannot lock you out by typing your name wrongly a few times.
    `uv run amts user unlock` clears all locks.

The server never adds accounts by itself: you make them in the terminal (`uv run amts user add NAME`).
"""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

from amts.web.limits import Limits

ROLES = ("admin", "viewer")
MIN_PASSWORD = 12
MAX_PASSWORD = 200
SESSION_S = 30 * 86400
TOUCH_S = 3600  # the end of a session moves forward at most once an hour
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{1,31}$")
COOKIE_PLAIN = "amts_session"
COOKIE_SECURE = "__Host-amts_session"  # the __Host- prefix: the browser only accepts it over https, for this host only

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    role TEXT NOT NULL CHECK (role IN ('admin', 'viewer')),
    pw_hash TEXT NOT NULL,
    disabled INTEGER NOT NULL DEFAULT 0,
    created REAL NOT NULL,
    pw_changed REAL NOT NULL,
    last_login REAL
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created REAL NOT NULL,
    last_seen REAL NOT NULL,
    expires REAL NOT NULL,
    ip TEXT NOT NULL DEFAULT '',
    agent TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS sessions_user ON sessions(user_id);
CREATE TABLE IF NOT EXISTS attempts (key TEXT NOT NULL, at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS attempts_key ON attempts(key);
CREATE TABLE IF NOT EXISTS blocks (key TEXT PRIMARY KEY, until REAL NOT NULL);
"""


class AuthError(Exception):
    """Something the person at the terminal (or the sign-in form) should be told, in plain words."""


@dataclass(frozen=True, slots=True)
class User:
    id: int
    name: str
    role: str
    disabled: bool = False

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


@dataclass(slots=True)
class LoginResult:
    user: User | None = None
    blocked_s: float = 0.0  # > 0: locked, try again after this many seconds


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def check_name(name: str) -> str:
    name = name.strip()
    if not NAME_RE.match(name):
        raise AuthError(
            "A name is 2 to 32 characters: letters, digits, dot, dash or underscore, starting with a letter or digit."
        )
    return name


def check_password(name: str, password: str) -> None:
    if len(password) < MIN_PASSWORD:
        raise AuthError(
            f"The password must have at least {MIN_PASSWORD} characters (a few words in a row is a good one)."
        )
    if len(password) > MAX_PASSWORD:
        raise AuthError(f"The password may have at most {MAX_PASSWORD} characters.")
    if len(set(password)) < 5:
        raise AuthError("That password repeats the same few characters. Use something less regular.")
    if name and name.lower() in password.lower():
        raise AuthError("The password must not contain the account name.")


class AuthStore:
    def __init__(self, root: Path, *, limits: Limits | None = None, clock: Callable[[], float] = time.time) -> None:
        self.path = Path(root) / "users.db"
        self.limits = limits or Limits()
        self.clock = clock
        self._hasher = PasswordHasher()
        self._dummy: str | None = None
        self._ready = False

    # ------------------------------------------------------------------ database
    def _connect(self) -> sqlite3.Connection:
        new = not self.path.exists()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(self.path, timeout=10)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA foreign_keys = ON")
        if new:
            try:
                os.chmod(self.path, 0o600)  # the hashes and session hashes are for this account only
            except OSError:
                pass
        if not self._ready or new:
            con.executescript(SCHEMA)
            self._ready = True
        return con

    def _query(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        con = self._connect()
        try:
            return con.execute(sql, args).fetchall()
        finally:
            con.close()

    def _write(self, sql: str, args: tuple = ()) -> int:
        con = self._connect()
        try:
            with con:
                cur = con.execute(sql, args)
                return cur.rowcount
        finally:
            con.close()

    @staticmethod
    def _user(row: sqlite3.Row) -> User:
        return User(row["id"], row["name"], row["role"], bool(row["disabled"]))

    def has_users(self) -> bool:
        """Cheap enough to ask on every request. Counts disabled accounts too (switching everybody off must not open the site)."""
        if not self.path.exists():
            return False
        try:
            return bool(self._query("SELECT 1 FROM users LIMIT 1"))
        except sqlite3.Error:
            return True  # a database we cannot read is not a reason to let everybody in

    # ------------------------------------------------------------------ accounts (the terminal commands)
    def list_users(self) -> list[dict]:
        rows = self._query(
            "SELECT u.*, (SELECT COUNT(*) FROM sessions s WHERE s.user_id = u.id AND s.expires > ?) AS sessions "
            "FROM users u ORDER BY u.role, u.name COLLATE NOCASE",
            (self.clock(),),
        )
        return [dict(r) for r in rows]

    def get(self, name: str) -> User | None:
        rows = self._query("SELECT * FROM users WHERE name = ?", (name.strip(),))
        return self._user(rows[0]) if rows else None

    def _need(self, name: str) -> User:
        user = self.get(name)
        if user is None:
            raise AuthError(f"There is no account named '{name.strip()}'. `uv run amts user list` shows them.")
        return user

    def _other_admins(self, user: User) -> int:
        return self._query(
            "SELECT COUNT(*) AS n FROM users WHERE role = 'admin' AND disabled = 0 AND id != ?", (user.id,)
        )[0]["n"]

    def add_user(self, name: str, password: str, role: str = "viewer") -> User:
        name = check_name(name)
        if role not in ROLES:
            raise AuthError("The role is admin or viewer.")
        check_password(name, password)
        if self.get(name) is not None:
            raise AuthError(f"There is already an account named '{name}'.")
        now = self.clock()
        self._write(
            "INSERT INTO users (name, role, pw_hash, created, pw_changed) VALUES (?, ?, ?, ?, ?)",
            (name, role, self._hasher.hash(password), now, now),
        )
        return self._need(name)

    def set_password(self, name: str, password: str) -> None:
        user = self._need(name)
        check_password(user.name, password)
        self._write(
            "UPDATE users SET pw_hash = ?, pw_changed = ? WHERE id = ?",
            (self._hasher.hash(password), self.clock(), user.id),
        )
        self.revoke_all(user.id)

    def set_role(self, name: str, role: str) -> None:
        user = self._need(name)
        if role not in ROLES:
            raise AuthError("The role is admin or viewer.")
        if user.is_admin and role != "admin" and not user.disabled and self._other_admins(user) == 0:
            raise AuthError("That is the only admin. Make another admin first, or nobody could use the collector.")
        self._write("UPDATE users SET role = ? WHERE id = ?", (role, user.id))

    def set_disabled(self, name: str, disabled: bool) -> None:
        user = self._need(name)
        if disabled and user.is_admin and not user.disabled and self._other_admins(user) == 0:
            raise AuthError("That is the only admin. Make another admin first.")
        self._write("UPDATE users SET disabled = ? WHERE id = ?", (int(disabled), user.id))
        if disabled:
            self.revoke_all(user.id)

    def remove(self, name: str) -> None:
        user = self._need(name)
        if user.is_admin and not user.disabled and self._other_admins(user) == 0:
            raise AuthError("That is the only admin. Make another admin first.")
        self._write("DELETE FROM sessions WHERE user_id = ?", (user.id,))
        self._write("DELETE FROM users WHERE id = ?", (user.id,))

    def revoke_all(self, user_id: int, *, keep: str | None = None) -> int:
        if keep:
            return self._write(
                "DELETE FROM sessions WHERE user_id = ? AND token_hash != ?", (user_id, hash_token(keep))
            )
        return self._write("DELETE FROM sessions WHERE user_id = ?", (user_id,))

    def revoke_by_name(self, name: str) -> int:
        return self.revoke_all(self._need(name).id)

    # ------------------------------------------------------------------ the login lock
    @staticmethod
    def _keys(name: str, ip: str) -> tuple[str, str, str]:
        n = name.strip().lower()[:64]
        return f"p:{n}|{ip}", f"n:{n}", f"i:{ip}"

    def _blocked_s(self, keys: tuple[str, ...]) -> float:
        now = self.clock()
        marks = ",".join("?" * len(keys))
        rows = self._query(f"SELECT until FROM blocks WHERE key IN ({marks}) AND until > ?", (*keys, now))
        return max((r["until"] - now for r in rows), default=0.0)

    def _count_fail(self, key: str, limit: int) -> None:
        if limit <= 0:
            return
        lim, now = self.limits, self.clock()
        span = lim.login_window_min * 60
        con = self._connect()
        try:
            with con:
                con.execute("DELETE FROM attempts WHERE at < ?", (now - max(span, 1.0),))
                con.execute("INSERT INTO attempts (key, at) VALUES (?, ?)", (key, now))
                n = con.execute(
                    "SELECT COUNT(*) FROM attempts WHERE key = ? AND at >= ?", (key, now - span)
                ).fetchone()[0]
                if n >= limit:
                    con.execute(
                        "INSERT OR REPLACE INTO blocks (key, until) VALUES (?, ?)",
                        (key, now + lim.login_block_min * 60),
                    )
                    con.execute("DELETE FROM attempts WHERE key = ?", (key,))
                con.execute("DELETE FROM blocks WHERE until < ?", (now - 3600,))
        finally:
            con.close()

    def unlock(self, name: str | None = None) -> int:
        """Clear the login lock: for one name (its pairs and the name) or for everybody."""
        if name is None:
            return self._write("DELETE FROM blocks") + self._write("DELETE FROM attempts")
        n = name.strip().lower()[:64]
        like = f"p:{n}|%"
        a = self._write("DELETE FROM blocks WHERE key = ? OR key LIKE ?", (f"n:{n}", like))
        b = self._write("DELETE FROM attempts WHERE key = ? OR key LIKE ?", (f"n:{n}", like))
        return a + b

    # ------------------------------------------------------------------ signing in
    def verify_login(self, name: str, password: str, ip: str) -> LoginResult:
        lim = self.limits
        pair, by_name, by_ip = self._keys(name, ip)
        wait = self._blocked_s((pair, by_name, by_ip))
        if wait > 0:
            return LoginResult(blocked_s=wait)
        rows = self._query("SELECT * FROM users WHERE name = ?", (name.strip()[:64],))
        row = rows[0] if rows else None
        good = False
        if row is not None and not row["disabled"] and len(password) <= MAX_PASSWORD:
            try:
                good = self._hasher.verify(row["pw_hash"], password)
            except (VerificationError, InvalidHashError):
                good = False
            if good and self._hasher.check_needs_rehash(row["pw_hash"]):
                self._write("UPDATE users SET pw_hash = ? WHERE id = ?", (self._hasher.hash(password), row["id"]))
        else:
            # same work for an unknown name, so the time taken does not tell which names exist
            if self._dummy is None:
                self._dummy = self._hasher.hash(secrets.token_urlsafe(16))
            try:
                self._hasher.verify(self._dummy, password[:MAX_PASSWORD])
            except (VerificationError, InvalidHashError):
                pass
        if good and row is not None:
            self._write("DELETE FROM attempts WHERE key = ?", (pair,))
            self._write("UPDATE users SET last_login = ? WHERE id = ?", (self.clock(), row["id"]))
            return LoginResult(user=self._user(row))
        self._count_fail(pair, lim.login_fails_pair)
        self._count_fail(by_name, lim.login_fails_name)
        self._count_fail(by_ip, lim.login_fails_ip)
        return LoginResult(blocked_s=self._blocked_s((pair, by_name, by_ip)))

    # ------------------------------------------------------------------ sessions
    def new_session(self, user: User, ip: str = "", agent: str = "") -> str:
        token = secrets.token_urlsafe(32)  # 256 random bits
        now = self.clock()
        con = self._connect()
        try:
            with con:
                con.execute("DELETE FROM sessions WHERE expires < ?", (now,))
                con.execute(
                    "INSERT INTO sessions (token_hash, user_id, created, last_seen, expires, ip, agent) VALUES (?,?,?,?,?,?,?)",
                    (hash_token(token), user.id, now, now, now + SESSION_S, ip[:64], agent[:200]),
                )
        finally:
            con.close()
        return token

    def session_user(self, token: str | None) -> User | None:
        if not token or len(token) > 200:
            return None
        now = self.clock()
        rows = self._query(
            "SELECT u.*, s.last_seen AS seen FROM sessions s JOIN users u ON u.id = s.user_id "
            "WHERE s.token_hash = ? AND s.expires > ? AND u.disabled = 0",
            (hash_token(token), now),
        )
        if not rows:
            return None
        if now - rows[0]["seen"] > TOUCH_S:
            self._write(
                "UPDATE sessions SET last_seen = ?, expires = ? WHERE token_hash = ?",
                (now, now + SESSION_S, hash_token(token)),
            )
        return self._user(rows[0])

    def end_session(self, token: str | None) -> None:
        if token:
            self._write("DELETE FROM sessions WHERE token_hash = ?", (hash_token(token),))

    def change_own_password(self, user: User, current: str, new: str, *, keep_token: str | None = None) -> None:
        """A signed-in person changes their own password. Their other devices are signed out."""
        rows = self._query("SELECT pw_hash FROM users WHERE id = ?", (user.id,))
        try:
            ok = bool(rows) and self._hasher.verify(rows[0]["pw_hash"], current[:MAX_PASSWORD])
        except (VerificationError, InvalidHashError):
            ok = False
        if not ok:
            raise AuthError("The current password is not right.")
        check_password(user.name, new)
        self._write(
            "UPDATE users SET pw_hash = ?, pw_changed = ? WHERE id = ?", (self._hasher.hash(new), self.clock(), user.id)
        )
        self.revoke_all(user.id, keep=keep_token)
