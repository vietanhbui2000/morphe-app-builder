#!/usr/bin/env python3
"""
HTTP client with session management, browser headers, and transparent invisible-playwright Cloudflare fallback.
"""

import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.parse
import zipfile
from pathlib import Path
from typing import Optional

import requests

from core.logger import log_info, log_warn

DEFAULT_USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0"
DEFAULT_INVPW_WS = "ws://127.0.0.1:9229/invisible"
INVPW_VENV_PYTHON = Path("/tmp/invpw-venv/bin/python")
INVPW_RENDER = Path(__file__).with_name("invpw_render.py")
INVPW_TIMEOUT = 240


class HttpClient:
    def __init__(self):
        self.user_agent = DEFAULT_USER_AGENT
        self.invpw_ws = os.environ.get("INVPW_WS", DEFAULT_INVPW_WS)
        self.invpw_python = os.environ.get("INVPW_PYTHON") or (
            str(INVPW_VENV_PYTHON) if INVPW_VENV_PYTHON.is_file() else sys.executable
        )
        self._invpw_available: Optional[bool] = None
        self.session = requests.Session()

    def _is_cloudflare_challenge(self, status_code: int, text: str) -> bool:
        if status_code in (403, 503):
            return True
        challenge_markers = [
            "Just a moment...",
            "cf-chl-bypass",
            "Checking your browser",
            "cloudflare-static",
            "<title>Access denied</title>",
            "Verify you are human",
        ]
        return any(marker in text for marker in challenge_markers)

    def _check_invpw(self) -> bool:
        if self._invpw_available is None:
            try:
                parts = urllib.parse.urlsplit(self.invpw_ws)
                host = parts.hostname or "127.0.0.1"
                port = parts.port or (443 if parts.scheme == "wss" else 80)
                with socket.create_connection((host, port), timeout=2):
                    self._invpw_available = True
            except (OSError, ValueError):
                self._invpw_available = False
                log_warn(
                    f"invisible-playwright is not running at {self.invpw_ws}, so this Cloudflare challenge cannot be solved. "
                    "Start it with core/invpw_server.py",
                    indent=2,
                )
        return self._invpw_available

    def _cookie_header(self, url: str) -> str:
        """Cookies of this session that apply to url, as a Cookie header for the rendering browser."""
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
        chosen: dict[str, tuple[tuple[int, int], str]] = {}
        for cookie in self.session.cookies:
            domain = (cookie.domain or "").lstrip(".").lower()
            if not cookie.name or (domain and host != domain and not host.endswith("." + domain)):
                continue
            path = cookie.path or "/"
            specificity = (len(path), len(domain))
            pair = f"{cookie.name}={cookie.value}"
            if cookie.name not in chosen or specificity >= chosen[cookie.name][0]:
                chosen[cookie.name] = (specificity, pair)
        return "; ".join(pair for _, pair in chosen.values())

    def _solve_with_invpw(self, url: str) -> Optional[str]:
        """Render url through invisible-playwright, which clicks through the Cloudflare check, then return the page HTML."""
        if not self._check_invpw():
            return None
        if not INVPW_RENDER.is_file():
            log_warn(f"Could not solve Cloudflare challenge: {INVPW_RENDER.name} is missing", indent=2)
            return None
        python = self.invpw_python
        if not (Path(python).is_file() or shutil.which(python)):
            log_warn(f"Could not solve Cloudflare challenge: Python not found at {python}", indent=2)
            return None

        cmd = [python, str(INVPW_RENDER), self.invpw_ws, url]
        cookies = self._cookie_header(url)
        env = {key: value for key, value in os.environ.items() if key not in ("GITHUB_TOKEN", "GH_TOKEN")}
        try:
            result = subprocess.run(
                cmd, input=cookies, capture_output=True, text=True, encoding="utf-8",
                timeout=INVPW_TIMEOUT, env=env,
            )
        except Exception as e:
            log_warn(f"Could not solve Cloudflare challenge with invisible-playwright: {e}", indent=2)
            return None
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip().splitlines()
            log_warn(
                f"Could not solve Cloudflare challenge with invisible-playwright: "
                f"{detail[-1] if detail else f'exit code {result.returncode}'}",
                indent=2,
            )
            return None
        try:
            data = json.loads(result.stdout)
        except ValueError:
            log_warn("Could not solve Cloudflare challenge with invisible-playwright: invalid response", indent=2)
            return None

        status = int(data.get("status") or 0)
        if status == 404:
            return ""
        if status >= 400:
            title = data.get("title") or ""
            suffix = f" ({title})" if title else ""
            log_warn(f"Could not load {url} through invisible-playwright: HTTP {status}{suffix}", indent=2)
            return None
        html = data.get("html") or ""
        if not html:
            log_warn(f"Could not load {url} through invisible-playwright: the page was empty", indent=2)
            return None

        if data.get("user_agent"):
            self.user_agent = data["user_agent"]
        host = urllib.parse.urlsplit(url).hostname or ""
        for cookie in data.get("cookies") or []:
            name = cookie.get("name")
            if not name:
                continue
            domain = cookie.get("domain") or host
            normalized = domain.lstrip(".").lower()
            for existing in list(self.session.cookies):
                existing_domain = (existing.domain or "").lstrip(".").lower()
                if existing.name == name and (
                    existing_domain == normalized
                    or normalized.endswith("." + existing_domain)
                    or existing_domain.endswith("." + normalized)
                ):
                    self.session.cookies.clear(existing.domain, existing.path, existing.name)
            self.session.cookies.set(name, cookie.get("value", ""), domain=domain, path=cookie.get("path") or "/")
        return html

    def get_html(self, url: str, headers: Optional[dict] = None, allow_cf_bypass: bool = True) -> Optional[str]:
        """Return the HTML of a page, "" if the site says it does not exist (404), or None if it could not be loaded."""
        req_headers = {
            "User-Agent": self.user_agent,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }
        if headers:
            req_headers.update(headers)

        # 1. Direct GET
        try:
            resp = self.session.get(url, headers=req_headers, timeout=20)
            if not self._is_cloudflare_challenge(resp.status_code, resp.text):
                if resp.status_code == 200:
                    return resp.text
                if resp.status_code == 404:
                    # A browser would not find it either, so skip invisible-playwright. Normal while guessing release URLs.
                    return ""
        except Exception as e:
            log_warn(f"Could not reach {url}: {e}", indent=2)

        if not allow_cf_bypass:
            return None

        # 2. invisible-playwright
        if self._check_invpw():
            log_info("Solving Cloudflare challenge with invisible-playwright...", indent=2)
            html = self._solve_with_invpw(url)
            if html is not None:
                return html

        log_warn(f"Could not load {url}", indent=2)
        return None

    def _refresh_session(self, url: str) -> bool:
        """Get new Cloudflare cookies and a matching user agent by rendering url through invisible-playwright."""
        if not self._check_invpw():
            return False
        log_info("Renewing Cloudflare session with invisible-playwright...", indent=2)
        return bool(self._solve_with_invpw(url))

    def download_file(self, url: str, output_path: Path, headers: Optional[dict] = None, referer: Optional[str] = None) -> bool:
        """
        Download an APK, bundle or JAR. All of them are ZIP containers, so anything else (an error page, a cut-off file) is rejected.
        The referer is the web page that links to the file. Only sources with one can renew a blocked Cloudflare session.
        """
        output_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = output_path.with_suffix(f"{output_path.suffix}.tmp")

        for attempt in range(1, 4):
            # Built per attempt, since a session refresh changes the user agent
            req_headers = {
                "User-Agent": self.user_agent,
                "Accept": "application/octet-stream,*/*",
            }
            if referer:
                req_headers["Referer"] = referer
            if headers:
                req_headers.update(headers)

            try:
                with self.session.get(url, headers=req_headers, stream=True, timeout=60) as r:
                    if r.status_code not in (200, 206):
                        log_warn(f"{url} returned HTTP {r.status_code}", indent=2)
                        if r.status_code == 404:
                            return False
                        if r.status_code in (403, 503) and referer and attempt < 3:
                            self._refresh_session(referer)
                        time.sleep(2)
                        continue
                    if r.headers.get("Content-Type", "").startswith("text/html"):
                        log_warn(f"{url} returned a web page instead of a file", indent=2)
                        if referer and attempt < 3 and self._refresh_session(referer):
                            continue
                        return False

                    with open(tmp_path, "wb") as f:
                        for chunk in r.iter_content(chunk_size=65536):
                            f.write(chunk)

                if zipfile.is_zipfile(tmp_path):
                    shutil.move(str(tmp_path), str(output_path))
                    return True
                log_warn(f"Download attempt {attempt}/3 failed: the file is incomplete or of the wrong type", indent=2)
            except Exception as e:
                log_warn(f"Download attempt {attempt}/3 failed: {e}", indent=2)
                time.sleep(2)
            finally:
                if tmp_path.is_file():
                    tmp_path.unlink(missing_ok=True)

        return False

# Global client
http_client = HttpClient()
