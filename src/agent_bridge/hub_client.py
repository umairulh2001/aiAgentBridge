"""A WebSocket link to the hub, shared by the stdio adapter and the Telegram gateway.

Keeps one connection open with reconnect backoff, and correlates request frames with their replies.
Subclasses supply the URL and handle incoming messages. Logs only: the stdio adapter's stdout carries
MCP messages.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
from typing import Any

import websockets
from websockets.exceptions import ConnectionClosed, InvalidStatus

from .hub import BridgeError

log = logging.getLogger("agent_bridge.client")

CALL_TIMEOUT = 15.0


class HubSocket:
    def __init__(self, hub: str, *, token: str | None = None, call_timeout: float = CALL_TIMEOUT) -> None:
        self.hub = hub.rstrip("/")
        self.token = token
        self.call_timeout = call_timeout
        self.ws: Any = None
        self.connected = asyncio.Event()
        self.pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self.ids = itertools.count(1)
        self.notice: str | None = None

    # ---------------------------------------------------------- for subclasses

    def _ws_url(self) -> str:
        """Built on every attempt, so a reconnect uses the current name and room."""
        raise NotImplementedError

    def _headers(self) -> dict[str, str]:
        return {}

    async def _deliver(self, frame: dict[str, Any]) -> None:
        raise NotImplementedError

    def _registered(self, frame: dict[str, Any]) -> None:
        raise NotImplementedError

    def _should_stop(self, code: int | None) -> bool:
        """Whether to give up after a rejection: an HTTP status from the handshake, or a close code."""
        return False

    # ------------------------------------------------------------- connection

    async def run_socket(self) -> None:
        """Keep a WebSocket to the hub open, reconnecting with backoff."""
        delay = 0.5
        while True:
            code: int | None = None
            try:
                async with websockets.connect(self._ws_url(), max_size=2**20, additional_headers=self._headers()) as ws:
                    self.ws = ws
                    delay = 0.5
                    async for raw in ws:
                        await self._on_frame(json.loads(raw))
            except asyncio.CancelledError:
                raise
            except InvalidStatus as e:  # refused during the handshake, e.g. by TokenAuth
                code = e.response.status_code
                log.warning("hub connection failed: %s", e)
            except ConnectionClosed as e:
                code = e.rcvd.code if e.rcvd else None
                log.warning("hub connection failed: %s", e)
            except Exception as e:  # connection refused, dropped, ...
                log.warning("hub connection failed: %s", e)
            finally:
                self.ws = None
                self.connected.clear()
                for fut in self.pending.values():
                    if not fut.done():
                        fut.set_exception(BridgeError("lost connection to the hub"))
                self.pending.clear()
            if self._should_stop(code):
                return
            await asyncio.sleep(delay)
            delay = min(delay * 2, 10)

    async def _on_frame(self, frame: dict[str, Any]) -> None:
        kind = frame.get("type")
        if kind == "message":
            await self._deliver(frame)
        elif "id" in frame and (fut := self.pending.pop(frame["id"], None)) and not fut.done():
            fut.set_result(frame)
        elif kind == "registered":  # unsolicited: our registration on connect
            self._registered(frame)

    async def call(self, frame: dict[str, Any]) -> dict[str, Any]:
        try:
            await asyncio.wait_for(self.connected.wait(), self.call_timeout)
        except TimeoutError:
            raise BridgeError(f"cannot reach the agent-bridge hub at {self.hub}; is it running?") from None
        rid = next(self.ids)
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self.pending[rid] = fut
        await self.ws.send(json.dumps({**frame, "id": rid}))
        reply = await asyncio.wait_for(fut, self.call_timeout)
        reply.pop("id", None)
        if reply.get("type") == "error":
            raise BridgeError(reply.get("error", "hub error"))
        if note := reply.pop("notice", None):
            self.notice = note
        return reply
