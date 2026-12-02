"""Starlette app: /mcp (Streamable HTTP), /webhook, /ws, /health."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import secrets
from collections.abc import AsyncIterator
from typing import Any

from mcp.server.streamable_http_manager import StreamableHTTPASGIApp, StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route, WebSocketRoute
from starlette.types import ASGIApp, Receive, Scope, Send
from starlette.websockets import WebSocket, WebSocketDisconnect

from .hub import (
    ALL_ROOMS,
    DEFAULT_ROOM,
    SOCKET,
    Binding,
    BridgeError,
    Hub,
    fingerprint_of,
    normalize_room,
    parse_trust_users,
)
from .mcp_server import Bridge

log = logging.getLogger("agent_bridge")

SESSION_IDLE_TIMEOUT = 24 * 3600.0

CLOSE_BAD_ALIAS = 4400
CLOSE_UNAUTHORIZED = 4401
CLOSE_REPLACED = 4409


def _room_filter(raw: str | None) -> str | None:
    """A listing's room filter: None (every room) when absent or "*"."""
    raw = (raw or "").strip().lower()
    return None if raw in ("", ALL_ROOMS) else raw


class TokenAuth:
    """Require `Authorization: Bearer <token>` (or `?token=` on WebSockets) on every route."""

    def __init__(self, app: ASGIApp, token: str | None) -> None:
        self.app = app
        self.token = token

    def _ok(self, scope: Scope) -> bool:
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        auth = headers.get("authorization", "")
        given = auth[7:] if auth.lower().startswith("bearer ") else ""
        if not given and scope["type"] == "websocket":
            from urllib.parse import parse_qs

            given = (parse_qs(scope.get("query_string", b"").decode()).get("token") or [""])[0]
        return hmac.compare_digest(given.encode(), self.token.encode())  # type: ignore[union-attr]

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if self.token and scope["type"] in ("http", "websocket") and not self._ok(scope):
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 4401})
            else:
                await JSONResponse({"error": "unauthorized"}, status_code=401)(scope, receive, send)
            return
        await self.app(scope, receive, send)


def create_app(
    hub: Hub | None = None,
    *,
    token: str | None = None,
    gateway_token: str | None = None,
    wait_default: float = 50.0,
    keepalive: float = 15.0,
    allowed_hosts: list[str] | None = None,
) -> Starlette:
    hub = hub or Hub()
    bridge = Bridge(hub, wait_default=wait_default, keepalive=keepalive)
    hosts = ["127.0.0.1", "127.0.0.1:*", "localhost", "localhost:*", *(allowed_hosts or [])]
    origins = [f"http://{h}" for h in hosts] + [f"https://{h}" for h in hosts]
    manager = StreamableHTTPSessionManager(
        app=bridge.server,
        security_settings=TransportSecuritySettings(
            enable_dns_rebinding_protection=True, allowed_hosts=hosts, allowed_origins=origins
        ),
        session_idle_timeout=SESSION_IDLE_TIMEOUT,
    )
    bridge.transport_for = manager._server_instances.get

    async def webhook(request: Request) -> JSONResponse:
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError
        except Exception:
            return JSONResponse({"error": "expected a JSON object"}, status_code=400)
        sender = "ext:" + str(body.get("from") or "webhook")[:32]
        room = str(body.get("room") or DEFAULT_ROOM)
        try:
            report = await hub.send(sender, str(body.get("to", "")), body.get("content", ""), body.get("reply_to"), room)
        except BridgeError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        return JSONResponse(report, status_code=404 if report["unknown"] else 200)

    async def health(request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok", "agents": hub.list(_room_filter(request.query_params.get("room")))})

    async def ws_endpoint(ws: WebSocket) -> None:
        tasks: set[asyncio.Future[None]] = set()  # keeps a pending kick() from being collected
        await ws.accept()
        name = ws.query_params.get("name")
        given = ws.headers.get("x-bridge-gateway")
        user = ws.query_params.get("user")
        if given is not None or user is not None:
            if not gateway_token or not hmac.compare_digest((given or "").encode(), gateway_token.encode()):
                await ws.close(CLOSE_UNAUTHORIZED)
                return
        binding: Binding | None = None
        if name or user:

            async def push(msg: dict[str, Any]) -> None:
                await ws.send_json({"type": "message", **msg})

            async def kick() -> None:
                with contextlib.suppress(Exception):
                    await ws.close(CLOSE_REPLACED)

            instance = ws.headers.get("x-agent-instance")
            binding = Binding(
                session_id=f"ws:{secrets.token_hex(4)}",
                client=ws.query_params.get("client", "websocket"),
                push_mode=SOCKET,
                requested=name or "",
                room=normalize_room(ws.query_params.get("room")),
                push=push,
                can_push=lambda: binding is not None and not binding.closed,
                trust_users=parse_trust_users(ws.query_params.get("trust_user")),
            )
            if instance:
                binding.fingerprint = fingerprint_of(instance)
            if user is not None:
                binding.on_evict = lambda: tasks.add(asyncio.ensure_future(kick()))
                try:
                    info = hub.register_user(binding, user)
                except BridgeError:
                    await ws.close(CLOSE_BAD_ALIAS)
                    return
            else:
                info = hub.register(binding)
            await ws.send_json({"type": "registered", **info})
            await hub.flush(binding)
        try:
            while True:
                rid = None
                try:
                    frame = json.loads(await ws.receive_text())
                    rid = frame.get("id")  # echoed on the reply so clients can correlate
                    kind = frame.get("type")
                    if binding is not None:
                        binding.touch()
                        hub.ensure_named(binding)
                        if binding.gateway and binding.name is None:  # never fall through to a producer
                            await ws.close(CLOSE_REPLACED)
                            return
                    # Agents always act in their own room; send-only producers pick one per frame.
                    producer_room = frame.get("room") or ws.query_params.get("room")
                    if kind == "send":
                        options: dict[str, Any] = {}
                        if binding is not None and binding.name:
                            sender, room = binding.name, binding.room
                            if binding.gateway:
                                expect = frame.get("expect")
                                options = {"trust": frame.get("trust") is True, "expect": expect if isinstance(expect, str) else None}
                        else:
                            sender = "ext:" + str(frame.get("from") or "ws")[:32]
                            room = str(producer_room or DEFAULT_ROOM)
                        report = await hub.send(sender, str(frame.get("to", "")), frame.get("content", ""), frame.get("reply_to"), room, **options)
                        reply: dict[str, Any] = {"type": "report", **report}
                    elif kind == "list":
                        if binding is not None:
                            reply = {"type": "agents", "you": binding.name, "room": binding.room, "agents": hub.list(binding.room)}
                        else:
                            reply = {"type": "agents", "you": None, "agents": hub.list(_room_filter(producer_room))}
                    elif kind == "whoami" and binding is not None:
                        reply = {
                            "type": "whoami",
                            "name": binding.name,
                            "room": binding.room,
                            "client": binding.client,
                            "trust_users": sorted(binding.trust_users),
                        }
                    elif kind == "register" and binding is not None:
                        reply = {"type": "registered", **hub.rename(binding, str(frame.get("name", "")))}
                    elif kind == "join" and binding is not None:
                        reply = {"type": "joined", **hub.join_room(binding, str(frame.get("room", "")))}
                    else:
                        reply = {"type": "error", "error": f"unknown frame type {kind!r}"}
                    if binding is not None and binding.note:
                        reply["notice"], binding.note = binding.note, None
                except (BridgeError, ValueError, AttributeError) as e:
                    reply = {"type": "error", "error": str(e)}
                if rid is not None:
                    reply["id"] = rid
                await ws.send_json(reply)
        except WebSocketDisconnect:
            pass
        finally:
            if binding is not None:
                hub.disconnect(binding)

    @contextlib.asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncIterator[None]:
        async with manager.run():
            flusher = asyncio.create_task(hub.run_flusher())
            try:
                yield
            finally:
                hub.shutdown()
                flusher.cancel()

    app = Starlette(
        routes=[
            Route("/mcp", StreamableHTTPASGIApp(manager), methods=["GET", "POST", "DELETE"]),
            Route("/webhook", webhook, methods=["POST"]),
            Route("/health", health, methods=["GET"]),
            WebSocketRoute("/ws", ws_endpoint),
        ],
        lifespan=lifespan,
    )
    app.state.hub = hub
    app.state.bridge = bridge
    app.add_middleware(TokenAuth, token=token)
    return app
