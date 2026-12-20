#!/usr/bin/env python3
"""
HTTP Client with session management, browser headers, and transparent FlareSolverr / Cloudflare bypass fallback.
"""

import os
import shutil
import time
import urllib.parse
import zipfile
from pathlib import Path
from typing import Optional

import requests

from core.logger import log_info, log_warn

DEFAULT_USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0"

class HttpClient:
    def __init__(self):
        self.user_agent = DEFAULT_USER_AGENT
        self.flaresolverr_url = os.environ.get("FLARESOLVERR_URL", "http://localhost:8191/v1")
        # CloudflareBypass is opt-in: its default port (8000) is a common one for local dev servers
        self.cfb_url = os.environ.get("CFB_URL", "")
        self._flaresolverr_available: Optional[bool] = None
        self._cfb_available: Optional[bool] = None

        self.session = requests.Session()

    def _check_cf_solvers(self) -> None:
        if self._flaresolverr_available is None:
            try:
                base_fs = self.flaresolverr_url.replace("/v1", "")
                self._flaresolverr_available = requests.get(base_fs, timeout=2).ok
            except Exception:
                self._flaresolverr_available = False
                if not self.cfb_url:
                    log_warn(
                        f"FlareSolverr is not running at {self.flaresolverr_url}, so this Cloudflare challenge cannot be solved. "
                        "Start it with: docker run -d --name flaresolverr -p 8191:8191 ghcr.io/flaresolverr/flaresolverr:latest", indent=2
                    )

        if not self.cfb_url:
            self._cfb_available = False
        if self._cfb_available is None:
            try:
                base_cfb = self.cfb_url.replace("/html", "")
                self._cfb_available = requests.get(base_cfb, timeout=2).ok
            except Exception:
                self._cfb_available = False

    def _is_cloudflare_challenge(self, status_code: int, text: str) -> bool:
        if status_code in (403, 503):
            return True
        challenge_markers = [
            "Just a moment...",
            "cf-chl-bypass",
            "Checking your browser",
            "cloudflare-static",
            "<title>Access denied</title>"
        ]
        return any(marker in text for marker in challenge_markers)

    def _solve_with_flaresolverr(self, url: str) -> Optional[str]:
        try:
            resp = requests.post(self.flaresolverr_url, json={"cmd": "request.get", "url": url, "maxTimeout": 60000}, timeout=70)
            data = resp.json()
            if data.get("status") == "ok":
                solution = data.get("solution", {})
                if solution.get("userAgent"):
                    self.user_agent = solution["userAgent"]
                for c in solution.get("cookies") or []:
                    if c.get("name"):
                        self.session.cookies.set(c["name"], c.get("value", ""), domain=c.get("domain", ""))
                return solution.get("response", "")
        except Exception as e:
            log_warn(f"Could not solve Cloudflare challenge with FlareSolverr: {e}", indent=2)
        return None

    def _solve_with_cfb(self, url: str) -> Optional[str]:
        try:
            resp = requests.get(f"{self.cfb_url}?url={urllib.parse.quote(url)}", timeout=45)
            if resp.status_code == 200:
                self.user_agent = resp.headers.get("x-cf-bypasser-user-agent") or self.user_agent
                return resp.text
        except Exception as e:
            log_warn(f"Could not solve Cloudflare challenge with CloudflareBypass: {e}", indent=2)
        return None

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
                    # A browser would not find it either, so skip FlareSolverr. Normal while guessing release URLs.
                    return ""
        except Exception as e:
            log_warn(f"Could not reach {url}: {e}", indent=2)

        if not allow_cf_bypass:
            return None

        # 2. FlareSolverr / CFB
        self._check_cf_solvers()
        if self._flaresolverr_available:
            log_info("Solving Cloudflare challenge with FlareSolverr...", indent=2)
            html = self._solve_with_flaresolverr(url)
            if html:
                return html

        if self._cfb_available:
            log_info("Solving Cloudflare challenge with CloudflareBypass...", indent=2)
            html = self._solve_with_cfb(url)
            if html:
                return html

        log_warn(f"Could not load {url}", indent=2)
        return None

    def _refresh_session(self, url: str) -> bool:
        """Get new Cloudflare cookies and a matching user agent by opening a page through FlareSolverr."""
        self._check_cf_solvers()
        if not self._flaresolverr_available:
            return False
        log_info("Renewing Cloudflare session with FlareSolverr...", indent=2)
        return self._solve_with_flaresolverr(url) is not None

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
