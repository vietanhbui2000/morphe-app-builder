#!/usr/bin/env python3
"""
APKPure Downloader: scrapes APKPure version pages and downloads APK / XAPK.
"""

import re
from pathlib import Path
from typing import Optional

from bs4 import BeautifulSoup

from core.http import http_client
from core.logger import log_info, log_warn
from downloaders.base import BaseDownloader, mentions_version

class APKPureDownloader(BaseDownloader):
    @property
    def name(self) -> str:
        return "apkpure"

    @property
    def display_name(self) -> str:
        return "APKPure"

    def download(
        self,
        url: str,
        version: str,
        arch: str,
        dpi: str,
        output_path: Path,
        app_id: str = ""
    ) -> Optional[Path]:
        clean_url = url.rstrip("/")
        if clean_url.endswith("/versions") or clean_url.endswith("/download"):
            clean_url = clean_url.rsplit("/", 1)[0]

        dl_page_url = f"{clean_url}/download/{version}" if version else f"{clean_url}/download"
        log_info(f"Looking for version {version}...", indent=2)

        html = http_client.get_html(dl_page_url)
        if html is None:
            return None

        # Missing versions render an error page (or the latest version) with status 200, so check the title
        soup = BeautifulSoup(html, "html.parser")
        title = soup.title.get_text() if soup.title else ""
        if version and not mentions_version(title, version):
            log_warn(f"Could not find version {version}", indent=2)
            return None

        dl_url = None
        dl_btn = soup.select_one("a#download_link")
        if dl_btn and dl_btn.get("href"):
            dl_url = dl_btn["href"]

        if not dl_url:
            match = re.search(r'href="(https://d\.apkpure\.com/b/(?:XAPK|APK)/[^"]+)"', html)
            dl_url = match.group(1).replace("&amp;", "&") if match else None

        if not dl_url or "d.apkpure.com/b/" not in dl_url:
            log_warn("No download link on the download page", indent=2)
            return None

        ext = ".xapk" if "/b/XAPK/" in dl_url else ".apk"
        dest_path = output_path.parent / f"{output_path.name}{ext}"

        log_info(f"Downloading {dest_path.name}...", indent=2)
        if http_client.download_file(dl_url, dest_path, referer=dl_page_url):
            return dest_path

        return None
