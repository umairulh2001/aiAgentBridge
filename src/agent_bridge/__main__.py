"""Run the hub: `python -m agent_bridge [--host 127.0.0.1] [--port 8765] [--token ...]`."""

from __future__ import annotations

import argparse
import logging
import os

import uvicorn

from .web import create_app


def main() -> None:
    p = argparse.ArgumentParser(prog="agent-bridge", description="MCP relay hub for AI coding sessions")
    p.add_argument("--host", default=os.environ.get("BRIDGE_HOST", "127.0.0.1"))
    p.add_argument("--port", type=int, default=int(os.environ.get("BRIDGE_PORT", "8765")))
    p.add_argument("--token", default=os.environ.get("BRIDGE_TOKEN"), help="require this bearer token (env BRIDGE_TOKEN)")
    p.add_argument("--wait-default", type=float, default=50.0, help="default wait_for_message timeout in seconds")
    p.add_argument("--allowed-host", action="append", default=[], help="extra Host header value to accept, e.g. myhost:8765")
    p.add_argument("--log-level", default="info")
    a = p.parse_args()

    logging.basicConfig(level=a.log_level.upper(), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    app = create_app(token=a.token, wait_default=a.wait_default, allowed_hosts=a.allowed_host)
    uvicorn.run(app, host=a.host, port=a.port, log_level=a.log_level)


if __name__ == "__main__":
    main()
