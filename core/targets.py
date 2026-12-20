#!/usr/bin/env python3
"""
Shape of the two target files: download_targets.json (what we asked for and what we got) and build_targets.json
(the recipe of every app and its result). See "Directory Layout" in AGENTS.md for an example of each.
"""

import json
from pathlib import Path
from typing import Any, Dict, Optional

from core.logger import log_warn
from core.models import AppConfig

# Settings that decide what an APK looks like, in config.toml order. The first group is always written, the rest only when set.
RECIPE_KEYS = ("id", "version", "arch", "cli_source", "patches_source")
OPTIONAL_RECIPE_KEYS = (
    "dpi", "cli_version", "patches_version", "exclusive_patches", "included_patches", "excluded_patches", "patcher_args", "options",
)


def get_recipe(app: AppConfig) -> Dict[str, Any]:
    """The app's build settings. A push to config.toml rebuilds an app when these differ from its recipe in BUILD.json."""
    defaults = AppConfig(name="", id="")
    recipe = {key: getattr(app, key) for key in RECIPE_KEYS}
    recipe.update({key: getattr(app, key) for key in OPTIONAL_RECIPE_KEYS if getattr(app, key) != getattr(defaults, key)})
    return recipe


def success(detail: str) -> str:
    return f"success - {detail}"


def failed(detail: str) -> str:
    return f"failed - {detail}"


def is_success(output: Dict[str, Any]) -> bool:
    """Whether this output has its file. An output without a status has not been built yet."""
    return output.get("status", "").split(" ", 1)[0] == "success"


def get_detail(output: Dict[str, Any]) -> str:
    return output.get("status", "").partition(" - ")[2]


def find_prebuilt(entries: list[Dict[str, Any]], source: str, version: str) -> Optional[Dict[str, Any]]:
    """The output of one CLI or patches request in download_targets.json. None if it was never asked for."""
    return next((e["output"] for e in entries if (e["source"], e["version"]) == (source, version)), None)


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
