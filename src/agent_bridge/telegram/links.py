"""The gateway's connections to the hub: one per user per room, because a connection's sends always
use its own room, and moving it would make late replies from the old room come back unknown."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlencode

import httpx

from ..hub_client import HubSocket

CALL_TIMEOUT = 5.0
FATAL = {401, 403, 4400, 4401, 4409}  # a bad credential or alias, or another bot took over

OnMessage = Callable[["UserLink", dict[str, Any]], Awaitable[None]]
OnFatal = Callable[[int], None]


class UserLink(HubSocket):
    def __init__(self, hub: str, alias: str, room: str, *, token: str | None, gateway_token: str, on_message: OnMessage, on_fatal: OnFatal) -> None:
        super().__init__(hub, token=token, call_timeout=CALL_TIMEOUT)
        self.alias = alias
        self.room = room
        self.gateway_token = gateway_token
        self.on_message = on_message
        self.on_fatal = on_fatal

    def _ws_url(self) -> str:
        return f"{self.hub}/ws?{urlencode({'user': self.alias, 'room': self.room, 'client': 'telegram'})}"

    def _headers(self) -> dict[str, str]:
        headers = {"X-Bridge-Gateway": self.gateway_token}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    async def _deliver(self, frame: dict[str, Any]) -> None:
        await self.on_message(self, frame)

    def _registered(self, frame: dict[str, Any]) -> None:
        self.connected.set()

    def _should_stop(self, code: int | None) -> bool:
        if code in FATAL:
            self.on_fatal(code)
            return True
        return False


class Links:
    def __init__(self, hub: str, *, token: str | None, gateway_token: str, on_message: OnMessage, on_fatal: OnFatal) -> None:
        self.hub = hub.rstrip("/")
        self.token = token
        self.gateway_token = gateway_token
        self.on_message = on_message
        self.on_fatal = on_fatal
        self.links: dict[tuple[str, str], tuple[UserLink, asyncio.Task[None]]] = {}

    def get(self, alias: str, room: str) -> UserLink | None:
        entry = self.links.get((alias, room))
        return entry[0] if entry else None

    async def sync(self, wanted: set[tuple[str, str]]) -> None:
        """Open and close connections so that exactly `wanted` (alias, room) pairs are connected."""
        for key in set(self.links) - wanted:
            _, task = self.links.pop(key)
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        for alias, room in wanted - set(self.links):
            link = UserLink(
                self.hub, alias, room, token=self.token, gateway_token=self.gateway_token, on_message=self.on_message, on_fatal=self.on_fatal
            )
            self.links[alias, room] = (link, asyncio.create_task(link.run_socket()))

    async def close(self) -> None:
        await self.sync(set())

    async def all_agents(self) -> list[dict[str, Any]]:
        """Every agent in every room, through /health. Only the owner may see this."""
        url = self.hub.replace("ws", "http", 1) + "/health"
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        async with httpx.AsyncClient() as http:
            r = await http.get(url, headers=headers, timeout=CALL_TIMEOUT)
            r.raise_for_status()
            return r.json()["agents"]
