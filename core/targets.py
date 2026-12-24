#!/usr/bin/env python3
"""
Shape of the two target files. Each is a todo list made from config.toml, then a tracker of the results:
download_targets.json (what to fetch and from where) and build_targets.json (the recipe and materials of every app).
A step works only from its own file. See "Directory Layout" in AGENTS.md for an example of each.
"""

import json
from dataclasses import fields
from pathlib import Path
from typing import Any, Dict

from core.logger import log_warn
from core.models import AppConfig

# Settings that decide what an APK looks like, in config.toml order. The first group is always written, the rest only when set.
RECIPE_KEYS = ("id", "version", "arch", "cli_source", "patches_source")
OPTIONAL_RECIPE_KEYS = (
    "dpi", "cli_version", "patches_version", "exclusive_patches", "included_patches", "excluded_patches", "patcher_args", "options",
)


# Settings needed to fetch a stock APK. The first group is always written, the rest only when set.
DOWNLOAD_KEYS = ("id", "version", "arch")
OPTIONAL_DOWNLOAD_KEYS = ("dpi", "apkmirror_url", "apkpure_url", "ia_url", "direct_url")


def _pick_settings(app: AppConfig, keys: tuple[str, ...], optional_keys: tuple[str, ...]) -> Dict[str, Any]:
    defaults = AppConfig(name="", id="")
    settings = {key: getattr(app, key) for key in keys}
    settings.update({key: getattr(app, key) for key in optional_keys if getattr(app, key) != getattr(defaults, key)})
    return settings


def get_download_settings(app: AppConfig) -> Dict[str, Any]:
    """What to fetch for the app and where from, for download_targets.json."""
    return _pick_settings(app, DOWNLOAD_KEYS, OPTIONAL_DOWNLOAD_KEYS)


def get_recipe(app: AppConfig) -> Dict[str, Any]:
    """The app's build settings. A push to config.toml rebuilds an app when these differ from its recipe in BUILD.json."""
    return _pick_settings(app, RECIPE_KEYS, OPTIONAL_RECIPE_KEYS)


def load_app(name: str, target: Dict[str, Any]) -> AppConfig:
    """The app as one of the target files describes it. Settings the file does not hold keep their defaults."""
    return AppConfig(name=name, **{f.name: target[f.name] for f in fields(AppConfig) if f.name in target})


def success(detail: str) -> str:
    return f"success - {detail}"


def failed(detail: str) -> str:
    return f"failed - {detail}"


def is_success(output: Dict[str, Any]) -> bool:
    """Whether this output has its file. An output without a status has not been built yet."""
    return output.get("status", "").split(" ", 1)[0] == "success"


def get_detail(output: Dict[str, Any]) -> str:
    return output.get("status", "").partition(" - ")[2]


def find_prebuilt(entries: list[Dict[str, Any]], app_name: str) -> Dict[str, Any]:
    """The CLI or patches entry of download_targets.json that serves this app."""
    return next(entry for entry in entries if app_name in entry["apps"])


def save_json(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def load_json(path: Path) -> Dict[str, Any]:
    """Read a target file or BUILD.json. A missing or unreadable file counts as empty."""
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        log_warn(f"Could not read {path.name}: {e}")
        return {}
    return data if isinstance(data, dict) else {}
