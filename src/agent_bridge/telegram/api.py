"""A small Telegram Bot API client. Text is always sent plain, so nothing is parsed as markup."""

from __future__ import annotations

from typing import Any

import httpx

LIMIT = 4096
POLL_TIMEOUT = 30


class TelegramError(Exception):
    """A failed call. `code` is None for a network problem. The message never holds the bot token."""

    def __init__(self, code: int | None, description: str, retry_after: float = 0) -> None:
        super().__init__(f"{code}: {description}")
        self.code = code
        self.retry_after = retry_after

    @property
    def retryable(self) -> bool:
        return self.code is None or self.code >= 500 or self.code == 429


def utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _cut(text: str, room: int) -> int:
    """How many characters of `text` fit in `room` UTF-16 units, preferring to end after a newline."""
    used = cut = 0
    for ch in text:
        used += 2 if ord(ch) > 0xFFFF else 1
        if used > room:
            break
        cut += 1
    newline = text.rfind("\n", 0, cut)
    return newline + 1 if newline >= cut // 2 else cut


def split_text(text: str, label: str = "", limit: int = LIMIT) -> list[str]:
    """Split into messages Telegram accepts, each starting with `label`. Telegram counts UTF-16 units."""
    room = limit - utf16_len(label)
    parts = []
    while utf16_len(text) > room:
        cut = _cut(text, room)
        parts.append(text[:cut])
        text = text[cut:]
    parts.append(text)
    return [label + p for p in parts]


class TelegramApi:
    def __init__(self, token: str, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.client = httpx.AsyncClient(base_url=f"https://api.telegram.org/bot{token}/", transport=transport)

    async def close(self) -> None:
        await self.client.aclose()

    async def call(self, method: str, timeout: float = 30, **params: Any) -> Any:
        try:
            r = await self.client.post(method, json=params, timeout=timeout)
            body = r.json()
        except (httpx.HTTPError, ValueError) as e:
            # httpx errors can include the URL, which holds the bot token.
            raise TelegramError(None, type(e).__name__) from None
        if body.get("ok"):
            return body["result"]
        retry = (body.get("parameters") or {}).get("retry_after", 0)
        raise TelegramError(body.get("error_code"), str(body.get("description")), retry)

    async def get_updates(self, offset: int) -> list[dict[str, Any]]:
        params = {"offset": offset, "timeout": POLL_TIMEOUT, "allowed_updates": ["message", "callback_query"]}
        try:
            r = await self.client.post("getUpdates", json=params, timeout=POLL_TIMEOUT + 10)
            body = r.json()
        except (httpx.HTTPError, ValueError) as e:
            raise TelegramError(None, type(e).__name__) from None
        if body.get("ok"):
            return body["result"]
        raise TelegramError(body.get("error_code"), str(body.get("description")))

    async def send(self, chat_id: int, text: str, buttons: list[list[dict[str, str]]] | None = None) -> int:
        params: dict[str, Any] = {"chat_id": chat_id, "text": text, "link_preview_options": {"is_disabled": True}}
        if buttons:
            params["reply_markup"] = {"inline_keyboard": buttons}
        return (await self.call("sendMessage", **params))["message_id"]

    async def answer(self, callback_id: str, text: str = "") -> None:
        await self.call("answerCallbackQuery", callback_query_id=callback_id, text=text)

    async def clear_buttons(self, chat_id: int, message_id: int) -> None:
        await self.call("editMessageReplyMarkup", chat_id=chat_id, message_id=message_id)
