"""The gateway's main loops: Telegram updates in, hub messages out."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sqlite3
import time
from typing import Any

from ..hub import USER_PREFIX, BridgeError
from .api import TelegramApi, TelegramError, split_text
from .approvals import Approvals, Rows
from .links import Links
from .router import Router
from .store import Store

log = logging.getLogger("agent_bridge.telegram")

INFO = "ℹ "  # starts every bot message; agent text always starts with its [label] instead
MAX_AGE = 300.0  # older Telegram messages are dropped: a command must never run late
NO_REPLY_AFTER = 300.0
HOUSEKEEPING = 30.0
CONFLICT_GRACE = 60.0


class BotError(Exception):
    """A reason to stop the bot."""


class Bot:
    def __init__(self, store: Store, api: TelegramApi, *, hub: str, token: str | None, gateway_token: str) -> None:
        self.store = store
        self.api = api
        self.links = Links(hub, token=token, gateway_token=gateway_token, on_message=self.on_hub_message, on_fatal=self._on_fatal)
        self.router = Router(self)
        self.approvals = Approvals(self)
        self.waiting: dict[tuple[int, str, str], float] = {}  # sent, and no reply yet
        self.overflowed: set[int] = set()
        self.outbox_ready = asyncio.Event()
        self.fatal: asyncio.Future[int] | None = None

    def _on_fatal(self, code: int) -> None:
        log.error("the hub refused the gateway (code %s): check the tokens and that only one bot is running", code)
        if self.fatal is not None and not self.fatal.done():
            self.fatal.set_result(code)

    async def sync_links(self) -> None:
        await self.links.sync({(g["alias"], g["room"]) for g in self.store.grants()})

    def _note_failure(self, user_id: int, e: TelegramError) -> None:
        if e.code == 403:  # the user blocked the bot; they are reachable again once they write
            self.store.set_unreachable(user_id, True)
        log.warning("telegram send to %s failed: %s", user_id, e)

    async def say(self, user_id: int, text: str, buttons: Rows | None = None) -> None:
        """Send the bot's own message, optionally with buttons. It never goes to an agent."""
        keyboard = None
        if buttons:
            tokens = iter(self.store.add_card(user_id, [payload for row in buttons for _, payload in row]))
            keyboard = [[{"text": label, "callback_data": next(tokens)} for label, _ in row] for row in buttons]
        parts = split_text(text, INFO)
        try:
            for i, part in enumerate(parts):
                await self.api.send(user_id, part, keyboard if i == len(parts) - 1 else None)
        except TelegramError as e:
            self._note_failure(user_id, e)

    # -------------------------------------------------------------- inbound

    async def handle_update(self, update: dict[str, Any]) -> None:
        # Marked handled first: after a crash a command is lost, rather than delivered twice.
        self.store.offset = update["update_id"] + 1
        if callback := update.get("callback_query"):
            await self._handle_callback(callback)
        elif msg := update.get("message"):
            await self._handle_message(msg)

    async def _handle_message(self, msg: dict[str, Any]) -> None:
        who = msg.get("from")
        if msg.get("chat", {}).get("type") != "private" or who is None or who.get("is_bot"):
            return
        store = self.store
        if store.owner is None:
            await self.approvals.claim(msg)
            return
        user = store.user(who["id"])
        if user is None:
            await self.approvals.stranger(msg)
            return
        if user["status"] != "active":
            return
        if user["unreachable"]:
            store.set_unreachable(user["id"], False)
            self.outbox_ready.set()
        if time.time() - msg.get("date", 0) > MAX_AGE:
            await self.say(user["id"], "That message is too old, so it wasn't sent. Send it again if you still want it.")
            return
        if "text" not in msg:
            await self.say(user["id"], "Only text is supported. Nothing was sent.")
            return
        await self.router.handle(user, msg)

    async def _handle_callback(self, callback: dict[str, Any]) -> None:
        uid = callback["from"]["id"]
        store = self.store
        user = store.user(uid)
        active = user is not None and user["status"] == "active"
        payload = store.take_action(callback.get("data", ""), uid) if active else None
        with contextlib.suppress(TelegramError):
            await self.api.answer(callback["id"], "" if payload else "This button has expired.")
        if payload is None or user is None:
            return
        if msg := callback.get("message"):
            with contextlib.suppress(TelegramError):
                await self.api.clear_buttons(msg["chat"]["id"], msg["message_id"])
        try:
            if payload["a"] in ("use", "sessions"):
                await self.router.on_action(user, payload)
            elif uid == store.owner:
                await self.approvals.on_action(payload)
        except BridgeError as e:
            await self.say(uid, f"Not done: {e}")

    # ------------------------------------------------------------- outbound

    def _user_by_alias(self, alias: str) -> sqlite3.Row | None:
        return next((u for u in self.store.users("active") if u["alias"] == alias), None)

    async def on_hub_message(self, link: Any, frame: dict[str, Any]) -> None:
        """A message from the hub. Runs in the socket's read loop, so it must not call the hub."""
        sender = str(frame.get("from", ""))
        user = self._user_by_alias(link.alias)
        level = self.store.level(user["id"], link.room, sender) if user is not None else None
        if user is None or level is None or sender.startswith(("ext:", USER_PREFIX)):
            self.store.log("message_dropped", user["id"] if user else None, f"{sender}@{link.room}")
            return
        if level == "trusted" and not await self._sender_ok(link.room, sender, frame.get("sender_fp")):
            self.store.log("message_held_back", user["id"], f"{sender}@{link.room}")
            return
        self.waiting.pop((user["id"], link.room, sender), None)
        if self.store.enqueue(user["id"], link.room, sender, str(frame.get("content", "")), frame.get("id")):
            self.overflowed.add(user["id"])
        self.outbox_ready.set()

    async def _sender_ok(self, room: str, name: str, fingerprint: str | None) -> bool:
        pin = self.store.pin(room, name)
        if pin is None:
            if fingerprint:
                self.store.set_pin(room, name, fingerprint)
            return True
        if pin["paused"]:
            return False
        if pin["fingerprint"] != fingerprint:
            await self.name_changed(room, name, fingerprint or "")
            return False
        return True

    def _label(self, user_id: int, room: str, sender: str) -> str:
        rooms = {g["room"] for g in self.store.grants(user_id)}
        return f"[{sender}] " if len(rooms) <= 1 else f"[{sender}@{room}] "

    async def drain(self) -> float:
        """Send saved messages to Telegram. Returns how long to wait before retrying, or 0."""
        store = self.store
        for row in store.outbox():
            uid = row["chat_id"]
            user = store.user(uid)
            if user is None or user["unreachable"]:
                continue
            if store.level(uid, row["room"], row["sender"]) is None:  # revoked while it was queued
                store.outbox_done(row["id"])
                store.log("message_dropped", uid, f"{row['sender']}@{row['room']}")
                continue
            parts = split_text(row["content"], self._label(uid, row["room"], row["sender"]))
            try:
                for i in range(row["parts_done"], len(parts)):
                    tg_id = await self.api.send(uid, parts[i])
                    store.map_message(uid, tg_id, row["room"], row["sender"], row["hub_id"])
                    store.part_done(row["id"], i + 1)
                store.outbox_done(row["id"])
            except TelegramError as e:
                self._note_failure(uid, e)
                if e.retryable:
                    return max(e.retry_after, 1.0)
                if e.code != 403:  # can never succeed, so it must not block the queue
                    store.outbox_done(row["id"])
                    store.log("message_undeliverable", uid, f"{e.code}")
        for uid in self.overflowed:
            await self.say(uid, "Too many messages were waiting, so the oldest were dropped.")
        self.overflowed.clear()
        return 0

    # --------------------------------------------------------------- ID card

    async def name_changed(self, room: str, name: str, seen: str) -> None:
        """A different session may hold a granted name: stop trusted sends until the owner decides."""
        store = self.store
        pin = store.pin(room, name)
        if pin is None or (pin["paused"] and (pin["seen"] == seen or not seen)):
            return
        store.pause_pin(room, name, seen)
        store.log("name_changed", None, f"{name}@{room}")
        text = f"A different session may now hold {name}@{room}. Trusted messages to it are paused."
        owner = store.owner
        for g in store.grants():
            if g["room"] == room and g["agent"] == name and g["level"] == "trusted" and g["user_id"] != owner:
                await self.say(g["user_id"], text)
        if owner is not None:
            rows: Rows = [[("Resume", {"a": "resume", "room": room, "name": name, "fp": seen})]]
            await self.say(owner, f"{text} Tap Resume if you trust the new session.", rows)

    async def resume(self, room: str, name: str, fingerprint: str) -> None:
        store = self.store
        if fingerprint:
            store.set_pin(room, name, fingerprint)
        else:
            store.db.execute("DELETE FROM pins WHERE room = ? AND name = ?", (room, name))
        store.log("name_resumed", None, f"{name}@{room}")
        for g in store.grants():
            if g["room"] == room and g["agent"] == name and g["level"] == "trusted":
                await self.say(g["user_id"], f"{name}@{room} is resumed.")

    async def check_fingerprints(self) -> None:
        for g in self.store.grants():
            link = self.links.get(g["alias"], g["room"])
            if g["level"] != "trusted" or link is None or not link.connected.is_set():
                continue
            try:
                agents = (await link.call({"type": "list"}))["agents"]
            except BridgeError:
                continue
            current = next((a["fingerprint"] for a in agents if a["name"] == g["agent"]), None)
            if not current:
                continue
            pin = self.store.pin(g["room"], g["agent"])
            if pin is None:
                self.store.set_pin(g["room"], g["agent"], current)
            elif pin["fingerprint"] != current:
                await self.name_changed(g["room"], g["agent"], current)

    # ---------------------------------------------------------- housekeeping

    async def sweep(self) -> None:
        for row in self.store.take_expired():
            self.store.log("grant_expired", row["user_id"], f"{row['agent']}@{row['room']}")
            await self.say(row["user_id"], f"Your access to {row['agent']}@{row['room']} has expired.")
        await self.sync_links()
        self.store.prune()
        cutoff = time.time() - NO_REPLY_AFTER
        for key in [k for k, sent in self.waiting.items() if sent < cutoff]:
            del self.waiting[key]
            await self.say(key[0], f"No reply from {key[2]} yet. It may be busy, or not showing pushed messages.")

    async def _housekeeping(self) -> None:
        while True:
            await asyncio.sleep(HOUSEKEEPING)
            try:
                await self.sweep()
                await self.check_fingerprints()
            except Exception:
                log.exception("housekeeping failed")

    async def _outbox_loop(self) -> None:
        while True:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.outbox_ready.wait(), 5)
            self.outbox_ready.clear()
            try:
                if delay := await self.drain():
                    await asyncio.sleep(delay)
            except Exception:
                log.exception("sending to telegram failed")

    async def poll_once(self, conflict_since: float | None) -> float | None:
        """One getUpdates round. Returns when a 409 conflict started, or None if there is none."""
        try:
            updates = await self.api.get_updates(self.store.offset)
        except TelegramError as e:
            if e.code == 409:
                started = conflict_since or time.time()
                if time.time() - started > CONFLICT_GRACE:
                    raise BotError("another bot is polling with this token") from None
                await asyncio.sleep(2)
                return started
            if e.code in (401, 404):
                raise BotError("Telegram rejected the bot token") from None
            log.warning("telegram poll failed: %s", e)
            await asyncio.sleep(max(e.retry_after, 2))
            return None
        for update in updates:
            try:
                await self.handle_update(update)
            except Exception:
                log.exception("failed to handle a telegram update")
        return None

    async def _poll_loop(self) -> None:
        conflict: float | None = None
        while True:
            conflict = await self.poll_once(conflict)

    async def _get_me(self) -> dict[str, Any]:
        """Check the bot token. A network problem isn't a bad token, so it's retried."""
        delay = 2.0
        while True:
            try:
                return await self.api.call("getMe")
            except TelegramError as e:
                if not e.retryable:
                    raise BotError(f"Telegram rejected the bot token: {e}") from None
                log.warning("can't reach Telegram (%s); retrying in %ds", e, delay)
                await asyncio.sleep(max(delay, e.retry_after))
                delay = min(delay * 2, 60)

    async def run(self) -> None:
        me = await self._get_me()
        log.info("running as @%s", me.get("username"))
        self.fatal = asyncio.get_running_loop().create_future()
        await self.sync_links()
        tasks = [asyncio.create_task(c) for c in (self._poll_loop(), self._outbox_loop(), self._housekeeping())]
        try:
            await asyncio.wait([*tasks, self.fatal], return_when=asyncio.FIRST_COMPLETED)
            if self.fatal.done():
                raise BotError(f"the hub refused the gateway (code {self.fatal.result()})")
            for task in tasks:
                if task.done():
                    task.result()
        finally:
            for task in tasks:
                task.cancel()
            await self.links.close()
