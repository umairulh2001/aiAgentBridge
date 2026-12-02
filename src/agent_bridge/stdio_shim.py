"""stdio adapter for clients that need channel push over stdio (Claude Code).

Claude Code speaks the stateless 2026-07-28 protocol to HTTP MCP servers, which has
no server-initiated channel, so `notifications/claude/channel` can't reach it over
HTTP. Claude Code launches this adapter as a stdio MCP server instead (like the
Telegram plugin). The adapter joins the hub as a WebSocket agent: the hub pushes
messages over the socket, and the adapter forwards them to Claude as channel
notifications (or keeps them for `wait_for_message` in wait mode). Tool calls are
proxied to the hub over the same socket.

    agent-bridge-stdio --name claude-main [--room default] [--hub ws://127.0.0.1:8765] [--token ...] [--push channel|wait]
                       [--trust-user alias,...]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import secrets
import sys
import time
from collections import deque
from typing import Any
from urllib.parse import urlencode

import anyio
import mcp.types as types
from mcp.server.context import CallNext, ServerRequestContext
from mcp.server.stdio import stdio_server
from mcp.shared.message import SessionMessage
from mcp_types import METHOD_NOT_FOUND, ErrorData, JSONRPCError, JSONRPCRequest

from .hub import CHANNEL, DEFAULT_ROOM, INBOX_MAX, TRUST_TTL, WAIT, BridgeError, parse_trust_users
from .hub_client import CALL_TIMEOUT, HubSocket
from .mcp_server import CHANNEL_METHOD, INSTRUCTIONS, MAX_WAIT, TOOLS, BridgeServer, _channel_params, _result

log = logging.getLogger("agent_bridge.stdio")

DRAIN_DELAY = 3.0  # seconds after `notifications/initialized` before pushing


class Shim(HubSocket):
    def __init__(
        self,
        hub: str,
        name: str,
        *,
        room: str = DEFAULT_ROOM,
        token: str | None = None,
        push: str = CHANNEL,
        client: str = "claude-code-stdio",
        trust_users: frozenset[str] = frozenset(),
    ) -> None:
        super().__init__(hub, token=token, call_timeout=CALL_TIMEOUT)
        self.requested = name
        self.room = room  # updated by join_room, so a reconnect rejoins the current room
        self.push_mode = push
        self.client = client
        self.trust_users = trust_users
        self.instance = secrets.token_hex(16)  # stays the same across reconnects, private to this process
        self.name: str | None = None
        self.conn: Any = None  # MCP Connection, set once the client initializes
        self.ready = False  # True once the client can take channel pushes
        self.inbox: deque[dict[str, Any]] = deque()
        self.changed = asyncio.Event()
        self.server = BridgeServer(
            "agent-bridge",
            version="0.1.0",
            instructions=INSTRUCTIONS,
            on_list_tools=self._list_tools,
            on_call_tool=self._call_tool,
        )
        self.server.middleware.append(self._middleware)

    # ------------------------------------------------------------- hub socket

    def _ws_url(self) -> str:
        q = {"name": self.name or self.requested, "room": self.room, "client": self.client}
        if self.token:
            q["token"] = self.token
        if self.trust_users:
            q["trust_user"] = ",".join(sorted(self.trust_users))
        return f"{self.hub}/ws?{urlencode(q)}"

    def _headers(self) -> dict[str, str]:
        return {"X-Agent-Instance": self.instance}

    def _registered(self, frame: dict[str, Any]) -> None:
        self.name = frame["name"]
        self.room = frame.get("room", self.room)
        self.connected.set()
        if frame.get("suffixed"):
            self.notice = f"name {self.requested!r} is held by a live session; you are registered as {self.name!r}"
        log.info("registered with hub as %s in room %s", self.name, self.room)

    async def _deliver(self, frame: dict[str, Any]) -> None:
        msg = {k: v for k, v in frame.items() if k != "type"}
        msg["_received"] = time.monotonic()
        if self.push_mode == CHANNEL and self.conn is not None and self.ready:
            # Claude doesn't advertise whether it surfaces channel pushes (it doesn't in `claude -p`,
            # or without the channels flag), so a pushed message is also kept for wait_for_message
            # rather than risk losing it. Duplicates share a message_id.
            await self.conn.notify(CHANNEL_METHOD, _channel_params(msg))
            msg["pushed"] = True
        if len(self.inbox) >= INBOX_MAX:
            self.inbox.popleft()
        self.inbox.append(msg)
        self.changed.set()

    def _current(self, msg: dict[str, Any]) -> dict[str, Any]:
        """A kept message as the client should see it now: trust doesn't outlast TRUST_TTL here either."""
        out = {k: v for k, v in msg.items() if k != "_received"}
        if time.monotonic() - msg["_received"] > TRUST_TTL:
            out.pop("trusted", None)
        return out

    # -------------------------------------------------------------- MCP side

    async def _middleware(self, ctx: ServerRequestContext[Any, Any], call_next: CallNext) -> Any:
        result = await call_next(ctx)
        if ctx.method == "initialize":
            self.conn = ctx.session._connection
            caps = (ctx.params or {}).get("capabilities")
            log.info("client initialized: %s capabilities=%s", (ctx.params or {}).get("clientInfo"), json.dumps(caps))
        elif ctx.method == "notifications/initialized":
            self._schedule_ready()
        return result

    def _schedule_ready(self) -> None:
        if self.push_mode == CHANNEL:
            # Claude Code drops channel notifications sent right after the handshake (seen live: a
            # backlog pushed 0.5s after initialize never showed up). Hold pushes until it has settled.
            asyncio.get_running_loop().call_later(DRAIN_DELAY, self._mark_ready)

    def _mark_ready(self) -> None:
        self.ready = True
        asyncio.ensure_future(self._drain())

    async def _drain(self) -> None:
        """Push messages that arrived before the client initialized (they stay in the inbox too)."""
        for msg in list(self.inbox):
            if self.conn is None:
                return
            if not msg.get("pushed"):
                await self.conn.notify(CHANNEL_METHOD, _channel_params(self._current(msg)))
                msg["pushed"] = True

    async def _list_tools(self, ctx: ServerRequestContext[Any, Any], params: Any) -> types.ListToolsResult:
        return types.ListToolsResult(tools=TOOLS)

    async def _call_tool(self, ctx: ServerRequestContext[Any, Any], params: types.CallToolRequestParams) -> types.CallToolResult:
        args = params.arguments or {}
        try:
            data = await self._dispatch(ctx, params.name, args)
            if self.notice:
                data["notice"], self.notice = self.notice, None
            return _result(data)
        except BridgeError as e:
            return _result({"error": str(e)}, error=True)

    async def _dispatch(self, ctx: ServerRequestContext[Any, Any], tool: str, args: dict[str, Any]) -> dict[str, Any]:
        if tool == "whoami":
            me = await self.call({"type": "whoami"})
            self.name = me["name"]
            self.room = me.get("room", self.room)
            return {
                "name": self.name,
                "room": self.room,
                "client": me.get("client"),
                "push_mode": self.push_mode,
                "push_ready": self.push_mode == CHANNEL and self.ready,
                "queued": len(self.inbox),
                "trust_users": me.get("trust_users", []),
                "via": "stdio adapter",
            }
        if tool == "register":
            r = await self.call({"type": "register", "name": str(args.get("name", ""))})
            self.name = r["name"]
            r.pop("type", None)
            return r
        if tool == "join_room":
            # Pushed messages count as unread too: Claude can silently drop a push.
            if self.inbox:
                raise BridgeError(
                    f"you have {len(self.inbox)} unread message(s) in room {self.room!r}; "
                    "read them with wait_for_message, then call join_room again"
                )
            r = await self.call({"type": "join", "room": str(args.get("room", ""))})
            self.name, self.room = r["name"], r["room"]
            r.pop("type", None)
            return r
        if tool == "list_agents":
            r = await self.call({"type": "list"})
            return {"you": r.get("you"), "room": r.get("room"), "agents": r["agents"]}
        if tool == "send_message":
            frame = {"type": "send", "to": str(args.get("to", "")), "content": args.get("content", "")}
            if args.get("reply_to"):
                frame["reply_to"] = args["reply_to"]
            r = await self.call(frame)
            r.pop("type", None)
            return r
        if tool == "wait_for_message":
            timeout = min(max(float(args.get("timeout_s", 50)), 0.0), MAX_WAIT)
            max_items = max(1, int(args.get("max", 20)))
            deadline = asyncio.get_running_loop().time() + timeout
            while not self.inbox:
                left = deadline - asyncio.get_running_loop().time()
                if left <= 0:
                    return {"messages": [], "remaining": 0, "timed_out": True}
                self.changed.clear()
                try:
                    await asyncio.wait_for(self.changed.wait(), min(left, 15))
                except TimeoutError:
                    await ctx.session.report_progress(timeout - left, timeout, "waiting for messages")
            out = [self._current(self.inbox.popleft()) for _ in range(min(max_items, len(self.inbox)))]
            return {"messages": out, "remaining": len(self.inbox)}
        raise BridgeError(f"unknown tool {tool!r}")

    async def run_mcp(self, read: Any, write: Any) -> None:
        """Serve MCP on a stream pair, forcing the `initialize` handshake.

        Newer Claude Code opens with a 2026-07-28 `server/discover` probe, and on a connection of
        that era it skips channel notifications altogether ("no unsolicited notification path"),
        even on a subscriptions/listen stream. Answering the probe with "method not found" makes
        the client fall back to `initialize`, where pushes are shown. The probe never reaches the
        SDK, which would otherwise lock the connection into the 2026-07-28 era.
        """
        send, recv = anyio.create_memory_object_stream[Any](0)

        async def relay() -> None:
            async with send:
                async for item in read:
                    msg = getattr(item, "message", None)
                    if isinstance(msg, JSONRPCRequest) and msg.method == "server/discover":
                        log.info("refused server/discover so the client uses the initialize handshake")
                        err = ErrorData(code=METHOD_NOT_FOUND, message="server/discover is not supported; use initialize")
                        await write.send(SessionMessage(JSONRPCError(jsonrpc="2.0", id=msg.id, error=err)))
                        continue
                    await send.send(item)

        async with anyio.create_task_group() as tg:
            tg.start_soon(relay)
            await self.server.run(recv, write, self.server.create_initialization_options())
            tg.cancel_scope.cancel()

    async def serve(self) -> None:
        async with stdio_server() as (read, write):
            sock = asyncio.create_task(self.run_socket())
            try:
                await self.run_mcp(read, write)
            finally:
                sock.cancel()

def main() -> None:
    p = argparse.ArgumentParser(prog="agent-bridge-stdio", description="stdio MCP adapter for the agent-bridge hub")
    p.add_argument("--name", default=os.environ.get("AGENT_NAME", ""), help="agent name to register (env AGENT_NAME)")
    p.add_argument("--room", default=os.environ.get("AGENT_ROOM", ""), help="room (group id) to join (env AGENT_ROOM)")
    p.add_argument("--hub", default=os.environ.get("BRIDGE_HUB", "ws://127.0.0.1:8765"), help="hub base URL (ws://...)")
    p.add_argument("--token", default=os.environ.get("BRIDGE_TOKEN"))
    p.add_argument("--push", choices=[CHANNEL, WAIT], default=os.environ.get("BRIDGE_PUSH", CHANNEL))
    p.add_argument(
        "--trust-user",
        default=os.environ.get("BRIDGE_TRUST_USER", ""),
        help="comma-separated user aliases this session accepts as its own user (env BRIDGE_TRUST_USER)",
    )
    p.add_argument("--log-level", default="info")
    p.add_argument("--log-file", default=os.environ.get("BRIDGE_LOG_FILE"), help="also append logs to this file")
    a = p.parse_args()
    # stdout is the MCP wire: logs go to stderr (and optionally a file) only.
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr)]
    if a.log_file:
        handlers.append(logging.FileHandler(a.log_file, encoding="utf-8"))
    logging.basicConfig(
        level=a.log_level.upper(), handlers=handlers, format="%(asctime)s agent-bridge-stdio %(levelname)s: %(message)s"
    )
    shim = Shim(
        a.hub, a.name or "claude", room=a.room or DEFAULT_ROOM, token=a.token, push=a.push, trust_users=parse_trust_users(a.trust_user)
    )
    anyio.run(shim.serve)


if __name__ == "__main__":
    main()
