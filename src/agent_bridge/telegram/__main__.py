"""Run and manage the Telegram gateway: `agent-bridge-telegram run`, `setup`, `grants`, `users`, `audit`, `owner`."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
import time
from pathlib import Path

from .store import LEVELS, Store, StoreError


def _when(ts: float | None) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.gmtime(ts)) if ts else "never"


def _run(store: Store) -> int:
    try:
        from .api import TelegramApi
        from .bot import Bot, BotError
    except ImportError:
        print("The Telegram gateway needs httpx: install agent-bridge[telegram].", file=sys.stderr)
        return 2
    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN")
    gateway_token = os.environ.get("BRIDGE_GATEWAY_TOKEN")
    if not bot_token or not gateway_token:
        print("Set TELEGRAM_BOT_TOKEN and BRIDGE_GATEWAY_TOKEN.", file=sys.stderr)
        return 2
    if store.owner is None:
        print("No owner yet: run `agent-bridge-telegram setup`, then send the code to the bot.", file=sys.stderr)

    async def main() -> None:
        api = TelegramApi(bot_token)
        hub = os.environ.get("BRIDGE_HUB", "ws://127.0.0.1:8765")
        try:
            await Bot(store, api, hub=hub, token=os.environ.get("BRIDGE_TOKEN"), gateway_token=gateway_token).run()
        finally:
            await api.close()

    try:
        asyncio.run(main())
    except BotError as e:
        print(f"Stopped: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        pass
    return 0


def _setup(store: Store) -> int:
    if store.owner is not None:
        print(f"This bot already has an owner ({store.owner}). `owner reset` removes it.")
        return 1
    print(f"Send this to your bot within 10 minutes:\n/claim {store.new_claim()}")
    return 0


def _grants(store: Store, a: argparse.Namespace) -> int:
    if a.action == "list":
        for g in store.grants():
            print(f"#{g['id']} {g['alias']} ({g['user_id']}): {g['agent']}@{g['room']} {g['level']}, expires {_when(g['expires'])}")
    elif a.action == "add":
        grant = store.add_grant(a.user, a.room, a.agent, a.level, a.hours)
        store.log("grant_added", a.user, f"{a.agent}@{a.room} ({a.level}) by CLI")
        print(f"Added grant #{grant}.")
    elif a.all:
        store.log("grants_revoked_all", None, "by CLI")
        print(f"Revoked {store.revoke_all()} grant(s).")
    elif a.id is None or (row := store.revoke(a.id)) is None:
        print("Give a grant id from `grants list`, or --all.")
        return 1
    else:
        store.log("grant_revoked", row["user_id"], f"{row['agent']}@{row['room']} by CLI")
        print(f"Revoked #{row['id']}.")
    return 0


def _users(store: Store, a: argparse.Namespace) -> int:
    if a.action == "list":
        for u in store.users():
            print(f"{u['id']} {u['alias'] or '-'} @{u['username'] or '-'} {u['status']}{' (owner)' if u['id'] == store.owner else ''}")
    elif a.action == "block":
        if a.user == store.owner:
            print("The owner can't be blocked. `owner reset` removes the owner.")
            return 1
        if store.user(a.user) is None:
            print(f"Unknown user {a.user}.")
            return 1
        store.set_status(a.user, "blocked")
        store.log("user_blocked", a.user, "by CLI")
        print(f"Blocked {a.user}.")
    else:
        alias = store.rename_alias(a.user, a.alias)
        store.log("alias_changed", a.user, alias)
        print(f"Alias is now {alias}. Sessions using --trust-user with the old alias must be changed too.")
    return 0


def _audit(store: Store, a: argparse.Namespace) -> int:
    for r in reversed(store.audit(a.limit)):
        print(f"{_when(r['ts'])} {r['event']} {r['user_id'] or '-'} {r['detail'] or ''}".rstrip())
    return 0


def _owner_reset(store: Store) -> int:
    old = store.owner
    if old is not None and store.user(old) is not None:
        store.set_status(old, "blocked")
    store.set_owner(None)
    store.log("owner_reset", old, "by CLI")
    print("Owner removed, and that account is blocked. Run `setup` to claim the bot again.")
    return 0


def main() -> None:
    p = argparse.ArgumentParser(prog="agent-bridge-telegram", description="Telegram gateway for agent-bridge")
    default_dir = os.environ.get("BRIDGE_TELEGRAM_DATA") or str(Path.home() / ".agent-bridge" / "telegram")
    p.add_argument("--data-dir", default=default_dir, help="where the bot keeps its state (env BRIDGE_TELEGRAM_DATA)")
    p.add_argument("--log-level", default="info")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("run", help="run the bot")
    sub.add_parser("setup", help="print a one-time code that makes you the owner")

    grants = sub.add_parser("grants", help="list, add or revoke access").add_subparsers(dest="action", required=True)
    grants.add_parser("list")
    add = grants.add_parser("add")
    add.add_argument("--user", type=int, required=True)
    add.add_argument("--room", default="default")
    add.add_argument("--agent", required=True, help="session name, or * for all (not with trusted)")
    add.add_argument("--level", choices=LEVELS, default="chat")
    add.add_argument("--hours", type=float)
    revoke = grants.add_parser("revoke")
    revoke.add_argument("id", type=int, nargs="?")
    revoke.add_argument("--all", action="store_true")

    users = sub.add_parser("users", help="list users, block one, or change an alias").add_subparsers(dest="action", required=True)
    users.add_parser("list")
    users.add_parser("block").add_argument("user", type=int)
    alias = users.add_parser("alias")
    alias.add_argument("user", type=int)
    alias.add_argument("alias")

    sub.add_parser("audit", help="show recent events").add_argument("--limit", type=int, default=50)
    sub.add_parser("owner", help="reset the owner").add_argument("action", choices=["reset"])
    a = p.parse_args()

    logging.basicConfig(level=a.log_level.upper(), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    for noisy in ("httpx", "httpcore"):  # their INFO lines hold request URLs, which hold the bot token
        logging.getLogger(noisy).setLevel(logging.WARNING)
    try:
        store = Store(Path(a.data_dir) / "telegram.db")
        match a.command:
            case "run":
                code = _run(store)
            case "setup":
                code = _setup(store)
            case "grants":
                code = _grants(store, a)
            case "users":
                code = _users(store, a)
            case "audit":
                code = _audit(store, a)
            case _:
                code = _owner_reset(store)
    except StoreError as e:
        print(e, file=sys.stderr)
        code = 1
    sys.exit(code)


if __name__ == "__main__":
    main()
