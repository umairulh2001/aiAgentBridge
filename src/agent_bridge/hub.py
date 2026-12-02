"""Transport-agnostic relay core: rooms, named mailboxes, session bindings, routing.

A *room* is an isolated group: agents only see and reach agents in their own
room, and names are unique per room. A *mailbox* is a name in a room plus its
queued messages; it outlives connections so direct messages to an offline agent
are kept until it comes back. A *binding* is one live connection (an MCP
session, a WebSocket, ...) currently holding a mailbox's name. Transports create
bindings and hand the hub a push callable; the hub never imports MCP or Starlette.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import secrets
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,31}$")
RESERVED = {"*", "hub"}
USER_PREFIX = "user:"  # names only the hub can assign, to gateway connections
BROADCAST = "*"
ROOM_RE = re.compile(r"^[a-z0-9_.:-]{1,64}$")
DEFAULT_ROOM = "default"
ALL_ROOMS = "*"  # external senders only, together with to="*"

MAX_CONTENT = 64 * 1024
INBOX_MAX = 500
ACTIVE_WINDOW = 120.0  # a wait-mode holder that made a request this recently is "live"
PUSH_TIMEOUT = 2.0
OFFLINE_TTL = 24 * 3600.0
TRUST_TTL = 600.0  # a trusted message that is read later than this arrives untrusted

# Push modes
CHANNEL = "channel"  # MCP notifications/claude/channel
WAIT = "wait"  # agent long-polls wait_for_message
SOCKET = "socket"  # WebSocket frames

Pusher = Callable[[dict[str, Any]], Awaitable[None]]


class BridgeError(Exception):
    """A user-facing error (bad name, name taken, oversized message, ...)."""


def now() -> float:
    return time.time()


def slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9_.-]+", "-", text.lower()).strip("-._")
    return s[:27] or "agent"


def validate_name(name: str) -> str:
    if name in RESERVED or name.startswith("ext:") or not NAME_RE.match(name):
        raise BridgeError(
            f"invalid name {name!r}: use 1-32 chars of a-z 0-9 _ . - starting with a letter or digit "
            "(reserved: '*', 'hub', 'ext:*')"
        )
    return name


def validate_room(room: str) -> str:
    room = (room or "").strip().lower()
    if not ROOM_RE.match(room):
        raise BridgeError(f"invalid room {room!r}: use 1-64 chars of a-z 0-9 _ . : -")
    return room


def parse_trust_users(raw: str | None) -> frozenset[str]:
    """The aliases a session opted in to, from a comma-separated list. There is no wildcard."""
    aliases = {a.strip().lower() for a in (raw or "").split(",")}
    return frozenset(a for a in aliases if NAME_RE.match(a))


def fingerprint_of(instance: str) -> str:
    """A public id for a session's private instance id: it can be compared, but not copied."""
    return hashlib.sha256(instance.encode()).hexdigest()[:16]


def normalize_room(raw: str | None) -> str:
    """Connect-time room: never fails. Bad ids are slugged, a missing one means the default room."""
    try:
        return validate_room(raw or DEFAULT_ROOM)
    except BridgeError:
        return re.sub(r"[^a-z0-9_.:-]+", "-", (raw or "").strip().lower()).strip("-")[:64] or DEFAULT_ROOM


@dataclass(eq=False)
class Binding:
    """One live connection holding (at most) one mailbox name."""

    session_id: str
    client: str
    push_mode: str
    requested: str  # the name the connection originally asked for
    room: str = DEFAULT_ROOM
    push: Pusher | None = None
    can_push: Callable[[], bool] = lambda: False
    name: str | None = None
    closed: bool = False
    evicted_by: str | None = None  # set when another session took our name
    waiting: bool = False
    wait_alive: Callable[[], bool] = lambda: True  # is the pending wait's request still connected?
    last_seen: float = field(default_factory=now)
    note: str | None = None  # one-shot notice for the next tool result
    gateway: bool = False  # holds a hub-assigned `user:` name
    on_evict: Callable[[], None] | None = None  # called when another connection takes our name
    trust_users: frozenset[str] = frozenset()  # aliases this session accepts as its own user
    fingerprint: str = field(default_factory=lambda: secrets.token_hex(8))

    def touch(self) -> None:
        self.last_seen = now()

    def is_live(self) -> bool:
        if self.closed:
            return False
        if self.push_mode in (CHANNEL, SOCKET) and self.can_push():
            return True
        return (self.waiting and self.wait_alive()) or now() - self.last_seen < ACTIVE_WINDOW


@dataclass(eq=False)
class Mailbox:
    name: str
    room: str = DEFAULT_ROOM
    inbox: deque[dict[str, Any]] = field(default_factory=lambda: deque())
    binding: Binding | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    offline_since: float | None = None
    client: str = ""
    push_mode: str = WAIT
    fingerprint: str | None = None  # kept while offline, to spot a different session taking the name

    def enqueue(self, msg: dict[str, Any]) -> bool:
        """Queue a message; returns True if the oldest one had to be dropped."""
        dropped = len(self.inbox) >= INBOX_MAX
        if dropped:
            self.inbox.popleft()
        self.inbox.append(msg)
        self.changed.set()
        return dropped


def _outgoing(b: Binding, msg: dict[str, Any]) -> dict[str, Any]:
    """The message as `b` receives it. Trust is decided here, when it leaves the hub, so a message
    that waited too long or went to a different session arrives untrusted."""
    out = {k: v for k, v in msg.items() if not k.startswith("_")}
    sender = msg["from"]
    if (
        msg.get("_trust_until", 0) > now()
        and sender.removeprefix(USER_PREFIX) in b.trust_users
        and sender.startswith(USER_PREFIX)
        and msg.get("_expect") == b.fingerprint
    ):
        out["trusted"] = True
    if b.gateway and msg.get("_sender_fp"):
        out["sender_fp"] = msg["_sender_fp"]
    return out


class Hub:
    def __init__(self) -> None:
        self.rooms: dict[str, dict[str, Mailbox]] = {}
        self.closing = False

    # ---------------------------------------------------------------- registry

    def mailbox(self, name: str, room: str = DEFAULT_ROOM) -> Mailbox | None:
        return self.rooms.get(room, {}).get(name)

    def _all(self) -> list[Mailbox]:
        return [mb for box in self.rooms.values() for mb in box.values()]

    def _own(self, binding: Binding) -> Mailbox | None:
        """The mailbox `binding` currently holds, if any."""
        mb = self.mailbox(binding.name or "", binding.room)
        return mb if mb is not None and mb.binding is binding else None

    def _holder_live(self, mb: Mailbox) -> bool:
        return mb.binding is not None and mb.binding.is_live()

    def _free(self, name: str, me: Binding) -> bool:
        mb = self.mailbox(name, me.room)
        return mb is None or mb.binding is me or not self._holder_live(mb)

    def _pick_name(self, base: str, me: Binding) -> str:
        if self._free(base, me):
            return base
        stem = base[:28]
        n = 2
        while not self._free(f"{stem}-{n}", me):
            n += 1
        return f"{stem}-{n}"

    def _attach(self, binding: Binding, name: str) -> dict[str, Any]:
        """Bind `binding` to mailbox `name` in its room, evicting a stale holder if any."""
        took_over = False
        box = self.rooms.setdefault(binding.room, {})
        mb = box.get(name)
        if mb is None:
            mb = box[name] = Mailbox(name, binding.room)
        elif mb.binding is not None and mb.binding is not binding:
            old = mb.binding
            old.evicted_by = binding.session_id
            old.name = None
            took_over = True
            mb.changed.set()  # release a stale waiter so it can't eat our messages
            if old.on_evict is not None:
                old.on_evict()
        elif mb.binding is None and mb.offline_since is not None:
            took_over = True
        mb.binding = binding
        mb.offline_since = None
        mb.client = binding.client
        mb.push_mode = binding.push_mode
        mb.fingerprint = binding.fingerprint
        binding.name = name
        binding.evicted_by = None
        return {"name": name, "room": binding.room, "took_over": took_over, "queued": len(mb.inbox)}

    def _claim(self, binding: Binding, base: str) -> dict[str, Any]:
        """Attach `binding` to `base` in its room, or to `base-N` if a live session holds `base`."""
        name = self._pick_name(base, binding)
        info = self._attach(binding, name)
        info["suffixed"] = name != base
        if info["suffixed"]:
            binding.note = f"name {base!r} is held by a live session; you are registered as {name!r}"
        return info

    def _detach(self, binding: Binding) -> deque[dict[str, Any]]:
        """Drop the mailbox `binding` holds (its name becomes unknown, no aliasing); returns its inbox."""
        mb = self._own(binding)
        if mb is None:
            return deque()
        del self.rooms[mb.room][mb.name]
        mb.changed.set()
        return mb.inbox

    def register(self, binding: Binding, requested: str | None = None) -> dict[str, Any]:
        """Register a new binding in `binding.room`. Live-name clashes get a numeric suffix."""
        self._sweep()
        base = (requested or binding.requested or "").strip().lower()
        if base:
            try:
                validate_name(base)
            except BridgeError:
                base = slug(base)
                if base in RESERVED:
                    base = f"{base}-agent"
        if not base:
            base = f"{slug(binding.client)}-{secrets.token_hex(2)}"
        binding.requested = base
        return self._claim(binding, base)

    def register_user(self, binding: Binding, alias: str) -> dict[str, Any]:
        """Bind a gateway connection to `user:<alias>`, replacing any older connection for it."""
        self._sweep()
        name = USER_PREFIX + validate_name(alias.strip().lower())
        binding.gateway = True
        binding.requested = name
        return {**self._attach(binding, name), "suffixed": False}

    def rename(self, binding: Binding, new: str) -> dict[str, Any]:
        if binding.gateway:
            raise BridgeError("a gateway connection can't change its name")
        new = validate_name(new.strip().lower())
        if binding.name == new:
            mb = self._own(binding)
            return {"name": new, "room": binding.room, "took_over": False, "queued": len(mb.inbox) if mb else 0}
        if not self._free(new, binding):
            raise BridgeError(f"name {new!r} is held by a live session; pick another (see list_agents)")
        carried = self._detach(binding)
        info = self._attach(binding, new)
        mb = self.rooms[binding.room][new]
        for m in carried:
            mb.enqueue(m)
        binding.requested = new
        info["queued"] = len(mb.inbox)
        return info

    def join_room(self, binding: Binding, room: str) -> dict[str, Any]:
        """Move `binding` to another room. Refused while it has unread messages, so an old-room
        sender can't be confused with a same-named agent in the new room."""
        if binding.gateway:
            raise BridgeError("a gateway connection can't change rooms")
        room = validate_room(room)
        mb = self._own(binding)
        if room == binding.room:
            queued = len(mb.inbox) if mb else 0
            return {"name": binding.name, "room": room, "took_over": False, "queued": queued, "suffixed": False}
        if mb is not None and mb.inbox:
            raise BridgeError(
                f"you have {len(mb.inbox)} unread message(s) in room {binding.room!r}; "
                "read them with wait_for_message, then call join_room again"
            )
        self._sweep()
        self._detach(binding)
        binding.room = room
        return self._claim(binding, binding.requested or binding.name or slug(binding.client))

    def ensure_named(self, binding: Binding) -> None:
        """Re-register a binding whose name was taken over by a newer session."""
        if binding.name is None and not binding.closed and not binding.gateway:
            old = binding.requested
            info = self.register(binding)
            binding.note = (
                f"your name {old!r} was taken over by a newer session; you are now {info['name']!r}"
            )

    def disconnect(self, binding: Binding) -> None:
        binding.closed = True
        if (mb := self._own(binding)) is not None:
            mb.binding = None
            mb.offline_since = now()
            mb.changed.set()

    def _sweep(self) -> None:
        cutoff = now() - OFFLINE_TTL
        for mb in [mb for mb in self._all() if mb.offline_since and mb.offline_since < cutoff]:
            del self.rooms[mb.room][mb.name]
        for room in [r for r, box in self.rooms.items() if not box]:
            del self.rooms[room]

    def list(self, room: str | None = None) -> list[dict[str, Any]]:
        """Agents in `room`, or in every room when it is None."""
        self._sweep()
        mbs = self._all() if room is None else list(self.rooms.get(room, {}).values())
        return [
            {
                "name": mb.name,
                "room": mb.room,
                "client": mb.client,
                "online": mb.binding is not None,
                "push_mode": mb.push_mode,
                "queued": len(mb.inbox),
                "fingerprint": mb.fingerprint,
            }
            for mb in sorted(mbs, key=lambda m: (m.room, m.name))
        ]

    # ----------------------------------------------------------------- routing

    async def send(
        self,
        sender: str,
        to: str,
        content: str,
        reply_to: str | None = None,
        room: str = DEFAULT_ROOM,
        *,
        trust: bool = False,
        expect: str | None = None,
    ) -> dict[str, Any]:
        """Route a message within `room`. Only external (`ext:`) senders may use room "*" with to "*".

        `trust` and `expect` are for gateway senders: `expect` is the fingerprint the recipient must
        have, and a different one refuses the message.
        """
        if not isinstance(content, str) or not content:
            raise BridgeError("content must be a non-empty string")
        if len(content.encode()) > MAX_CONTENT:
            raise BridgeError(f"content exceeds {MAX_CONTENT} bytes")
        to = (to or "").strip().lower()
        everywhere = room == ALL_ROOMS
        if everywhere and not (sender.startswith("ext:") and to == BROADCAST):
            raise BridgeError('room "*" is only for external broadcasts (to "*")')
        if sender.startswith(USER_PREFIX) and to == BROADCAST:
            raise BridgeError("a gateway connection can't broadcast")
        room = room if everywhere else validate_room(room)
        box = self.rooms.get(room, {})
        if to == sender:
            raise BridgeError("cannot send a message to yourself")
        msg = {
            "id": uuid.uuid4().hex[:12],
            "from": sender,
            "to": to,
            "content": content,
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "reply_to": reply_to,
            "room": room,
        }
        if trust:
            msg["_trust_until"] = now() + TRUST_TTL
            msg["_expect"] = expect
        if (me := box.get(sender)) is not None and me.fingerprint:
            msg["_sender_fp"] = me.fingerprint
        report: dict[str, Any] = {"message_id": msg["id"], "pushed": [], "queued": [], "dropped_oldest": [], "unknown": []}
        if to == BROADCAST:
            pool = self._all() if everywhere else box.values()
            targets = [mb for mb in pool if mb.binding is not None and mb.name != sender]
        elif to in box:
            if expect is not None and box[to].fingerprint != expect:
                report["mismatch"] = [to]
                return report
            targets = [box[to]]
            b = box[to].binding
            if trust and b is not None and sender.removeprefix(USER_PREFIX) not in b.trust_users:
                report["trust_refused"] = [to]
        else:
            report["unknown"].append(to)
            report["hint"] = "unknown agent; call list_agents to see registered names"
            # Only outside callers may learn about other rooms; agents stay isolated.
            if sender.startswith("ext:") and (elsewhere := sorted(r for r, b in self.rooms.items() if to in b)):
                report["hint"] = f"no {to!r} in room {room!r}; it is in room(s) {', '.join(elsewhere)}: pass 'room'"
            return report

        results = await asyncio.gather(
            *(self._deliver(mb, {**msg, "room": mb.room} if everywhere else msg) for mb in targets)
        )
        for mb, (outcome, dropped) in zip(targets, results):
            label = f"{mb.name}@{mb.room}" if everywhere else mb.name
            report[outcome].append(label)
            if dropped:
                report["dropped_oldest"].append(label)
        return report

    async def _push(self, b: Binding, msg: dict[str, Any]) -> bool:
        if b.push is None or b.closed or not b.can_push():
            return False
        try:
            await asyncio.wait_for(b.push(_outgoing(b, msg)), PUSH_TIMEOUT)
            return True
        except Exception:
            return False

    async def _deliver(self, mb: Mailbox, msg: dict[str, Any]) -> tuple[str, bool]:
        async with mb.lock:
            b = mb.binding
            if b is not None and b.push_mode in (CHANNEL, SOCKET):
                await self._flush_locked(mb)
                if not mb.inbox and await self._push(b, msg):
                    return "pushed", False
            return "queued", mb.enqueue(msg)

    async def _flush_locked(self, mb: Mailbox) -> int:
        b = mb.binding
        n = 0
        while b is not None and mb.inbox and await self._push(b, mb.inbox[0]):
            mb.inbox.popleft()
            n += 1
        return n

    async def flush(self, binding: Binding) -> int:
        """Push any backlog to a push-capable binding, in order."""
        mb = self._own(binding)
        if mb is None or binding.push_mode == WAIT or not mb.inbox:
            return 0
        async with mb.lock:
            return await self._flush_locked(mb)

    async def wait(
        self,
        binding: Binding,
        timeout: float,
        max_items: int = 20,
        on_tick: Callable[[float], Awaitable[None]] | None = None,
        tick: float = 15.0,
        alive: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        """Block until messages arrive for `binding` (or timeout). Never loses a message on cancel.

        `alive` reports whether the caller is still connected; it is checked about once a second
        so a client that vanished mid-wait doesn't keep the name "live" until the timeout.
        """
        if binding.waiting and binding.wait_alive():
            raise BridgeError("another wait_for_message is already pending for this session")
        alive = alive or (lambda: True)
        binding.waiting = True
        binding.wait_alive = alive  # also supersedes a wait whose caller has vanished
        start = now()
        deadline = start + max(0.0, timeout)
        next_tick = start + tick
        try:
            while True:
                if self.closing:
                    raise BridgeError("hub is shutting down")
                if binding.wait_alive is not alive or not alive():
                    # Superseded or caller gone: don't pop anything into a dead response.
                    return {"messages": [], "remaining": 0, "disconnected": True}
                if binding.name is None or binding.closed:
                    return {"evicted": True, "messages": [], "remaining": 0}
                mb = self._own(binding)  # re-resolved each pass: follows rename and join_room
                if mb is None:
                    return {"evicted": True, "messages": [], "remaining": 0}
                if mb.inbox:
                    async with mb.lock:
                        out = [_outgoing(binding, mb.inbox.popleft()) for _ in range(min(max_items, len(mb.inbox)))]
                        return {"messages": out, "remaining": len(mb.inbox)}
                t = now()
                if t >= deadline:
                    return {"messages": [], "remaining": 0, "timed_out": True}
                if on_tick is not None and t >= next_tick:
                    next_tick = t + tick
                    await on_tick(t - start)
                mb.changed.clear()
                try:
                    await asyncio.wait_for(mb.changed.wait(), min(deadline - t, next_tick - t, 1.0))
                except TimeoutError:
                    pass
        finally:
            if binding.wait_alive is alive:
                binding.waiting = False
            binding.touch()

    async def run_flusher(self, interval: float = 1.0) -> None:
        """Deliver backlogs to push-capable agents whose stream (re)appeared, e.g. after a reconnect."""
        while not self.closing:
            await asyncio.sleep(interval)
            for mb in self._all():
                b = mb.binding
                if mb.inbox and b is not None and b.push_mode != WAIT and not mb.lock.locked() and b.can_push():
                    await self.flush(b)

    def shutdown(self) -> None:
        self.closing = True
        for mb in self._all():
            mb.changed.set()
