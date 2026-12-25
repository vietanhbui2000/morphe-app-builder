#!/usr/bin/env python3
"""Serve one invisible-playwright Firefox on the WebSocket endpoint used to solve Cloudflare challenges.

Run with a Python that has invisible-playwright[remote] installed. core/http.py renders challenged pages
through this server with core/invpw_render.py.
"""

import os
import signal
import time

from invisible_playwright import launch_server

HOST = "127.0.0.1"
PORT = 9229
PATH = "invisible"


def _stop(_signum, _frame) -> None:
    raise SystemExit(0)


def main() -> int:
    signal.signal(signal.SIGTERM, _stop)
    proxy_url = os.environ.get("INVPW_PROXY", "")
    proxy = {"server": proxy_url} if proxy_url else None
    with launch_server(
        host=HOST, port=PORT, path=PATH, proxy=proxy,
        headless=True, virtual_display=True, humanize=True,
    ) as server:
        print(server.ws_endpoint, flush=True)
        while True:
            time.sleep(3600)


if __name__ == "__main__":
    raise SystemExit(main())
