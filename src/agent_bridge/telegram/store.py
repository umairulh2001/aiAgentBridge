"""The gateway's state in SQLite. The bot and the CLI share it, so a CLI change applies at once."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import time
from pathlib import Path
from typing import Any

from ..hub import RESERVED, BridgeError, slug, validate_name, validate_room

SCHEMA_VERSION = 1
CLAIM_TTL = 600.0
CLAIM_ATTEMPTS = 5
ACTION_TTL = 24 * 3600.0
MESSAGE_TTL = 30 * 24 * 3600.0
OUTBOX_MAX = 200
LEVELS = ("receive", "chat", "trusted")
ANY_AGENT = "*"

SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE users (
    id INTEGER PRIMARY KEY, alias TEXT UNIQUE, username TEXT, first_name TEXT,
    status TEXT NOT NULL, unreachable INTEGER NOT NULL DEFAULT 0, target_room TEXT, target_name TEXT
);
CREATE TABLE retired_aliases (alias TEXT PRIMARY KEY);
CREATE TABLE grants (
    id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, room TEXT NOT NULL, agent TEXT NOT NULL,
    level TEXT NOT NULL, expires REAL, UNIQUE (user_id, room, agent)
);
CREATE TABLE pins (
    room TEXT NOT NULL, name TEXT NOT NULL, fingerprint TEXT NOT NULL, seen TEXT,
    paused INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (room, name)
);
CREATE TABLE actions (token TEXT PRIMARY KEY, card TEXT NOT NULL, user_id INTEGER NOT NULL, payload TEXT NOT NULL, expires REAL NOT NULL);
CREATE TABLE messages (
    chat_id INTEGER NOT NULL, tg_id INTEGER NOT NULL, room TEXT NOT NULL, agent TEXT NOT NULL,
    hub_id TEXT, ts REAL NOT NULL, PRIMARY KEY (chat_id, tg_id)
);
CREATE TABLE outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL, room TEXT NOT NULL, sender TEXT NOT NULL,
    content TEXT NOT NULL, hub_id TEXT, parts_done INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE audit (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, event TEXT NOT NULL, user_id INTEGER, detail TEXT);
"""


class StoreError(Exception):
    """A user-facing problem: a bad grant, an unknown user, a database from a newer version."""


def _hash(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


class Store:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = sqlite3.connect(path, timeout=5, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise StoreError(f"{path} was written by a newer version (schema {version}); upgrade agent-bridge")
        if version == 0:
            self.db.executescript(SCHEMA)
            self.db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        os.chmod(path, 0o600)  # has no effect on Windows

    def close(self) -> None:
        self.db.close()

    def _get(self, key: str) -> str | None:
        row = self.db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def _set(self, key: str, value: str | None) -> None:
        if value is None:
            self.db.execute("DELETE FROM meta WHERE key = ?", (key,))
        else:
            self.db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, value))

    # ------------------------------------------------------------------ owner

    @property
    def owner(self) -> int | None:
        value = self._get("owner")
        return int(value) if value else None

    @property
    def offset(self) -> int:
        return int(self._get("offset") or 0)

    @offset.setter
    def offset(self, value: int) -> None:
        self._set("offset", str(value))

    def new_claim(self) -> str:
        code = secrets.token_hex(4)
        self._set("claim_hash", _hash(code))
        self._set("claim_expires", str(time.time() + CLAIM_TTL))
        self._set("claim_attempts", "0")
        return code

    def try_claim(self, code: str) -> bool:
        """Check a claim code. A wrong code counts as an attempt, and too many void the claim."""
        want = self._get("claim_hash")
        if want is None or time.time() > float(self._get("claim_expires") or 0):
            return False
        if hmac.compare_digest(_hash(code), want):
            self._set("claim_hash", None)
            return True
        attempts = int(self._get("claim_attempts") or 0) + 1
        self._set("claim_attempts", str(attempts))
        if attempts >= CLAIM_ATTEMPTS:
            self._set("claim_hash", None)
        return False

    def set_owner(self, user_id: int | None) -> None:
        self._set("owner", str(user_id) if user_id is not None else None)

    # ------------------------------------------------------------------ users

    def user(self, user_id: int) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()

    def users(self, status: str | None = None) -> list[sqlite3.Row]:
        if status:
            return self.db.execute("SELECT * FROM users WHERE status = ? ORDER BY id", (status,)).fetchall()
        return self.db.execute("SELECT * FROM users ORDER BY id").fetchall()

    def add_user(self, user_id: int, username: str | None, first_name: str | None, status: str) -> None:
        self.db.execute(
            "INSERT INTO users (id, username, first_name, status) VALUES (?, ?, ?, ?) "
            "ON CONFLICT (id) DO UPDATE SET username = excluded.username, first_name = excluded.first_name, status = excluded.status",
            (user_id, username, first_name, status),
        )

    def set_status(self, user_id: int, status: str) -> None:
        self.db.execute("UPDATE users SET status = ? WHERE id = ?", (status, user_id))

    def _alias_free(self, alias: str) -> bool:
        used = self.db.execute(
            "SELECT 1 FROM users WHERE alias = ? UNION SELECT 1 FROM retired_aliases WHERE alias = ?", (alias, alias)
        )
        return used.fetchone() is None

    def assign_alias(self, user_id: int) -> str:
        """Give a user a unique alias from their name, unless they have one."""
        row = self.user(user_id)
        if row is None:
            raise StoreError(f"unknown user {user_id}")
        if row["alias"]:
            return row["alias"]
        base = slug(row["username"] or row["first_name"] or "user")
        base = "user" if base == "agent" or base in RESERVED else base
        alias, n = base, 2
        while not self._alias_free(alias):
            alias, n = f"{base}-{n}", n + 1
        self.db.execute("UPDATE users SET alias = ? WHERE id = ?", (alias, user_id))
        return alias

    def rename_alias(self, user_id: int, alias: str) -> str:
        """Change an alias. The old one is retired, so nobody can inherit a session's trust in it."""
        row = self.user(user_id)
        if row is None:
            raise StoreError(f"unknown user {user_id}")
        try:
            alias = validate_name(alias.strip().lower())
        except BridgeError as e:
            raise StoreError(str(e)) from None
        if not self._alias_free(alias):
            raise StoreError(f"alias {alias!r} is taken or retired")
        if row["alias"]:
            self.db.execute("INSERT OR IGNORE INTO retired_aliases VALUES (?)", (row["alias"],))
        self.db.execute("UPDATE users SET alias = ? WHERE id = ?", (alias, user_id))
        return alias

    def set_target(self, user_id: int, room: str | None, name: str | None) -> None:
        self.db.execute("UPDATE users SET target_room = ?, target_name = ? WHERE id = ?", (room, name, user_id))

    def set_unreachable(self, user_id: int, value: bool) -> None:
        self.db.execute("UPDATE users SET unreachable = ? WHERE id = ?", (int(value), user_id))

    # ----------------------------------------------------------------- grants

    def add_grant(self, user_id: int, room: str, agent: str, level: str, hours: float | None = None) -> int:
        if self.user(user_id) is None:
            raise StoreError(f"unknown user {user_id}")
        if level not in LEVELS:
            raise StoreError(f"level must be one of {', '.join(LEVELS)}")
        if level == "trusted" and agent == ANY_AGENT:
            raise StoreError("a trusted grant must name a session, not '*'")
        try:
            room = validate_room(room)
            agent = agent if agent == ANY_AGENT else validate_name(agent.strip().lower())
        except BridgeError as e:
            raise StoreError(str(e)) from None
        expires = time.time() + hours * 3600 if hours else None
        cur = self.db.execute(
            "INSERT INTO grants (user_id, room, agent, level, expires) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT (user_id, room, agent) DO UPDATE SET level = excluded.level, expires = excluded.expires RETURNING id",
            (user_id, room, agent, level, expires),
        )
        return cur.fetchone()["id"]

    def grants(self, user_id: int | None = None) -> list[sqlite3.Row]:
        """Grants still in force."""
        sql = "SELECT g.*, u.alias FROM grants g JOIN users u ON u.id = g.user_id WHERE (g.expires IS NULL OR g.expires > ?) AND u.status = 'active'"
        args: list[Any] = [time.time()]
        if user_id is not None:
            sql += " AND g.user_id = ?"
            args.append(user_id)
        return self.db.execute(sql + " ORDER BY g.id", args).fetchall()

    def level(self, user_id: int, room: str, agent: str) -> str | None:
        """The user's level for a session: a grant naming it, otherwise a `*` grant in the room."""
        found = {g["agent"]: g["level"] for g in self.grants(user_id) if g["room"] == room}
        return found.get(agent) or found.get(ANY_AGENT)

    def revoke(self, grant_id: int) -> sqlite3.Row | None:
        row = self.db.execute("DELETE FROM grants WHERE id = ? RETURNING *", (grant_id,)).fetchone()
        if row is not None:
            self._clear_target_without_grant(row["user_id"])
        return row

    def revoke_all(self) -> int:
        n = self.db.execute("DELETE FROM grants").rowcount
        self.db.execute("UPDATE users SET target_room = NULL, target_name = NULL")
        return n

    def _clear_target_without_grant(self, user_id: int) -> None:
        row = self.user(user_id)
        if row and row["target_name"] and self.level(user_id, row["target_room"], row["target_name"]) is None:
            self.set_target(user_id, None, None)

    def take_expired(self) -> list[sqlite3.Row]:
        rows = self.db.execute("DELETE FROM grants WHERE expires IS NOT NULL AND expires <= ? RETURNING *", (time.time(),)).fetchall()
        for row in rows:
            self._clear_target_without_grant(row["user_id"])
        return rows

    # ------------------------------------------------------------------- pins

    def pin(self, room: str, name: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM pins WHERE room = ? AND name = ?", (room, name)).fetchone()

    def set_pin(self, room: str, name: str, fingerprint: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO pins (room, name, fingerprint) VALUES (?, ?, ?)", (room, name, fingerprint))

    def pause_pin(self, room: str, name: str, seen: str) -> None:
        self.db.execute("UPDATE pins SET paused = 1, seen = ? WHERE room = ? AND name = ?", (seen, room, name))

    # ---------------------------------------------------------------- buttons

    def add_card(self, user_id: int, payloads: list[dict[str, Any]]) -> list[str]:
        """Store the buttons of one message. Telegram's callback_data is too small for names and rooms."""
        card = secrets.token_hex(6)
        tokens = [secrets.token_urlsafe(9) for _ in payloads]
        expires = time.time() + ACTION_TTL
        self.db.executemany(
            "INSERT INTO actions VALUES (?, ?, ?, ?, ?)", [(t, card, user_id, json.dumps(p), expires) for t, p in zip(tokens, payloads)]
        )
        return tokens

    def take_action(self, token: str, user_id: int) -> dict[str, Any] | None:
        """A pressed button's payload. One press uses up every button on that message."""
        row = self.db.execute("SELECT * FROM actions WHERE token = ? AND user_id = ? AND expires > ?", (token, user_id, time.time())).fetchone()
        if row is None:
            return None
        self.db.execute("DELETE FROM actions WHERE card = ?", (row["card"],))
        return json.loads(row["payload"])

    # --------------------------------------------------------------- messages

    def map_message(self, chat_id: int, tg_id: int, room: str, agent: str, hub_id: str | None) -> None:
        self.db.execute("INSERT OR REPLACE INTO messages VALUES (?, ?, ?, ?, ?, ?)", (chat_id, tg_id, room, agent, hub_id, time.time()))

    def mapped(self, chat_id: int, tg_id: int) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM messages WHERE chat_id = ? AND tg_id = ?", (chat_id, tg_id)).fetchone()

    def prune(self) -> None:
        self.db.execute("DELETE FROM messages WHERE ts < ?", (time.time() - MESSAGE_TTL,))
        self.db.execute("DELETE FROM actions WHERE expires < ?", (time.time(),))

    # ----------------------------------------------------------------- outbox

    def enqueue(self, chat_id: int, room: str, sender: str, content: str, hub_id: str | None) -> bool:
        """Save a message for Telegram; returns True if the oldest one had to be dropped."""
        self.db.execute(
            "INSERT INTO outbox (chat_id, room, sender, content, hub_id) VALUES (?, ?, ?, ?, ?)", (chat_id, room, sender, content, hub_id)
        )
        count = self.db.execute("SELECT COUNT(*) FROM outbox WHERE chat_id = ?", (chat_id,)).fetchone()[0]
        if count <= OUTBOX_MAX:
            return False
        self.db.execute("DELETE FROM outbox WHERE id = (SELECT MIN(id) FROM outbox WHERE chat_id = ?)", (chat_id,))
        return True

    def outbox(self) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM outbox ORDER BY id").fetchall()

    def part_done(self, row_id: int, parts: int) -> None:
        self.db.execute("UPDATE outbox SET parts_done = ? WHERE id = ?", (parts, row_id))

    def outbox_done(self, row_id: int) -> None:
        self.db.execute("DELETE FROM outbox WHERE id = ?", (row_id,))

    # ------------------------------------------------------------------ audit

    def log(self, event: str, user_id: int | None = None, detail: str = "") -> None:
        """Record what happened. Never pass message text here."""
        self.db.execute("INSERT INTO audit (ts, event, user_id, detail) VALUES (?, ?, ?, ?)", (time.time(), event, user_id, detail))

    def audit(self, limit: int = 20) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM audit ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
