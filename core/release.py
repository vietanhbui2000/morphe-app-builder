#!/usr/bin/env python3
"""
GitHub release files: BUILD.json (last good build of every app), RELEASE.md (this release) and LATEST.md (pinned release).
Only GitHub Actions needs them, so build.py calls write_release_files only when RELEASE_TAG is set.
"""

import os
from pathlib import Path
from typing import Any, Dict, List, Tuple

from core.logger import log_success
from core.models import AppConfig
from core.targets import get_recipe, is_success, load_json, save_json

ROOT_DIR = Path(__file__).resolve().parent.parent
BUILD_JSON_PATH = ROOT_DIR / "BUILD.json"
RELEASE_MD_PATH = ROOT_DIR / "RELEASE.md"
LATEST_MD_PATH = ROOT_DIR / "LATEST.md"


def write_release_files(build_targets: Dict[str, Dict[str, Any]], apps: List[AppConfig], release_tag: str) -> None:
    """Write the three files from the results of this run and the BUILD.json of the run before it."""
    recipes = _update_recipes(load_json(BUILD_JSON_PATH), build_targets, apps, release_tag)
    save_json(BUILD_JSON_PATH, recipes)
    log_success(f"Wrote build recipes to {BUILD_JSON_PATH.name}")

    # Current release: every app with at least one APK in this run
    built_now = {}
    for name, target in build_targets.items():
        outputs = [{**output, "release": release_tag} for output in target["output"] if is_success(output)]
        if outputs:
            built_now[name] = {**target, "output": outputs}
    _write_release_notes(RELEASE_MD_PATH, built_now)
    log_success(f"Wrote current release notes to {RELEASE_MD_PATH.name}")

    # Pinned release: the last good build of every app
    _write_release_notes(LATEST_MD_PATH, {name: recipe for name, recipe in recipes.items() if recipe["output"]})
    log_success(f"Wrote pinned release notes to {LATEST_MD_PATH.name}")


def _update_recipes(
    old_recipes: Dict[str, Any],
    build_targets: Dict[str, Dict[str, Any]],
    apps: List[AppConfig],
    release_tag: str,
) -> Dict[str, Dict[str, Any]]:
    """
    Return the new BUILD.json, in config order. An entry only changes when all outputs of its app succeed, so a failed app
    keeps its working links and its old settings, and the next check retries it. An app that never built gets no output.
    Apps that were turned off or removed from the config keep their entry until their release is cleaned up.
    """
    recipes: Dict[str, Dict[str, Any]] = {}
    enabled_apps = {app.name: app for app in apps if app.enabled}
    for name in dict.fromkeys([*(app.name for app in apps), *old_recipes]):
        target = build_targets.get(name)
        old_recipe = old_recipes.get(name)
        has_old_output = isinstance(old_recipe, dict) and bool(old_recipe.get("output"))
        if name not in enabled_apps:
            if has_old_output and _is_still_released(old_recipe):
                recipes[name] = old_recipe
        elif target and target["output"] and all(is_success(output) for output in target["output"]):
            # The recipe and what was released. The materials (cli_file, patches_file, stock_apk) and the status only matter to the build
            recipe = {key: value for key, value in target.items() if key not in ("cli_file", "patches_file")}
            recipe["output"] = [
                {"version": output["version"], "arch": output["arch"], "release": release_tag, "file": output["file"]} for output in target["output"]
            ]
            recipes[name] = recipe
        elif has_old_output:
            recipes[name] = old_recipe
        elif target:
            recipes[name] = {**get_recipe(enabled_apps[name]), "output": []}
        elif isinstance(old_recipe, dict):
            recipes[name] = old_recipe
    return recipes


def _is_still_released(recipe: Dict[str, Any]) -> bool:
    """
    Whether the last build of a turned-off app can still be downloaded. RECENT_RELEASES (set by build.yml) lists the older
    releases that survive this run's cleanup. It is empty when there are none yet, and then nothing is cleaned up.
    """
    recent_releases = os.environ.get("RECENT_RELEASES", "").split()
    return not recent_releases or recipe["output"][0].get("release") in recent_releases


def _format_app_line(name: str, recipe: Dict[str, Any]) -> str:
    """
    One app of the release notes, e.g. 'YouTube: v21.30.216 [`MorpheApp`] [↓](url)' or
    'YouTube-Music: v9.30.53 [`MorpheApp`] (arm64-v8a) [↓](url); (x86) [↓](url)'.
    """
    outputs = recipe["output"]
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    links = []
    for output in outputs:
        arch_prefix = f"({output['arch']}) " if len(outputs) > 1 or output["arch"] != "universal" else ""
        links.append(f"{arch_prefix}[↓](https://github.com/{repo}/releases/download/{output['release']}/{output['file']})")
    patch_maker = recipe["patches_source"].split("/", 1)[0]
    return f"{name}: v{outputs[0]['version'].removeprefix('v')} [`{patch_maker}`] {'; '.join(links)}  "


def _get_sources(recipes: Dict[str, Dict[str, Any]]) -> Dict[str, str]:
    """{source: tag} in app order. Where apps were built against different tags of one source, the newest build's tag wins."""
    newest: Dict[str, Tuple[str, str]] = {}
    for recipe in recipes.values():
        release = recipe["output"][0]["release"]
        for kind in ("cli", "patches"):
            source, build = recipe[f"{kind}_source"], (release, recipe[f"{kind}_tag"])
            if source not in newest or build[0] > newest[source][0]:
                newest[source] = build
    return {source: tag for source, (_, tag) in newest.items()}


def _write_release_notes(path: Path, recipes: Dict[str, Dict[str, Any]]) -> None:
    """Write a release notes file: the Apps section with the MicroG hint, then the Sources section."""
    sections = []
    if recipes:
        sections.append("## Apps\n\n" + "\n".join(_format_app_line(name, recipe) for name, recipe in recipes.items()))
        sections.append(
            "ℹ Install [MicroG ↗](https://github.com/MorpheApp/MicroG-RE/releases/latest) "
            "to enable Google account authentication and services for Morphe apps."
        )
        sections.append("## Sources\n\n" + "\n".join(
            f"{source}: [{tag}](https://github.com/{source}/releases/tag/{tag})  " for source, tag in _get_sources(recipes).items()
        ))
    path.write_text("\n\n".join(sections) + ("\n" if sections else ""), encoding="utf-8")
