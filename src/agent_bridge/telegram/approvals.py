"""Who may use the bot: the owner's claim, access requests, and the grant picker."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

from ..hub import USER_PREFIX
from .router import PAGE
from .store import ANY_AGENT, LEVELS, StoreError

if TYPE_CHECKING:
    from .bot import Bot

PENDING_MAX = 20
EXPIRIES = (("7 days", 168), ("8 hours", 8), ("No expiry", None))

Rows = list[list[tuple[str, dict[str, Any]]]]


def _describe(row: Any) -> str:
    username = f"@{row['username']}" if row["username"] else "no username"
    return f"id {row['id']}, {username}, name {row['first_name'] or '-'}"


def _paged(items: list[tuple[str, dict[str, Any]]], page: int, nav: dict[str, Any]) -> Rows:
    rows: Rows = [[item] for item in items[page * PAGE : (page + 1) * PAGE]]
    buttons = []
    if page:
        buttons.append(("Back", {**nav, "page": page - 1}))
    if (page + 1) * PAGE < len(items):
        buttons.append(("More", {**nav, "page": page + 1}))
    if buttons:
        rows.append(buttons)
    return rows


class Approvals:
    def __init__(self, bot: Bot) -> None:
        self.bot = bot

    async def claim(self, msg: dict[str, Any]) -> None:
        """With no owner yet, the only thing the bot answers is a correct claim code."""
        text = msg.get("text", "")
        store = self.bot.store
        if not text.startswith("/claim ") or not store.try_claim(text.removeprefix("/claim ").strip()):
            return
        who = msg["from"]
        store.add_user(who["id"], who.get("username"), who.get("first_name"), "active")
        store.set_owner(who["id"])
        alias = store.assign_alias(who["id"])
        store.log("owner_claimed", who["id"])
        await self.bot.say(who["id"], f"You own this bot. Your alias: {alias}\nGrant yourself access:")
        await self._pick_room(who["id"])

    async def stranger(self, msg: dict[str, Any]) -> None:
        """A message from someone without access. Only /start does anything."""
        bot = self.bot
        who = msg["from"]
        if not msg.get("text", "").startswith("/start"):
            return
        if len(bot.store.users("pending")) >= PENDING_MAX:
            return
        bot.store.add_user(who["id"], who.get("username"), who.get("first_name"), "pending")
        bot.store.log("access_requested", who["id"])
        await bot.say(who["id"], "Your request was sent to the owner.")
        await self._card(who["id"])

    async def _card(self, user_id: int) -> None:
        owner = self.bot.store.owner
        row = self.bot.store.user(user_id)
        if owner is None or row is None:
            return
        rows: Rows = [[("Approve", {"a": "approve", "user": user_id}), ("Deny", {"a": "deny", "user": user_id})]]
        await self.bot.say(owner, f"Access request: {_describe(row)}", rows)

    # ------------------------------------------------------------- the picker

    async def _rooms(self) -> list[str]:
        agents = await self.bot.links.all_agents()
        return sorted({a["room"] for a in agents} | {"default"})

    async def _pick_room(self, user_id: int, page: int = 0) -> None:
        bot = self.bot
        owner = bot.store.owner
        assert owner is not None
        try:
            rooms = await self._rooms()
        except Exception as e:
            await bot.say(owner, f"Can't read rooms from the hub ({type(e).__name__}). Try /grant {user_id} later.")
            return
        items = [(room, {"a": "agents", "user": user_id, "room": room, "page": 0}) for room in rooms]
        await bot.say(owner, f"Room for user {user_id}:", _paged(items, page, {"a": "rooms", "user": user_id}))

    async def _pick_agent(self, user_id: int, room: str, page: int = 0) -> None:
        bot = self.bot
        owner = bot.store.owner
        assert owner is not None
        try:
            agents = await bot.links.all_agents()
        except Exception as e:
            await bot.say(owner, f"Can't read sessions from the hub ({type(e).__name__}). Try /grant {user_id} later.")
            return
        names = sorted(a["name"] for a in agents if a["room"] == room and not a["name"].startswith(USER_PREFIX))
        items = [(name, {"a": "level", "user": user_id, "room": room, "agent": name}) for name in [ANY_AGENT, *names]]
        await bot.say(owner, f"Session in {room}:", _paged(items, page, {"a": "agents", "user": user_id, "room": room}))

    async def _pick_level(self, payload: dict[str, Any]) -> None:
        owner = self.bot.store.owner
        assert owner is not None
        base = {k: payload[k] for k in ("user", "room", "agent")}
        levels = [lv for lv in LEVELS if not (lv == "trusted" and payload["agent"] == ANY_AGENT)]
        rows: Rows = [[(lv, {**base, "a": "expiry", "level": lv})] for lv in levels]
        await self.bot.say(owner, f"Level for {payload['agent']}@{payload['room']}:", rows)

    async def _pick_expiry(self, payload: dict[str, Any]) -> None:
        owner = self.bot.store.owner
        assert owner is not None
        base = {k: payload[k] for k in ("user", "room", "agent", "level")}
        rows: Rows = [[(label, {**base, "a": "grant", "hours": hours})] for label, hours in EXPIRIES]
        await self.bot.say(owner, "Expires after:", rows)

    async def _grant(self, payload: dict[str, Any]) -> None:
        bot = self.bot
        owner = bot.store.owner
        assert owner is not None
        user_id = payload["user"]
        try:
            bot.store.add_grant(user_id, payload["room"], payload["agent"], payload["level"], payload["hours"])
        except StoreError as e:
            await bot.say(owner, f"Not granted: {e}")
            return
        grant = f"{payload['agent']}@{payload['room']} ({payload['level']})"
        bot.store.log("grant_added", user_id, grant)
        await bot.sync_links()
        await bot.say(owner, f"Granted {grant} to user {user_id}.")
        if user_id != owner:
            await bot.say(user_id, f"You now have access to {grant}. /help shows how to use it.")

    async def on_action(self, payload: dict[str, Any]) -> None:
        """Handle an owner's button. The caller has already checked who pressed it."""
        bot = self.bot
        action = payload["a"]
        if action == "approve":
            user_id = payload["user"]
            row = bot.store.user(user_id)
            if row is None or row["status"] != "pending":
                return
            bot.store.set_status(user_id, "active")
            alias = bot.store.assign_alias(user_id)
            bot.store.log("access_approved", user_id, alias)
            await bot.say(user_id, f"Approved. Your alias: {alias}")
            await self._pick_room(user_id)
        elif action == "deny":
            bot.store.set_status(payload["user"], "denied")
            bot.store.log("access_denied", payload["user"])
        elif action == "rooms":
            await self._pick_room(payload["user"], payload["page"])
        elif action == "agents":
            await self._pick_agent(payload["user"], payload["room"], payload["page"])
        elif action == "level":
            await self._pick_level(payload)
        elif action == "expiry":
            await self._pick_expiry(payload)
        elif action == "grant":
            await self._grant(payload)
        elif action == "resume":
            await bot.resume(payload["room"], payload["name"], payload["fp"])

    # --------------------------------------------------------------- commands

    async def command(self, command: str, args: str) -> None:
        bot = self.bot
        store = bot.store
        owner = store.owner
        assert owner is not None
        if command == "pending":
            pending = store.users("pending")
            if not pending:
                await bot.say(owner, "No pending requests.")
            for row in pending:
                await self._card(row["id"])
        elif command == "grants":
            lines = [
                f"#{g['id']} {g['alias']}: {g['agent']}@{g['room']} {g['level']}"
                + (f", {max(0, int((g['expires'] - time.time()) / 3600))}h left" if g["expires"] else "")
                for g in store.grants()
            ]
            await bot.say(owner, "\n".join(lines) or "No grants.")
        elif command == "grant":
            row = store.user(int(args)) if args.isdigit() else None
            if row is None or row["status"] != "active":
                await bot.say(owner, "Usage: /grant <user id> for an approved user.")
            else:
                await self._pick_room(row["id"])
        elif command == "revoke":
            row = store.revoke(int(args)) if args.isdigit() else None
            if row is None:
                await bot.say(owner, "Usage: /revoke <grant id>, from /grants.")
                return
            store.log("grant_revoked", row["user_id"], f"{row['agent']}@{row['room']}")
            await bot.sync_links()
            await bot.say(owner, f"Revoked #{row['id']}.")
        elif command == "audit":
            lines = [
                f"{time.strftime('%m-%d %H:%M', time.gmtime(r['ts']))} {r['event']} {r['user_id'] or ''} {r['detail'] or ''}".rstrip()
                for r in store.audit()
            ]
            await bot.say(owner, "\n".join(lines) or "Nothing logged yet.")
