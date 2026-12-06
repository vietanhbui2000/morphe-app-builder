#!/usr/bin/env python3
"""
APKMirror Downloader: scrapes release pages, matches architectures/DPI, and downloads APK/APKM.
Supports BeautifulSoup if installed, with regex fallback.
"""

import re
from pathlib import Path
from typing import Dict, Optional, Tuple

try:
    from bs4 import BeautifulSoup
    HAS_BS4 = True
except ImportError:
    HAS_BS4 = False

from core.http import http_client
from core.logger import log_info, log_warn
from downloaders.base import BaseDownloader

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

    def get_versions(self, url: str) -> list[str]:
        clean_url = url.rstrip("/")
        if not clean_url.startswith("http"):
            clean_url = f"{BASE_URL}/apk/{clean_url}"

        html = http_client.get_html(clean_url)
        if not html:
            return []

        versions = []
        if HAS_BS4:
            soup = BeautifulSoup(html, "html.parser")
            for row in soup.select("h5.appRowTitle a.fontBlack"):
                text = row.get_text(strip=True)
                if re.search(r"\b(beta|alpha|preview)\b", text, re.IGNORECASE):
                    continue
                ver_matches = re.findall(r"(\d+(?:\.\d+)+)", text)
                if ver_matches:
                    v = ver_matches[-1]
                    if v not in versions:
                        versions.append(v)
        else:
            matches = re.findall(r'<h5[^>]*class="[^"]*appRowTitle[^"]*"[^>]*>.*?href="([^"]*)".*?>([^<]*)<', html, re.DOTALL)
            for href, text in matches:
                if re.search(r"\b(beta|alpha|preview)\b", text, re.IGNORECASE):
                    continue
                ver_matches = re.findall(r"(\d+(?:\.\d+)+)", text)
                if ver_matches:
                    v = ver_matches[-1]
                    if v not in versions:
                        versions.append(v)

        return versions

    def _extract_version_link(self, html: str, target_ver: str) -> Optional[str]:
        if not html:
            return None
        if HAS_BS4:
            soup = BeautifulSoup(html, "html.parser")
            for row in soup.select("h5.appRowTitle a.fontBlack"):
                text = row.get_text(strip=True)
                if re.search(r"\b(beta|alpha|preview)\b", text, re.IGNORECASE):
                    continue
                if target_ver in text:
                    href = row.get("href")
                    if href:
                        return f"{BASE_URL}{href}" if href.startswith("/") else href
        else:
            matches = re.findall(r'href="(/apk/[^"]*)"[^>]*>([^<]*)<', html)
            for href, text in matches:
                if re.search(r"\b(beta|alpha|preview)\b", text, re.IGNORECASE):
                    continue
                if target_ver in text:
                    return f"{BASE_URL}{href}" if href.startswith("/") else href
        return None

    def _find_version_page(self, base_url: str, version: str) -> Optional[str]:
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
                return candidate_url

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
                        return mutated_url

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
                    return found

        # Strategy 4: Pagination Crawl (Pages 1 to 10)
        if page1_html:
            found = self._extract_version_link(page1_html, version)
            if found:
                return found
        for page_num in range(2, 11):
            p_url = f"{clean_url}/page/{page_num}/"
            html_page = http_client.get_html(p_url)
            if not html_page:
                break
            found = self._extract_version_link(html_page, version)
            if found:
                return found

        return None

    def get_available_architectures(self, url: str, version: str) -> list[str]:
        version_page_url = self._find_version_page(url, version)
        if not version_page_url:
            return []

        html = http_client.get_html(version_page_url)
        if not html:
            return []

        arch_set: list[str] = []

        def _add_arch(a: Optional[str]):
            if a and a not in arch_set:
                arch_set.append(a)

        if HAS_BS4:
            soup = BeautifulSoup(html, "html.parser")
            for row in soup.select("div.table-row"):
                badge = row.select_one("span.apkm-badge")
                link = row.select_one("a.accent_color")
                if not badge or not link:
                    continue
                cells = [c.get_text(strip=True) for c in row.select("div.table-cell")]
                _add_arch(parse_arch_label(" ".join(cells)))
        else:
            rows = html.split('<div class="table-row')
            for r in rows[1:]:
                _add_arch(parse_arch_label(r))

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
        log_info(f"[APKMirror] Resolving release page for version {version}...", indent=2)
        version_page_url = self._find_version_page(url, version)
        if not version_page_url:
            log_warn(f"[APKMirror] Version {version} page not found", indent=2)
            return None

        html = http_client.get_html(version_page_url)
        if not html:
            return None

        variants = []
        if HAS_BS4:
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

            if not variants:
                dl_btn = soup.select_one("a.downloadButton")
                if dl_btn and dl_btn.get("href"):
                    variants.append({
                        "type": "APK",
                        "href": f"{BASE_URL}{dl_btn['href']}" if dl_btn['href'].startswith("/") else dl_btn['href'],
                        "text": "direct"
                    })
        else:
            # Regex fallback
            rows = html.split('<div class="table-row')
            for r in rows[1:]:
                badge_m = re.search(r'class="[^"]*apkm-badge[^"]*"[^>]*>\s*([^<\s]+)\s*<', r)
                link_m = re.search(r'class="[^"]*accent_color[^"]*"[^>]*href="([^"]+)"', r)
                if badge_m and link_m:
                    v_type = badge_m.group(1).upper()
                    v_href = link_m.group(1)
                    variants.append({
                        "type": v_type,
                        "href": f"{BASE_URL}{v_href}" if v_href.startswith("/") else v_href,
                        "text": r.lower()
                    })

        if not variants:
            log_warn("[APKMirror] No variants found on version page", indent=2)
            return None

        target_arch = parse_arch_label((arch or "universal").replace("+", " + ")) or arch.lower()
        target_abis = set(target_arch.split("+"))
        target_dpi = (dpi or "nodpi").lower()

        def score_variant(v: Dict[str, str]) -> Tuple[int, int, int, int]:
            v_text = v["text"]
            v_type = v["type"]
            v_arch = parse_arch_label(v_text)

            # 1. Arch score (0 = exact match, 1 = package that also holds the target ABIs, 2 = bundle fallback, 99 = no match)
            arch_score = 99
            if v_arch == target_arch:
                arch_score = 0
            elif v_arch and v_arch != "universal" and target_arch != "universal" and target_abis <= set(v_arch.split("+")):
                arch_score = 1
            elif target_arch == "universal" and v_arch == "arm64-v8a+armeabi-v7a":
                arch_score = 1
            elif v_type == "BUNDLE":
                arch_score = 2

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
            log_warn(f"[APKMirror] No variant matching architecture '{target_arch}' found", indent=2)
            return None

        sorted_variants = sorted(valid_variants, key=score_variant)
        matched_variant = sorted_variants[0]

        is_bundle = (matched_variant["type"] == "BUNDLE")
        ext = ".apkm" if is_bundle else ".apk"
        dest_path = output_path.parent / f"{output_path.name}{ext}"

        log_info(f"[APKMirror] Fetching variant download page ({matched_variant['type']})...", indent=2)
        v_html = http_client.get_html(matched_variant["href"])
        if not v_html:
            return None

        step_href = None
        if HAS_BS4:
            v_soup = BeautifulSoup(v_html, "html.parser")
            dl_step_btn = v_soup.select_one("a.downloadButton") or v_soup.select_one("a.btn")
            if dl_step_btn and dl_step_btn.get("href"):
                step_href = dl_step_btn["href"]
        else:
            step_m = re.search(r'<a[^>]*class="[^"]*(?:downloadButton|btn)[^"]*"[^>]*href="([^"]+)"', v_html)
            if step_m:
                step_href = step_m.group(1)

        if not step_href:
            log_warn("[APKMirror] Could not find download button on variant page", indent=2)
            return None

        dl_step_url = f"{BASE_URL}{step_href}" if step_href.startswith("/") else step_href
        step_html = http_client.get_html(dl_step_url)
        if not step_html:
            return None

        final_href = None
        if HAS_BS4:
            step_soup = BeautifulSoup(step_html, "html.parser")
            final_link_elem = (
                step_soup.select_one("a#download-link") or
                step_soup.select_one("span > a[rel='nofollow']") or
                step_soup.select_one("a.downloadButton")
            )
            if final_link_elem and final_link_elem.get("href"):
                final_href = final_link_elem["href"]
        else:
            final_m = re.search(r'<a[^>]*id="download-link"[^>]*href="([^"]+)"', step_html) or re.search(r'href="([^"]+)"[^>]*rel="nofollow"', step_html)
            if final_m:
                final_href = final_m.group(1)

        if not final_href:
            log_warn("[APKMirror] Could not find final direct download link", indent=2)
            return None

        final_url = f"{BASE_URL}{final_href}" if final_href.startswith("/") else final_href

        log_info(f"[APKMirror] Downloading payload to {dest_path.name}...", indent=2)
        if http_client.download_file(final_url, dest_path, referer=dl_step_url):
            return dest_path

        return None
