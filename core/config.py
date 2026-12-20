#!/usr/bin/env python3
"""
Configuration loader and validator for config.toml using native tomllib.
"""

import difflib
import shlex
import sys
from pathlib import Path
from typing import Any, Tuple

from core.logger import log_error, log_warn
from core.models import AppConfig, GeneralConfig

try:
    import tomllib
except ImportError:
    try:
        import tomli as tomllib
    except ImportError:
        log_error("Python 3.11+ is required, or install tomli")
        sys.exit(1)

GENERAL_KEYS = {
    "keystore", "keystore_alias", "keystore_password",
    "default_cli_source", "default_cli_version", "default_patches_source", "default_patches_version",
}
APP_KEYS = {
    "enabled", "id", "version", "arch", "dpi",
    "apkmirror_url", "apkpure_url", "ia_url", "direct_url",
    "cli_source", "cli_version", "patches_source", "patches_version",
    "exclusive_patches", "included_patches", "excluded_patches", "patcher_args", "options",
}

class ConfigError(ValueError):
    """config.toml holds a value the builder cannot use."""

def _warn_unknown_keys(section_name: str, section_data: dict[str, Any], known_keys: set[str]) -> None:
    """A misspelled key would otherwise be ignored without a word, such as 'exclude_patches'."""
    for key in section_data.keys() - known_keys:
        similar = difflib.get_close_matches(key, known_keys, n=1)
        log_warn(f"[{section_name}] Unknown setting '{key}' is ignored" + (f", did you mean '{similar[0]}'?" if similar else ""))

def _get_bool(section_name: str, section_data: dict[str, Any], key: str, default: bool) -> bool:
    """Read a true/false setting. A quoted "false" is an error, since Python would count it as true."""
    value = section_data.get(key, default)
    if not isinstance(value, bool):
        raise ConfigError(f"[{section_name}] '{key}' must be true or false without quotes, not {value!r}")
    return value

def _parse_patches_list(raw: Any) -> list[str]:
    """Parse patch lists into a clean list of strings."""
    if isinstance(raw, list):
        return [str(p).strip() for p in raw if str(p).strip()]
    if isinstance(raw, str) and raw.strip():
        return [raw.strip()]
    return []

def _normalize_arch(section_name: str, raw: Any) -> list[str]:
    """Normalize arch option to a list of target architectures. 'all' and 'auto' are modes and replace any other entries."""
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        raise ConfigError(f"[{section_name}] 'arch' must be text or a list, not {raw!r}")
    archs = list(dict.fromkeys(str(a).strip() for a in raw if str(a).strip()))
    for mode in ("all", "auto"):
        if mode in archs:
            return [mode]
    return archs or ["auto"]

def load_config(config_path: Path) -> Tuple[GeneralConfig, list[AppConfig]]:
    if not config_path.is_file():
        raise ConfigError(f"Could not find {config_path}")

    with open(config_path, "rb") as f:
        try:
            data = tomllib.load(f)
        except tomllib.TOMLDecodeError as e:
            raise ConfigError(f"{config_path.name} is not valid TOML: {e}") from e

    # General configuration
    gen_data = data.get("general", {})
    _warn_unknown_keys("general", gen_data, GENERAL_KEYS)
    general = GeneralConfig(
        keystore=gen_data.get("keystore", "keystore.keystore"),
        keystore_alias=gen_data.get("keystore_alias", "vietanhbui2000"),
        keystore_password=gen_data.get("keystore_password", "1234567890"),
        default_cli_source=gen_data.get("default_cli_source", "MorpheApp/morphe-desktop"),
        default_cli_version=gen_data.get("default_cli_version", "latest"),
        default_patches_source=gen_data.get("default_patches_source", "MorpheApp/morphe-patches"),
        default_patches_version=gen_data.get("default_patches_version", "latest"),
    )

    apps: list[AppConfig] = []
    for section_name, section_data in data.items():
        if section_name == "general" or not isinstance(section_data, dict):
            continue

        while isinstance(section_data, dict) and "id" not in section_data and len(section_data) == 1:
            nested_k, nested_v = next(iter(section_data.items()))
            if isinstance(nested_v, dict):
                section_name = f"{section_name}.{nested_k}"
                section_data = nested_v
            else:
                break

        _warn_unknown_keys(section_name, section_data, APP_KEYS)
        enabled = _get_bool(section_name, section_data, "enabled", True)
        app_id = section_data.get("id", "")
        if not app_id:
            raise ConfigError(f"[{section_name}] 'id' is required (the Android package name)")
        version = section_data.get("version", "auto")
        arch = _normalize_arch(section_name, section_data.get("arch", "auto"))
        dpi = section_data.get("dpi", "")

        # URLs & Sources
        apkmirror_url = section_data.get("apkmirror_url")
        apkpure_url = section_data.get("apkpure_url")
        ia_url = section_data.get("ia_url")
        direct_url = section_data.get("direct_url")

        # Patcher Overrides
        cli_source = section_data.get("cli_source", general.default_cli_source)
        cli_version = section_data.get("cli_version", general.default_cli_version)
        patches_source = section_data.get("patches_source", general.default_patches_source)
        patches_version = section_data.get("patches_version", general.default_patches_version)

        exclusive_patches = _get_bool(section_name, section_data, "exclusive_patches", False)
        included_patches = _parse_patches_list(section_data.get("included_patches", []))
        excluded_patches = _parse_patches_list(section_data.get("excluded_patches", []))
        patcher_args = str(section_data.get("patcher_args", ""))
        try:
            shlex.split(patcher_args)
        except ValueError as e:
            raise ConfigError(f"[{section_name}] Could not read 'patcher_args': {e}") from e

        options = section_data.get("options", {})
        if not isinstance(options, dict):
            options = {}

        app_config = AppConfig(
            name=section_name,
            id=app_id,
            enabled=enabled,
            version=str(version),
            arch=arch,
            dpi=str(dpi),
            apkmirror_url=apkmirror_url,
            apkpure_url=apkpure_url,
            ia_url=ia_url,
            direct_url=direct_url,
            cli_source=cli_source,
            cli_version=cli_version,
            patches_source=patches_source,
            patches_version=patches_version,
            exclusive_patches=exclusive_patches,
            included_patches=included_patches,
            excluded_patches=excluded_patches,
            patcher_args=patcher_args,
            options=options,
        )
        apps.append(app_config)

    return general, apps
