"""Works out which session a Telegram message is for, and sends it. It never guesses: when the
recipient isn't certain, nothing is sent and the user picks one."""

from __future__ import annotations

import sqlite3
import time
from collections import deque
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ..hub import TRUST_TTL, USER_PREFIX, BridgeError
from .store import ANY_AGENT

if TYPE_CHECKING:
    from .bot import Bot

RATE_LIMIT = 20  # messages per user per minute
PAGE = 8

HELP = """Plain text goes to your current session.
/sessions lists your sessions, /use <name> picks the current one.
@name text sends one message to that session. Use name@room if the name is in two rooms.
@all text sends to all your online sessions.
Reply to a session's message to answer that session.
Start with \\@ or \\/ to send a literal @ or /.
/status shows your alias and access."""

OWNER_HELP = """

Owner: /pending, /grants, /grant <user id>, /revoke <grant id>, /audit"""


@dataclass
class Parsed:
    kind: str  # plain, to, all, command, empty
    text: str = ""
    name: str = ""
    room: str | None = None
    command: str = ""
    args: str = ""


def parse(text: str) -> Parsed:
    text = text.strip()
    if text.startswith(("\\@", "\\/")):
        return Parsed("plain", text[1:])
    if text.startswith("/"):
        head, _, args = text.partition(" ")
        return Parsed("command", command=head[1:].split("@")[0].lower(), args=args.strip())
    if text.startswith("@"):
        head, _, body = text.partition(" ")
        body = body.strip()
        if not body:
            return Parsed("empty")
        token = head[1:].lower()
        if token == "all":
            return Parsed("all", body)
        name, _, room = token.partition("@")
        return Parsed("to", body, name=name, room=room or None)
    return Parsed("plain", text)


@dataclass
class Session:
    room: str
    name: str
    level: str
    online: bool
    fingerprint: str | None


class Router:
    def __init__(self, bot: Bot) -> None:
        self.bot = bot
        self.recent: dict[int, deque[float]] = {}

    def _allowed(self, user_id: int) -> bool:
        times = self.recent.setdefault(user_id, deque())
        now = time.time()
        while times and now - times[0] > 60:
            times.popleft()
        if len(times) >= RATE_LIMIT:
            return False
        times.append(now)
        return True

    # --------------------------------------------------------------- sessions

    async def _agents(self, alias: str, room: str) -> list[dict[str, Any]]:
        link = self.bot.links.get(alias, room)
        if link is None:
            await self.bot.sync_links()
            link = self.bot.links.get(alias, room)
        if link is None:
            return []
        return (await link.call({"type": "list"}))["agents"]

    async def sessions(self, user: sqlite3.Row) -> list[Session]:
        """What this user may reach. Other users are never included, even under a `*` grant."""
        store = self.bot.store
        grants = store.grants(user["id"])
        found: dict[tuple[str, str], Session] = {}
        for room in sorted({g["room"] for g in grants}):
            agents = {a["name"]: a for a in await self._agents(user["alias"], room) if not a["name"].startswith(USER_PREFIX)}
            named = {g["agent"] for g in grants if g["room"] == room and g["agent"] != ANY_AGENT}
            wildcard = any(g["room"] == room and g["agent"] == ANY_AGENT for g in grants)
            for name in sorted(named | (set(agents) if wildcard else set())):
                level = store.level(user["id"], room, name)
                a = agents.get(name, {})
                if level:
                    found[room, name] = Session(room, name, level, bool(a.get("online")), a.get("fingerprint"))
        return list(found.values())

    async def _show_sessions(self, user: sqlite3.Row, text: str, page: int = 0) -> None:
        sessions = await self.sessions(user)
        if not sessions:
            await self.bot.say(user["id"], f"{text}\nYou have no sessions yet.")
            return
        rows: list[list[tuple[str, dict[str, Any]]]] = []
        for s in sessions[page * PAGE : (page + 1) * PAGE]:
            mark = "●" if s.online else "○"
            current = " (current)" if (s.room, s.name) == (user["target_room"], user["target_name"]) else ""
            rows.append([(f"{mark} {s.name}@{s.room}{current}", {"a": "use", "room": s.room, "name": s.name})])
        nav = []
        if page:
            nav.append(("Back", {"a": "sessions", "page": page - 1}))
        if (page + 1) * PAGE < len(sessions):
            nav.append(("More", {"a": "sessions", "page": page + 1}))
        if nav:
            rows.append(nav)
        await self.bot.say(user["id"], text, rows)

    async def _resolve(self, user: sqlite3.Row, name: str, room: str | None) -> Session | None:
        matches = [s for s in await self.sessions(user) if s.name == name and room in (None, s.room)]
        if len(matches) == 1:
            return matches[0]
        problem = f"{name} is in more than one room. Nothing was sent." if matches else f"You have no session called {name}. Nothing was sent."
        await self._show_sessions(user, problem)
        return None

    # ----------------------------------------------------------------- sending

    async def _send(self, user: sqlite3.Row, s: Session, content: str, reply_to: str | None, may_trust: bool) -> str | None:
        """Send to one session. Returns a short status, or None if a problem was already reported."""
        bot = self.bot
        uid = user["id"]
        if s.level == "receive":
            return f"{s.name}: you can only receive from this session. Not sent."
        if not s.online:
            return f"{s.name} isn't connected. Not sent."
        trusted = s.level == "trusted"
        if trusted:
            pin = bot.store.pin(s.room, s.name)
            if pin is None and s.fingerprint:
                bot.store.set_pin(s.room, s.name, s.fingerprint)
            elif pin is not None and (pin["paused"] or pin["fingerprint"] != s.fingerprint):
                await bot.name_changed(s.room, s.name, s.fingerprint or "")
                return f"{s.name} is paused because a different session may hold that name. Not sent."
        frame: dict[str, Any] = {"type": "send", "to": s.name, "content": content}
        if reply_to:
            frame["reply_to"] = reply_to
        if trusted and may_trust:
            frame.update(trust=True, expect=s.fingerprint)
        link = bot.links.get(user["alias"], s.room)
        if link is None:
            return f"{s.name}: not connected to the hub. Not sent."
        report = await link.call(frame)
        if report.get("mismatch"):
            await bot.name_changed(s.room, s.name, "")
            return f"{s.name} is paused because a different session may hold that name. Not sent."
        if report.get("unknown"):
            return f"{s.name} isn't connected. Not sent."
        bot.waiting[uid, s.room, s.name] = time.time()
        note = ""
        if report.get("trust_refused"):
            note = " It hasn't opted in to trust you, so it counts as untrusted."
        if report.get("queued"):
            expiry = f" Trust ends after {int(TRUST_TTL // 60)} minutes." if frame.get("trust") else ""
            return f"{s.name}: waiting, session isn't listening yet.{expiry}{note}"
        return f"{s.name}: sent to its connection.{note}"

    async def _send_all(self, user: sqlite3.Row, content: str, may_trust: bool) -> None:
        targets = [s for s in await self.sessions(user) if s.online and s.level != "receive"]
        if not targets:
            await self.bot.say(user["id"], "None of your sessions are online. Nothing was sent.")
            return
        lines = [await self._send(user, s, content, None, may_trust) for s in targets]
        await self.bot.say(user["id"], "\n".join(line for line in lines if line))

    async def handle(self, user: sqlite3.Row, msg: dict[str, Any]) -> None:
        uid = user["id"]
        parsed = parse(msg["text"])
        try:
            if parsed.kind == "command":
                await self._command(user, parsed)
                return
            if parsed.kind == "empty":
                await self.bot.say(uid, "Nothing to send after the name.")
                return
            if not self._allowed(uid):
                await self.bot.say(uid, "Too many messages. Wait a minute. Nothing was sent.")
                return
            forwarded = "forward_origin" in msg  # someone else wrote it, so it's never trusted
            content = f"[forwarded] {parsed.text}" if forwarded else parsed.text
            if parsed.kind == "all":
                await self._send_all(user, content, not forwarded)
                return
            target, reply_to = await self._target(user, parsed, msg)
            if target is None:
                return
            status = await self._send(user, target, content, reply_to, not forwarded)
            if status:
                await self.bot.say(uid, status)
        except BridgeError as e:
            await self.bot.say(uid, f"Not sent: {e}")

    async def _target(self, user: sqlite3.Row, parsed: Parsed, msg: dict[str, Any]) -> tuple[Session | None, str | None]:
        if parsed.kind == "to":
            return await self._resolve(user, parsed.name, parsed.room), None
        if replied := msg.get("reply_to_message"):
            row = self.bot.store.mapped(user["id"], replied["message_id"])
            if row is None:
                await self._show_sessions(user, "That message has no session behind it. Nothing was sent.")
                return None, None
            return await self._resolve(user, row["agent"], row["room"]), row["hub_id"]
        if not user["target_name"]:
            await self._show_sessions(user, "Pick a session first. Nothing was sent.")
            return None, None
        session = await self._resolve(user, user["target_name"], user["target_room"])
        if session is not None and not session.online:
            await self._show_sessions(user, f"{session.name} isn't connected. Nothing was sent.")
            return None, None
        return session, None

    # ---------------------------------------------------------------- commands

    async def _use(self, user: sqlite3.Row, name: str, room: str) -> None:
        self.bot.store.set_target(user["id"], room, name)
        await self.bot.say(user["id"], f"Current session: {name}@{room}")

    async def _command(self, user: sqlite3.Row, parsed: Parsed) -> None:
        bot = self.bot
        uid = user["id"]
        is_owner = uid == bot.store.owner
        match parsed.command:
            case "start" | "help":
                await bot.say(uid, HELP + (OWNER_HELP if is_owner else ""))
            case "sessions":
                await self._show_sessions(user, "Your sessions:")
            case "use":
                name, _, room = parsed.args.lower().partition("@")
                if not name:
                    await self._show_sessions(user, "Pick a session:")
                elif (s := await self._resolve(user, name, room or None)) is not None:
                    await self._use(user, s.name, s.room)
            case "status":
                grants = "\n".join(f"{g['agent']}@{g['room']}: {g['level']}" for g in bot.store.grants(uid)) or "none"
                current = f"{user['target_name']}@{user['target_room']}" if user["target_name"] else "none"
                await bot.say(uid, f"Your alias: {user['alias']}\nCurrent session: {current}\nAccess:\n{grants}")
            case "pending" | "grants" | "grant" | "revoke" | "audit" if is_owner:
                await bot.approvals.command(parsed.command, parsed.args)
            case _:
                await bot.say(uid, "Unknown command. Nothing was sent. /help lists what you can do.")

    async def on_action(self, user: sqlite3.Row, payload: dict[str, Any]) -> None:
        if payload["a"] == "sessions":
            await self._show_sessions(user, "Your sessions:", payload["page"])
        elif self.bot.store.level(user["id"], payload["room"], payload["name"]) is not None:
            await self._use(user, payload["name"], payload["room"])
        else:
            await self.bot.say(user["id"], "You no longer have access to that session.")
