"""Run the hub: `python -m agent_bridge [--host 127.0.0.1] [--port 8765] [--token ...]`."""

from __future__ import annotations

import argparse
import logging
import os

import uvicorn

from .web import create_app


def env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="agent-bridge", description="MCP relay hub for AI coding sessions")
    p.add_argument("--host", default=os.environ.get("BRIDGE_HOST", "127.0.0.1"))
    p.add_argument("--port", type=int, default=int(os.environ.get("BRIDGE_PORT", "8765")))
    p.add_argument("--token", default=os.environ.get("BRIDGE_TOKEN"), help="require this bearer token (env BRIDGE_TOKEN)")
    p.add_argument(
        "--gateway-token",
        default=os.environ.get("BRIDGE_GATEWAY_TOKEN"),
        help="lets a gateway such as the Telegram bot connect as a user (prefer env BRIDGE_GATEWAY_TOKEN)",
    )
    p.add_argument("--wait-default", type=float, default=50.0, help="default wait_for_message timeout in seconds")
    p.add_argument("--allowed-host", action="append", default=[], help="extra Host header value to accept, e.g. myhost:8765")
    p.add_argument("--log-level", default="info")
    a = p.parse_args(argv)
    # Comma-separated extra hosts from the env, e.g. for the Docker image behind a reverse proxy.
    a.allowed_host += [h.strip() for h in os.environ.get("BRIDGE_ALLOWED_HOSTS", "").split(",") if h.strip()]
    # The public Docker image sets BRIDGE_REQUIRE_TOKEN=1: it binds 0.0.0.0, so without a token a
    # `-p 8765:8765` run would be an open relay.
    if env_flag("BRIDGE_REQUIRE_TOKEN") and not a.token:
        p.exit(2, "agent-bridge: BRIDGE_TOKEN is required (set it, e.g. -e BRIDGE_TOKEN=$(openssl rand -hex 32),\n"
                  "or set BRIDGE_REQUIRE_TOKEN=0 to run without auth)\n")
    return a


def main() -> None:
    a = parse_args()
    logging.basicConfig(level=a.log_level.upper(), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    app = create_app(token=a.token, gateway_token=a.gateway_token, wait_default=a.wait_default, allowed_hosts=a.allowed_host)
    uvicorn.run(app, host=a.host, port=a.port, log_level=a.log_level)


if __name__ == "__main__":
    main()
