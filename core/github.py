#!/usr/bin/env python3
"""
GitHub API client for discovering and downloading releases and prebuilt binaries.
"""

import os
import shutil
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

import requests

from core.logger import log_info, log_success, log_warn, log_error

GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")

@dataclass
class Prebuilt:
    """A downloaded CLI or patches file. error is set if there is none."""
    tag: str = "unknown"
    path: Optional[Path] = None
    reused: bool = False
    error: str = ""

class GitHubClient:
    def __init__(self):
        self.headers = {
            "Accept": "application/vnd.github.v3+json",
            "User-Agent": "Morphe-App-Builder",
        }
        if GITHUB_TOKEN:
            self.headers["Authorization"] = f"token {GITHUB_TOKEN}"

        self.session = requests.Session()
        self.session.headers.update(self.headers)

    def _get_json(self, url: str) -> Optional[Any]:
        try:
            r = self.session.get(url, timeout=15)
            if r.status_code == 200:
                return r.json()
            self._log_api_error(url, r.status_code, r.headers.get("X-RateLimit-Remaining"))
        except Exception as e:
            log_warn(f"Could not reach {url}: {e}", indent=1)
        return None

    def _log_api_error(self, url: str, status: int, rate_limit_remaining: Optional[str]) -> None:
        """Explain a failed API call. A 404 is not logged: it is the normal answer for a release or tag that does not exist."""
        if status in (403, 429) and rate_limit_remaining == "0":
            hint = "" if GITHUB_TOKEN else ". Set GITHUB_TOKEN or GH_TOKEN to raise the limit from 60 to 5000 requests per hour"
            log_warn(f"GitHub API rate limit reached{hint}", indent=1)
        elif status == 401:
            log_warn("GitHub rejected the token in GITHUB_TOKEN or GH_TOKEN (HTTP 401)", indent=1)
        elif status != 404:
            log_warn(f"{url} returned HTTP {status}", indent=1)

    def _list_releases(self, repo: str) -> list[dict]:
        """Published releases, newest first. Drafts show up for tokens with write access, so drop them."""
        releases = self._get_json(f"https://api.github.com/repos/{repo}/releases")
        return [rel for rel in releases if not rel.get("draft")] if isinstance(releases, list) else []

    def get_release(self, repo: str, tag: str = "latest") -> Optional[dict]:
        api_url = f"https://api.github.com/repos/{repo}/releases"
        if tag == "latest":
            data = self._get_json(f"{api_url}/latest")
            if data:
                return data
            releases = self._list_releases(repo)
            if releases:
                for rel in releases:
                    if not rel.get("prerelease"):
                        return rel
                return releases[0]
        elif tag == "beta":
            releases = self._list_releases(repo)
            if releases:
                return releases[0]
            data = self._get_json(f"{api_url}/latest")
            if data:
                return data
        else:
            data = self._get_json(f"{api_url}/tags/{tag}")
            if data:
                return data
            if tag.startswith("v"):
                return self._get_json(f"{api_url}/tags/{tag[1:]}")
            else:
                return self._get_json(f"{api_url}/tags/v{tag}")

        return None

    def download_asset(self, asset: dict, output_path: Path) -> bool:
        # Every asset we use is a ZIP container (.jar, .mpp), so a cut-off or wrong file is easy to spot
        if zipfile.is_zipfile(output_path):
            return True

        output_path.parent.mkdir(parents=True, exist_ok=True)
        download_url = asset.get("browser_download_url") or asset.get("url")
        if not download_url:
            return False

        headers = dict(self.headers)
        if "api.github.com" in download_url and GITHUB_TOKEN:
            headers["Accept"] = "application/octet-stream"

        log_info(f"Downloading {output_path.name}...", indent=1)
        tmp_path = output_path.with_suffix(f"{output_path.suffix}.tmp")
        try:
            with self.session.get(download_url, headers=headers, stream=True, timeout=60) as r:
                if r.status_code != 200:
                    log_error(f"Could not download {output_path.name}: HTTP {r.status_code}", indent=1)
                    return False
                with open(tmp_path, "wb") as f:
                    for chunk in r.iter_content(chunk_size=65536):
                        f.write(chunk)
            if zipfile.is_zipfile(tmp_path):
                shutil.move(str(tmp_path), str(output_path))
                return True
            log_error(f"Could not download {output_path.name}: the file is incomplete or of the wrong type", indent=1)
        except Exception as e:
            log_error(f"Could not download {output_path.name}: {e}", indent=1)
        finally:
            if tmp_path.is_file():
                tmp_path.unlink(missing_ok=True)

        return False

    def download_cli(self, source: str, version: str, output_dir: Path) -> Prebuilt:
        def is_cli(name: str) -> bool:
            return name.endswith(".jar") and not name.endswith(("-sources.jar", "-javadoc.jar")) and ("desktop" in name or "cli" in name)
        return self._download_prebuilt("CLI", source, version, output_dir, is_cli)

    def download_patches(self, source: str, version: str, output_dir: Path) -> Prebuilt:
        def is_patches(name: str) -> bool:
            return name.endswith(".mpp") or (name.endswith(".jar") and "patches" in name)
        return self._download_prebuilt("patches", source, version, output_dir, is_patches)

    def _download_prebuilt(self, label: str, source: str, version: str, output_dir: Path, is_asset: Callable[[str], bool]) -> Prebuilt:
        """Download the CLI or patches file of a release to {owner}_{repo}_{tag}.{ext}. A file from an earlier run is reused."""
        release = self.get_release(source, version)
        if not release:
            log_error(f"No {label} release for {source} ({version})", indent=1)
            return Prebuilt(error=f"no {label} release for {source} ({version})")

        tag = release.get("tag_name", "")
        asset = next((a for a in release.get("assets", []) if is_asset(a.get("name", "").lower())), None)
        if not asset:
            log_error(f"No {label} file in {source} {tag}", indent=1)
            return Prebuilt(tag=tag, error=f"no {label} file in {source} {tag}")

        path = output_dir / f"{source.replace('/', '_')}_{tag}{Path(asset['name']).suffix.lower()}"
        reused = zipfile.is_zipfile(path)
        if not self.download_asset(asset, path):
            return Prebuilt(tag=tag, error=f"could not download {path.name}")
        log_success(f"Reused {path.name} from an earlier run" if reused else f"Downloaded {path.name} from GitHub", indent=1)
        return Prebuilt(tag=tag, path=path, reused=reused)

github_client = GitHubClient()
