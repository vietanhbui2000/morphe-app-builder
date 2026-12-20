#!/usr/bin/env python3
"""
APKMirror Downloader: scrapes release pages, matches architectures/DPI, and downloads APK/APKM.
"""

import re
from pathlib import Path
from typing import Dict, Optional, Tuple, Union

from bs4 import BeautifulSoup

from core.http import http_client
from core.logger import log_info, log_warn
from downloaders.base import BaseDownloader, SourceError, mentions_version

BASE_URL = "https://www.apkmirror.com"

# Canonical ABI order for combined labels, so "x86 + arm64-v8a" and "arm64-v8a + x86" both become "arm64-v8a+x86"
ABI_ORDER = ("arm64-v8a", "armeabi-v7a", "x86", "x86_64")
ABI_ALIASES = {"arm64_v8a": "arm64-v8a", "armeabi_v7a": "armeabi-v7a", "arm-v7a": "armeabi-v7a"}
_ABI = r"(?:arm64[-_]v8a|armeabi[-_]v7a|arm-v7a|x86_64|x86)"
ARCH_CELL_RE = re.compile(rf"\b(universal|noarch|{_ABI}(?:\s*\+\s*{_ABI})*)\b")
# APKMirror lists variants for Android 12L (large-screen release) as e.g. "Android 12L+"
L_RELEASE_RE = re.compile(r"android\s*\d+(?:\.\d+)?l\+")


def parse_arch_label(text: str) -> Optional[str]:
    """
    Read the architecture of an APKMirror variant row (or a configured arch) as a canonical label:
    'universal', a single ABI such as 'arm64-v8a', or a combination such as 'arm64-v8a+armeabi-v7a'.
    A combination of all four ABIs is the same as universal.
    """
    m = ARCH_CELL_RE.search(text.lower())
    if not m:
        return None
    token = m.group(1)
    if token in ("universal", "noarch"):
        return "universal"
    abis = {ABI_ALIASES.get(a.strip(), a.strip()) for a in token.split("+")}
    if abis.issuperset(ABI_ORDER):
        return "universal"
    return "+".join(a for a in ABI_ORDER if a in abis)


class APKMirrorDownloader(BaseDownloader):
    @property
    def name(self) -> str:
        return "apkmirror"

    @property
    def display_name(self) -> str:
        return "APKMirror"

    def __init__(self):
        # (app URL, version) -> (release page URL, HTML), None if APKMirror does not have the version, or the error if it could not be read.
        # One build needs the page for the architecture list and again for every download.
        self._version_pages: Dict[Tuple[str, str], Union[Tuple[str, str], SourceError, None]] = {}

    def _extract_version_link(self, html: str, target_ver: str) -> Optional[str]:
        if not html:
            return None
        soup = BeautifulSoup(html, "html.parser")
        for row in soup.select("h5.appRowTitle a.fontBlack"):
            text = row.get_text(strip=True)
            if re.search(r"\b(beta|alpha|preview)\b", text, re.IGNORECASE):
                continue
            if mentions_version(text, target_ver):
                href = row.get("href")
                if href:
                    return f"{BASE_URL}{href}" if href.startswith("/") else href
        return None

    def _find_version_page(self, base_url: str, version: str) -> Optional[Tuple[str, Optional[str]]]:
        """Return the URL of the release page for this version, with its HTML if the search already loaded it."""
        clean_url = base_url.rstrip("/")
        app_name_match = re.search(r"/apk/([^/]+)/([^/]+)", clean_url)
        app_slug = app_name_match.group(2) if app_name_match else ""
        ver_slug = version.replace(".", "-").replace(" ", "-")
        ver_parts = ver_slug.split("-")

        # Strategy 1: Direct Slug
        if app_slug:
            candidate_url = f"{clean_url}/{app_slug}-{ver_slug}-release/"
            html = http_client.get_html(candidate_url)
            if html and "404 Whoops" not in html and "Page Not Found" not in html and ("downloadButton" in html or "table-row" in html):
                return candidate_url, html

        # Strategy 2: URL Pattern Substitution
        page1_html = http_client.get_html(clean_url)
        if page1_html and app_slug:
            app_path = re.search(r'/apk/[^/]+/[^/]+', clean_url)
            app_path_prefix = app_path.group(0) if app_path else ""
            # Match only release index links belonging to this app's own path
            pattern = re.escape(app_path_prefix) + r'/([^/"]*-release/)' if app_path_prefix else r'href="(/apk/[^/]+/[^/]+/[^/"]*-release/)"'
            existing_links = re.findall(pattern, page1_html)
            tried: set = set()
            for link in existing_links:
                slug_m = re.search(r'([^/]+)-release/$', link)
                if not slug_m:
                    continue
                release_slug = slug_m.group(1)
                # Split the release slug into name, version and suffix. Releases may use a different
                # name than the app page (e.g. "tiktok-" under "tik-tok-including-musical-ly").
                # The version starts at the first all-digit run of our length that follows a non-digit word.
                parts = release_slug.split("-")
                n = len(ver_parts)
                if release_slug.startswith(f"{app_slug}-"):
                    start = len(app_slug.split("-"))
                else:
                    start = next((
                        i for i in range(1, len(parts) - n + 1)
                        if not parts[i - 1].isdigit() and all(p.isdigit() for p in parts[i:i + n])
                    ), -1)
                if start < 1 or not all(p.isdigit() for p in parts[start:start + n]):
                    continue
                name_prefix = "-".join(parts[:start]) + "-"
                suffix = ("-" + "-".join(parts[start + n:])) if len(parts) > start + n else ""
                if (name_prefix, suffix) not in tried:
                    tried.add((name_prefix, suffix))
                    mutated_url = f"{clean_url}/{name_prefix}{ver_slug}{suffix}-release/"
                    html = http_client.get_html(mutated_url)
                    if html and "404 Whoops" not in html and "Page Not Found" not in html and ("downloadButton" in html or "table-row" in html):
                        return mutated_url, html

        # Strategy 3: Category & Query Search
        if app_slug:
            search_urls = [
                f"{BASE_URL}/uploads/?appcategory={app_slug}&q={version}",
                f"{BASE_URL}/?post_type=app_release&searchtype=apk&s={app_slug}+{version}"
            ]
            for s_url in search_urls:
                html_search = http_client.get_html(s_url)
                found = self._extract_version_link(html_search, version)
                if found:
                    return found, None

        # Strategy 4: Pagination Crawl (Pages 1 to 10)
        if page1_html:
            found = self._extract_version_link(page1_html, version)
            if found:
                return found, None
        for page_num in range(2, 11):
            p_url = f"{clean_url}/page/{page_num}/"
            html_page = http_client.get_html(p_url)
            if not html_page:
                break
            found = self._extract_version_link(html_page, version)
            if found:
                return found, None

        if page1_html is None:
            raise SourceError("its pages could not be loaded")
        return None

    def _load_version_page(self, url: str, version: str) -> Optional[Tuple[str, str]]:
        """Return (URL, HTML) of the release page for this version, or None if there is none. Looked up once per run, failures included."""
        key = (url, version)
        if key not in self._version_pages:
            try:
                page_url, html = self._find_version_page(url, version) or (None, None)
                if page_url and not html:
                    html = http_client.get_html(page_url)
                    if html is None:
                        raise SourceError("its release page could not be loaded")
                self._version_pages[key] = (page_url, html) if page_url and html else None
            except SourceError as e:
                self._version_pages[key] = e
        result = self._version_pages[key]
        if isinstance(result, SourceError):
            raise result
        return result

    def get_available_architectures(self, url: str, version: str) -> list[str]:
        version_page = self._load_version_page(url, version)
        if not version_page:
            return []
        _, html = version_page

        arch_set: list[str] = []

        def _add_arch(a: Optional[str]):
            if a and a not in arch_set:
                arch_set.append(a)

        soup = BeautifulSoup(html, "html.parser")
        for row in soup.select("div.table-row"):
            badge = row.select_one("span.apkm-badge")
            link = row.select_one("a.accent_color")
            if not badge or not link:
                continue
            cells = [c.get_text(strip=True) for c in row.select("div.table-cell")]
            _add_arch(parse_arch_label(" ".join(cells)))
        if not arch_set and soup.select_one("a.downloadButton[href]"):
            # A release with a single file has no variants table
            return ["universal"]

        # Universal first, then by ABI order of the first ABI, then fewer ABIs first
        def _sort_key(label: str) -> Tuple[int, int, int]:
            if label == "universal":
                return (0, 0, 0)
            abis = label.split("+")
            return (1, ABI_ORDER.index(abis[0]), len(abis))

        return sorted(arch_set, key=_sort_key)

    def download(
        self,
        url: str,
        version: str,
        arch: str,
        dpi: str,
        output_path: Path,
        app_id: str = ""
    ) -> Optional[Path]:
        log_info(f"Looking for version {version}...", indent=2)
        version_page = self._load_version_page(url, version)
        if not version_page:
            log_warn(f"Could not find version {version}", indent=2)
            return None
        version_page_url, html = version_page

        variants = []
        soup = BeautifulSoup(html, "html.parser")
        for row in soup.select("div.table-row"):
            badge = row.select_one("span.apkm-badge")
            link = row.select_one("a.accent_color")
            if not badge or not link:
                continue

            v_type = badge.get_text(strip=True).upper()
            v_href = link.get("href")
            if not v_href:
                continue

            cells = [c.get_text(strip=True) for c in row.select("div.table-cell")]
            row_text = " ".join(cells).lower()

            variants.append({
                "type": v_type,
                "href": f"{BASE_URL}{v_href}" if v_href.startswith("/") else v_href,
                "text": row_text
            })

        if not variants and soup.select_one("a.downloadButton[href]"):
            # A release with a single file has no variants table: this page already is the variant page
            variants.append({"type": "APK", "href": version_page_url, "text": "direct"})

        if not variants:
            log_warn("No download found on the release page", indent=2)
            return None

        target_arch = parse_arch_label((arch or "universal").replace("+", " + ")) or arch.lower()
        target_abis = set(target_arch.split("+"))
        target_dpi = (dpi or "nodpi").lower()

        def score_variant(v: Dict[str, str]) -> Tuple[int, int, int, int]:
            v_text = v["text"]
            v_type = v["type"]
            v_arch = parse_arch_label(v_text)

            # 1. Arch score (0 = exact match, 1 = package that also holds the target ABIs, 2 = universal package for a specific ABI,
            #    3 = no architecture listed, or a bundle for a universal request, 99 = no match)
            arch_score = 99
            if v_arch == target_arch:
                arch_score = 0
            elif v_arch and v_arch != "universal" and target_arch != "universal" and target_abis <= set(v_arch.split("+")):
                arch_score = 1
            elif target_arch == "universal" and v_arch == "arm64-v8a+armeabi-v7a":
                arch_score = 1
            elif v_arch == "universal":
                arch_score = 2
            elif v_arch is None or (target_arch == "universal" and v_type == "BUNDLE"):
                arch_score = 3

            # 2. Minimum Android score: prefer regular releases over 12L-only variants (e.g. "Android 8.0+" over "Android 12L+")
            l_release_score = 1 if L_RELEASE_RE.search(v_text) else 0

            # 3. DPI score (nodpi > 120-480dpi > 120-640dpi > any range dpi > anydpi > other)
            dpi_score = 99
            if target_dpi and target_dpi in v_text:
                dpi_score = 0
            elif "nodpi" in v_text:
                dpi_score = 0 if target_dpi == "nodpi" else 1
            elif "120-480dpi" in v_text:
                dpi_score = 2
            elif "120-640dpi" in v_text:
                dpi_score = 3
            elif re.search(r'\d+-\d+dpi', v_text):
                dpi_score = 4
            elif "anydpi" in v_text or "any" in v_text:
                dpi_score = 5
            else:
                dpi_score = 6

            # 4. Type score: APK (0) preferred over BUNDLE (1)
            type_score = 0 if v_type == "APK" else 1

            return (arch_score, l_release_score, dpi_score, type_score)

        valid_variants = [v for v in variants if score_variant(v)[0] < 90]
        if not valid_variants:
            log_warn(f"No {target_arch} download on the release page", indent=2)
            return None

        sorted_variants = sorted(valid_variants, key=score_variant)
        matched_variant = sorted_variants[0]

        is_bundle = (matched_variant["type"] == "BUNDLE")
        ext = ".apkm" if is_bundle else ".apk"
        dest_path = output_path.parent / f"{output_path.name}{ext}"

        log_info(f"Opening download page ({'split bundle' if is_bundle else 'stock APK'})...", indent=2)
        v_html = html if matched_variant["href"] == version_page_url else http_client.get_html(matched_variant["href"])
        if v_html is None:
            return None

        step_href = None
        v_soup = BeautifulSoup(v_html, "html.parser")
        dl_step_btn = v_soup.select_one("a.downloadButton") or v_soup.select_one("a.btn")
        if dl_step_btn and dl_step_btn.get("href"):
            step_href = dl_step_btn["href"]

        if not step_href:
            log_warn("No download button on the download page", indent=2)
            return None

        dl_step_url = f"{BASE_URL}{step_href}" if step_href.startswith("/") else step_href
        step_html = http_client.get_html(dl_step_url)
        if step_html is None:
            return None

        final_href = None
        step_soup = BeautifulSoup(step_html, "html.parser")
        final_link_elem = (
            step_soup.select_one("a#download-link") or
            step_soup.select_one("span > a[rel='nofollow']") or
            step_soup.select_one("a.downloadButton")
        )
        if final_link_elem and final_link_elem.get("href"):
            final_href = final_link_elem["href"]

        if not final_href:
            log_warn("No download link on the download page", indent=2)
            return None

        final_url = f"{BASE_URL}{final_href}" if final_href.startswith("/") else final_href

        log_info(f"Downloading {dest_path.name}...", indent=2)
        if http_client.download_file(final_url, dest_path, referer=dl_step_url):
            return dest_path

        return None
