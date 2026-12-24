#!/usr/bin/env python3
"""
Morphe App Builder — Main CLI Orchestrator.
Supports unified all-in-one builds as well as decoupled --download-only and --patch-only workflows.
"""

import argparse
import os
import shutil
import sys
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Tuple

from core.apk import merge_bundle, sign_apk, download_apk_editor, ensure_keystore, check_stock_architecture
from core.config import ConfigError, load_config
from core.github import github_client
from core.java import JavaNotFoundError, find_java
from core.logger import (
    log_info,
    log_success,
    log_warn,
    log_error,
    log_stage,
    log_app_banner,
    log_summary_header,
    annotate_warning,
    group_start,
    group_end,
    Colors
)
from core.models import AppConfig, GeneralConfig, PatchOutcome
from core.release import BUILD_JSON_PATH, LATEST_MD_PATH, RELEASE_MD_PATH, write_release_files
from core.targets import failed, find_prebuilt, get_detail, get_download_settings, get_recipe, is_success, load_app, load_json, save_json, success
from downloaders import get_download_sources_for_app
from downloaders.base import SourceError
from patchers.base import VersionResolutionError
from patchers.morphe import morphe_patcher

ROOT_DIR = Path(__file__).resolve().parent
BUILD_DIR = ROOT_DIR / "build"
DOWNLOADS_DIR = BUILD_DIR / "downloads"
APKS_DIR = DOWNLOADS_DIR / "apks"
CLI_DIR = DOWNLOADS_DIR / "cli"
PATCHES_DIR = DOWNLOADS_DIR / "patches"
OUTPUT_DIR = BUILD_DIR / "output"
# Everything to download. Written before downloading, then updated with the result of every download
DOWNLOAD_TARGETS_PATH = BUILD_DIR / "download_targets.json"
# The recipe and materials of every app in this run. Written before patching, then updated with the result of every APK
BUILD_TARGETS_PATH = BUILD_DIR / "build_targets.json"

# One app in download_targets.json or build_targets.json, and one APK in its "output" list
Target = Dict[str, Any]
Output = Dict[str, Any]

# ABIs from most to least common on devices, used to break ties when arch = "auto" ranks packages
ABI_POPULARITY = ("arm64-v8a", "armeabi-v7a", "x86_64", "x86")


def _auto_arch_rank(label: str) -> Tuple[int, int, Tuple[int, ...]]:
    """
    Sort key for arch = "auto": universal first, then packages covering more ABIs, then the more popular ABIs.
    e.g. universal > arm64-v8a+armeabi-v7a+x86_64 > arm64-v8a+armeabi-v7a > x86+x86_64 > arm64-v8a > armeabi-v7a > x86
    """
    if label == "universal":
        return (0, 0, ())
    abis = label.split("+")
    popularity = sorted(ABI_POPULARITY.index(a) if a in ABI_POPULARITY else len(ABI_POPULARITY) for a in abis)
    return (1, -len(abis), tuple(popularity))


def clean_workspace():
    """Remove downloads, build output, and release files left by a test of the GitHub steps."""
    log_info("Cleaning build artifacts...")
    if BUILD_DIR.is_dir():
        shutil.rmtree(BUILD_DIR, ignore_errors=True)
    for f in (BUILD_JSON_PATH, RELEASE_MD_PATH, LATEST_MD_PATH):
        f.unlink(missing_ok=True)
    log_success("Cleaned build artifacts")


def _get_setting_changes(app: AppConfig, recipe: Dict[str, Any]) -> List[str]:
    """Compare an app's settings in config.toml against its recipe in BUILD.json. Returns what changed."""
    new = get_recipe(app)
    changes: List[str] = []
    for key in dict.fromkeys([*new, *recipe]):
        if key == "output" or new.get(key) == recipe.get(key):
            continue
        label = key.replace("_", " ").replace("cli ", "CLI ")
        if key in ("included_patches", "excluded_patches", "exclusive_patches", "patcher_args", "options"):
            changes.append(f"{label} changed")
        else:
            old_value, new_value = (", ".join(v) if isinstance(v, list) else v or "none" for v in (recipe.get(key), new.get(key)))
            changes.append(f"{label} {old_value} -> {new_value}")
    return changes


def _get_upstream_changes(app: AppConfig, recipe: Dict[str, Any], latest_tags: Dict[Tuple[str, str], str]) -> List[str]:
    """Compare the latest CLI and patches releases against the ones of the last successful build. Returns what is new."""
    outputs = recipe.get("output")
    if not outputs:
        return ["no successful build"]
    changes: List[str] = []
    for kind, source, version in (
        ("cli", app.cli_source, app.cli_version),
        ("patches", app.patches_source, app.patches_version),
    ):
        built_tag = outputs[0].get(f"{kind}_tag", "")
        latest_tag = latest_tags.get((source, version), "")
        if recipe.get(f"{kind}_source") == source and latest_tag and latest_tag != built_tag:
            changes.append(f"{source} {built_tag or 'none'} -> {latest_tag}")
    return changes


def check_updates(config_path: Path, config_only: bool = False) -> int:
    """
    Decide which enabled apps to rebuild by comparing each app against its recipe in BUILD.json: changed settings, a new
    CLI or patches release, or no successful build yet. With config_only, only new apps and changed settings count.
    """
    _, apps = load_config(config_path)
    enabled_apps = [app for app in apps if app.enabled]
    recipes = load_json(BUILD_JSON_PATH)

    log_stage("Checking for Changed Settings" if config_only else "Checking for Upstream Updates")

    latest_tags: Dict[Tuple[str, str], str] = {}
    if not config_only:
        # Look up each (source, release strategy) pair once, CLI sources first
        lookups = list(dict.fromkeys(
            [(app.cli_source, app.cli_version) for app in enabled_apps]
            + [(app.patches_source, app.patches_version) for app in enabled_apps]
        ))
        for idx, (source, version) in enumerate(lookups, 1):
            group_start(f"Check [{idx}/{len(lookups)}]: {source} ({version})")
            latest_tag = (github_client.get_release(source, version) or {}).get("tag_name", "")
            latest_tags[(source, version)] = latest_tag
            if latest_tag:
                log_info(f"Latest release: {latest_tag}", indent=1)
            else:
                # Its apps keep their last build, so say which source that is
                log_warn(f"Could not read the latest release of {source}, so its apps are not checked against it", indent=1)
            group_end()

    reasons_by_app: Dict[str, List[str]] = {}
    for app in enabled_apps:
        recipe = recipes.get(app.name)
        if not isinstance(recipe, dict):
            reasons = ["new app"]
        else:
            reasons = _get_setting_changes(app, recipe)
            if not config_only:
                reasons += _get_upstream_changes(app, recipe, latest_tags)
        if reasons:
            reasons_by_app[app.name] = reasons

    log_summary_header("CHECK SUMMARY")
    if latest_tags:
        print("> Sources")
        for (source, version), latest_tag in latest_tags.items():
            print(f"{source} ({version}): {latest_tag or 'unknown'}")

    if reasons_by_app:
        print("> Apps")
        for name, reasons in reasons_by_app.items():
            print(f"{Colors.YELLOW}[~]{Colors.RESET} {name}: [{' + '.join(reasons)}] -> TO BUILD")
    else:
        print("All apps are up to date")
    print(f"SHOULD_BUILD={1 if reasons_by_app else 0}")
    print(f"APPS_TO_BUILD={','.join(reasons_by_app)}")
    return 0


def resolve_app_version(
    app: AppConfig,
    cli_path: Path,
    patches_path: Path,
    dry_run: bool = False
) -> str:
    """
    Resolve target version for app strictly from the patch bundle (raises VersionResolutionError if it names none):
    1. 'auto': Selects the version that the most patches support, and the newest one if several tie.
    2. 'latest': Always selects the newest version of the app from the patch bundle, even if it does not support all patches.
    3. 'beta': Like 'latest', but also counts versions the patch bundle marks as experimental.
    4. Specific version (e.g. '21.04.223'): Uses the exact pinned version.
    """
    if dry_run:
        return app.version

    # Mode 1, 2 & 3: 'auto', 'latest', or 'beta' (resolved strictly from patch bundle)
    if app.version in ("auto", "latest", "beta"):
        resolved = morphe_patcher.get_compatible_version(
            cli_path=cli_path,
            patches_path=patches_path,
            app_id=app.id,
            mode=app.version
        )
        log_success(f"Resolved version from patch bundle: {resolved}", indent=1)
        return resolved

    # Mode 4: Specific pinned version
    log_info(f"Using version from config.toml: {app.version}", indent=1)
    return app.version


def plan_downloads(apps: List[AppConfig]) -> Dict[str, Any]:
    """
    Turn config.toml into download_targets.json: each CLI and patches file once with the apps it serves, and the stock APKs
    of every app. The outputs are filled in as the downloads finish.
    """
    downloads: Dict[str, Any] = {"cli": [], "patches": [], "apks": {}}
    for kind in ("cli", "patches"):
        entries: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for app in apps:
            source, version = getattr(app, f"{kind}_source"), getattr(app, f"{kind}_version")
            entry = entries.setdefault((source, version), {"source": source, "version": version, "apps": [], "output": {}})
            entry["apps"].append(app.name)
        downloads[kind] = list(entries.values())
    for app in apps:
        downloads["apks"][app.name] = {**get_download_settings(app), "output": []}
    return downloads


def download_prebuilt(kind: str, source: str, version: str, dry_run: bool = False) -> Output:
    """Download one CLI or patches file. Returns its "output" for download_targets.json."""
    if dry_run:
        log_info(f"[DRY-RUN] Would download {source} ({version})", indent=1)
        return {"tag": version, "status": success("dry run"), "file": ""}
    if kind == "cli":
        prebuilt = github_client.download_cli(source, version, CLI_DIR)
    else:
        prebuilt = github_client.download_patches(source, version, PATCHES_DIR)
    if not prebuilt.path:
        return {"tag": prebuilt.tag, "status": failed(prebuilt.error)}
    detail = "reused from an earlier run" if prebuilt.reused else "downloaded from GitHub"
    return {"tag": prebuilt.tag, "status": success(detail), "file": prebuilt.path.name}


def download_stock_apks(app: AppConfig, cli: Output, patches: Output, dry_run: bool = False) -> List[Output]:
    """
    Resolve the app's version and download one stock APK per architecture. Returns the app's "output" list for download_targets.json.
    app.arch is one of:
    - ["auto"]: the best package the source catalog lists (see _auto_arch_rank), or universal without a catalog.
    - ["all"]: every architecture package the source catalog lists.
    - specific archs (e.g. ["universal"] or ["arm64-v8a", "armeabi-v7a"]): exactly those.
    """
    def _fail_all(message: str, version: str = "unknown") -> List[Output]:
        log_error(message[0].upper() + message[1:], indent=1)
        return [{"version": version, "arch": arch, "status": failed(message)} for arch in app.arch]

    for prebuilt in (cli, patches):
        if not is_success(prebuilt):
            return _fail_all(get_detail(prebuilt))

    try:
        version = resolve_app_version(app, CLI_DIR / cli["file"], PATCHES_DIR / patches["file"], dry_run=dry_run)
    except VersionResolutionError as e:
        return _fail_all(str(e))

    if dry_run:
        # No catalog lookup in dry runs: 'auto' and 'all' are shown as a single universal target
        outputs = []
        for arch in ["universal"] if app.arch in (["auto"], ["all"]) else app.arch:
            log_info(f"[DRY-RUN] Would download {_format_target(app.name, version, arch)}", indent=1)
            outputs.append({"version": version, "arch": arch, "status": success("dry run"), "file": f"{_get_stock_apk_stem(app, version, arch)}.apk"})
        return outputs

    sources = get_download_sources_for_app(app)
    if not sources:
        return _fail_all("no download source set in config.toml", version)

    APKS_DIR.mkdir(parents=True, exist_ok=True)

    def _discover_architectures() -> List[str]:
        """Return the architecture packages published for this version by the first source that lists them."""
        for source_name, downloader, src_url in sources:
            log_info(f"Looking for architectures on {source_name}...", indent=1)
            try:
                archs = downloader.get_available_architectures(src_url, version)
            except SourceError as e:
                log_warn(f"Could not read the architectures from {source_name}: {e}", indent=1)
                continue
            if archs:
                log_info(f"Found architectures on {source_name}: {', '.join(archs)}", indent=1)
                return archs
        return []

    def _fetch_package(arch: str) -> Output:
        stem = _get_stock_apk_stem(app, version, arch)

        # Reuse the file of an earlier run, which saves long downloads on local runs (--clean removes it)
        for ext in (".apk", ".apkm", ".xapk"):
            cached_path = APKS_DIR / f"{stem}{ext}"
            if zipfile.is_zipfile(cached_path) and not check_stock_architecture(cached_path, arch):
                log_success(f"Reused {cached_path.name} from an earlier run", indent=1)
                return {"version": version, "arch": arch, "status": success("reused from an earlier run"), "file": cached_path.name}

        for source_name, downloader, src_url in sources:
            log_info(f"Trying {source_name}...", indent=1)
            try:
                downloaded = downloader.download(
                    url=src_url,
                    version=version,
                    arch=arch,
                    dpi=app.dpi,
                    output_path=APKS_DIR / stem,
                    app_id=app.id
                )
            except Exception as e:
                log_warn(f"Could not download from {source_name}: {e}", indent=1)
                continue
            if not downloaded:
                # The source has logged why
                continue
            problem = check_stock_architecture(downloaded, arch)
            if problem:
                log_warn(f"Rejected {downloaded.name} from {source_name}: {problem}", indent=1)
                downloaded.unlink()
                continue
            log_success(f"Downloaded {downloaded.name} from {source_name}", indent=1)
            return {"version": version, "arch": arch, "status": success(f"downloaded from {source_name}"), "file": downloaded.name}
        return {"version": version, "arch": arch, "status": failed("no source had a usable stock APK")}

    archs_to_build = app.arch
    if app.arch == ["auto"]:
        available_archs = _discover_architectures()
        if available_archs:
            archs_to_build = [min(available_archs, key=_auto_arch_rank)]
            log_info(f"Selected architecture: {archs_to_build[0]}", indent=1)
        else:
            # Sources without an architecture catalog (APKPure, Internet Archive, direct) serve one package per version
            archs_to_build = ["universal"]
            log_info("No architecture list found, using universal", indent=1)
    elif app.arch == ["all"]:
        archs_to_build = _discover_architectures()
        if not archs_to_build:
            return _fail_all("no source lists the architectures of this version", version)

    outputs = []
    for arch in archs_to_build:
        log_stage(f"Downloading {_format_target(app.name, version, arch)}")
        outputs.append(_fetch_package(arch))
    return outputs


def download_phase(apps: List[AppConfig], dry_run: bool = False) -> Dict[str, Any]:
    """Download the CLI, patches and stock APKs of all apps. Returns the content of download_targets.json."""
    log_stage("Downloading Prebuilts & Stock APKs")
    downloads = plan_downloads(apps)
    if not dry_run:
        save_json(DOWNLOAD_TARGETS_PATH, downloads)
        log_success(f"Wrote download targets to {DOWNLOAD_TARGETS_PATH.name}")
    total_tasks = len(downloads["apks"]) + 1

    group_start(f"Download [1/{total_tasks}]: Prebuilts")
    if dry_run:
        log_info("[DRY-RUN] Would download APKEditor.jar", indent=1)
    else:
        download_apk_editor()
    for kind in ("cli", "patches"):
        for target in downloads[kind]:
            target["output"] = download_prebuilt(kind, target["source"], target["version"], dry_run)
            if not dry_run:
                save_json(DOWNLOAD_TARGETS_PATH, downloads)
    group_end()

    for idx, (name, target) in enumerate(downloads["apks"].items(), 1):
        app = load_app(name, target)
        group_start(f"Download [{idx + 1}/{total_tasks}]: {name}")
        log_app_banner(idx, len(downloads["apks"]), name, app.id)
        cli, patches = (find_prebuilt(downloads[kind], name)["output"] for kind in ("cli", "patches"))
        target["output"] = download_stock_apks(app, cli, patches, dry_run)
        if not dry_run:
            save_json(DOWNLOAD_TARGETS_PATH, downloads)
        group_end()

    log_summary_header("DOWNLOAD SUMMARY")
    for name, target in downloads["apks"].items():
        _print_app_summary(name, target["output"])
    if not dry_run:
        log_success(f"Added download results to {DOWNLOAD_TARGETS_PATH.name}")
    return downloads


def plan_build(apps: List[AppConfig], downloads: Dict[str, Any]) -> Dict[str, Target]:
    """
    Turn config.toml (the recipes) and download_targets.json (the materials) into build_targets.json. The recipe is what was
    asked for, each output is what one APK is really built from. What could not be downloaded stays in as a failed output.
    """
    build_targets: Dict[str, Target] = {}
    for app in apps:
        if app.name not in downloads["apks"]:
            continue
        cli, patches = (find_prebuilt(downloads[kind], app.name) for kind in ("cli", "patches"))
        download = downloads["apks"][app.name]
        # What was downloaded no longer fits if config.toml now asks for something else
        settings_changed = (
            {key: value for key, value in download.items() if key != "output"} != get_download_settings(app)
            or (cli["source"], cli["version"]) != (app.cli_source, app.cli_version)
            or (patches["source"], patches["version"]) != (app.patches_source, app.patches_version)
        )

        outputs: List[Output] = []
        for stock_apk in download["output"] or [{"version": "unknown", "arch": arch} for arch in download["arch"]]:
            output = {"version": stock_apk["version"], "arch": stock_apk["arch"]}
            for kind, prebuilt in (("cli", cli), ("patches", patches)):
                output[f"{kind}_tag"] = "unknown" if settings_changed else prebuilt["output"].get("tag", "unknown")
                if not settings_changed and "file" in prebuilt["output"]:
                    output[f"{kind}_file"] = prebuilt["output"]["file"]
            if "status" not in stock_apk:
                output["status"] = failed("its download did not finish, run the download again")
            elif not is_success(stock_apk):
                output["status"] = stock_apk["status"]
            elif settings_changed:
                output["status"] = failed("its download settings changed in config.toml, run the download again")
            else:
                output["stock_apk"] = stock_apk["file"]
            outputs.append(output)
        build_targets[app.name] = {**get_recipe(app), "output": outputs}
    return build_targets


def patch_stock_apk(app: AppConfig, general: GeneralConfig, stock_apk_path: Path, cli_path: Path, patches_path: Path, version: str, output_path: Path) -> PatchOutcome:
    """Merge (split bundles only), patch and sign one stock APK. The outcome has an error_message if there is no APK to release."""
    for label, path in (("stock APK", stock_apk_path), ("CLI", cli_path), ("patch bundle", patches_path)):
        if not path.is_file():
            return PatchOutcome(error_message=f"{label} {path.name} is missing, run the download again")
    signing = {
        "keystore_path": ROOT_DIR / general.keystore,
        "keystore_alias": general.keystore_alias,
        "keystore_password": general.keystore_password,
    }

    if stock_apk_path.suffix in (".apkm", ".xapk"):
        bundle_path, stock_apk_path = stock_apk_path, stock_apk_path.with_suffix(".merged.apk")
        # A merged APK older than its bundle belongs to an earlier download
        if not zipfile.is_zipfile(stock_apk_path) or stock_apk_path.stat().st_mtime < bundle_path.stat().st_mtime:
            log_info(f"Merging split bundle {bundle_path.name}...", indent=1)
            if not merge_bundle(bundle_path=bundle_path, output_path=stock_apk_path, **signing):
                return PatchOutcome(error_message="could not merge the split bundle")

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    temp_patched_path = BUILD_DIR / f"patched_{output_path.name}"
    try:
        log_info("Applying patches...", indent=1)
        outcome = morphe_patcher.patch(
            cli_path=cli_path,
            patches_path=patches_path,
            stock_apk_path=stock_apk_path,
            output_path=temp_patched_path,
            app_config=app,
            version=version,
            **signing
        )
        if not outcome.error_message:
            log_info("Signing APK...", indent=1)
            if sign_apk(apk_path=temp_patched_path, output_path=output_path, **signing):
                log_success(f"Built {output_path.name}", indent=1)
            else:
                outcome.error_message = "could not sign the APK"
        return outcome
    finally:
        temp_patched_path.unlink(missing_ok=True)


def patch_phase(apps: List[AppConfig], general: GeneralConfig, downloads: Dict[str, Any], dry_run: bool = False) -> Dict[str, Target]:
    """Patch and sign every downloaded stock APK. Returns the content of build_targets.json."""
    log_stage("Patching & Signing APKs")
    if dry_run:
        if not (ROOT_DIR / general.keystore).is_file():
            log_info(f"[DRY-RUN] Would generate {general.keystore}")
    else:
        _prepare_keystore(general)

    build_targets = plan_build(apps, downloads)
    if not dry_run:
        save_json(BUILD_TARGETS_PATH, build_targets)
        log_success(f"Wrote build targets to {BUILD_TARGETS_PATH.name}")

    left_out: List[Tuple[str, str]] = []
    for idx, (name, target) in enumerate(build_targets.items(), 1):
        app = load_app(name, target)
        group_start(f"Patch [{idx}/{len(build_targets)}]: {name}")
        log_app_banner(idx, len(build_targets), name, app.id)

        for output in target["output"]:
            label = _format_target(name, output["version"], output["arch"])
            if "status" in output:
                log_warn(f"Skipped {label}: {get_detail(output)}", indent=1)
                continue

            log_stage(f"Patching {label}")
            output_path = OUTPUT_DIR / _format_apk_name(name, output["version"], output["arch"], app.patches_source)
            if dry_run:
                log_info(f"[DRY-RUN] Would patch {label}", indent=1)
                output.update(status=success("dry run"), file=output_path.name)
                continue

            outcome = patch_stock_apk(
                app, general, APKS_DIR / output["stock_apk"], CLI_DIR / output["cli_file"], PATCHES_DIR / output["patches_file"], output["version"], output_path
            )
            if outcome.error_message:
                output["status"] = failed(outcome.error_message)
            else:
                detail = f"{len(outcome.applied_patches)} patch{'' if len(outcome.applied_patches) == 1 else 'es'} applied"
                if outcome.failed_patches:
                    detail += f", {len(outcome.failed_patches)} failed: {', '.join(outcome.failed_patches)}"
                    left_out.append((label, ", ".join(outcome.failed_patches)))
                output.update(status=success(detail), file=output_path.name)
            save_json(BUILD_TARGETS_PATH, build_targets)
        group_end()

    log_summary_header("PATCH SUMMARY")
    for name, target in build_targets.items():
        _print_app_summary(name, target["output"], _format_patch_recipe(target, general))
    for label, patch_names in left_out:
        log_warn(f"{label} was built without patches that failed: {patch_names}")
        annotate_warning(f"{label} was built without patches that failed", patch_names)
    if not dry_run:
        log_success(f"Added build results to {BUILD_TARGETS_PATH.name}")
    return build_targets


def _prepare_keystore(general: GeneralConfig) -> None:
    """Create the keystore if there is none. Stops the build if that fails, since every later step signs with it."""
    keystore_path = ROOT_DIR / general.keystore
    if keystore_path.is_file() and keystore_path.stat().st_size > 0:
        # A copy in the output folder means the keystore is new, so drop the one of an earlier run
        for stale_path in (OUTPUT_DIR / keystore_path.name, OUTPUT_DIR / f"{keystore_path.stem}.zip"):
            stale_path.unlink(missing_ok=True)
    if not ensure_keystore(
        keystore_path=keystore_path,
        keystore_alias=general.keystore_alias,
        keystore_password=general.keystore_password,
        output_dir=OUTPUT_DIR,
    ):
        sys.exit(1)


def _format_version(version: str) -> str:
    """Put a 'v' before a version number. Words stay as they are: 'unknown', or 'auto' in a dry run."""
    return f"v{version}" if version[:1].isdigit() else version


def _format_target(name: str, version: str, arch: str) -> str:
    """Name one APK in the log, e.g. 'YouTube v21.35.448' or 'YouTube-Music v9.35.54 (arm64-v8a)'. Universal runs on every device, so it is left out."""
    return f"{name} {_format_version(version)}" + ("" if arch == "universal" else f" ({arch})")


def _get_stock_apk_stem(app: AppConfig, version: str, arch: str) -> str:
    """File name of a stock APK without its extension. It holds every setting that picks the file, so an earlier download is only reused for the same ones."""
    return "_".join(part for part in (app.id, version, arch, app.dpi) if part)


def _get_patch_maker(patches_source: str) -> str:
    """Return the GitHub owner of a patches repository (e.g. 'MorpheApp' for 'MorpheApp/morphe-patches')."""
    return patches_source.split("/", 1)[0]


def _format_apk_name(name: str, version: str, arch: str, patches_source: str) -> str:
    """Build the release APK file name: {app-name}_v{version}_{arch}_{patch-maker}.apk, where patch-maker is the GitHub owner of the patches repository. Universal builds omit the arch.
    Combined archs such as 'arm64-v8a+armeabi-v7a' use '-' instead of '+', since GitHub renames release assets with '+' and the download links would break."""
    arch_part = "" if arch == "universal" else f"_{arch.replace('+', '-')}"
    return f"{name}_{_format_version(version)}{arch_part}_{_get_patch_maker(patches_source)}.apk"


def _format_patch_recipe(target: Target, general: GeneralConfig) -> str:
    """Format patch recipe string for PATCH SUMMARY, omitting CLI if using default CLI."""
    output = target["output"][0]
    patches = f"{target['patches_source']} {output['patches_tag']}"
    is_default_cli = (target["cli_source"], target.get("cli_version", "latest")) == (general.default_cli_source, general.default_cli_version)
    return patches if is_default_cli else f"{target['cli_source']} {output['cli_tag']} + {patches}"


def _print_app_summary(name: str, outputs: List[Output], recipe: str = "") -> None:
    """Print one app of the download or patch summary: '[✓] {app}: {version} [{recipe}] -> {file}', with the arch before each file if there are several."""
    succeeded = [is_success(output) for output in outputs]
    if all(succeeded):
        icon = f"{Colors.GREEN}[✓]{Colors.RESET}"
    elif any(succeeded):
        icon = f"{Colors.YELLOW}[▲]{Colors.RESET}"
    else:
        icon = f"{Colors.RED}[✗]{Colors.RESET}"
    results = [
        (f"({output['arch']}) " if len(outputs) > 1 else "") + (output["file"] if ok else f"FAILED ({get_detail(output)})")
        for output, ok in zip(outputs, succeeded)
    ]
    print(f"{icon} {name}: {_format_version(outputs[0]['version'])}{f' [{recipe}]' if recipe else ''} -> {'; '.join(results)}", flush=True)


def _annotate_failures(targets: Dict[str, Target]) -> None:
    for name, target in targets.items():
        for output in target["output"]:
            if not is_success(output):
                annotate_warning(f"{name} failed", f"{_format_target(name, output['version'], output['arch'])}: {get_detail(output)}")


def _has_success(targets: Dict[str, Target]) -> bool:
    return any(is_success(output) for target in targets.values() for output in target["output"])


def main() -> int:
    parser = argparse.ArgumentParser(description="Morphe App Builder")
    parser.add_argument("-c", "--config", default="config.toml", help="Path to config.toml")
    parser.add_argument("-a", "--app", help="Build or download only specific apps by section name or package ID (comma-separated)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--download-only", action="store_true", help="Download prebuilts and stock APKs only")
    mode.add_argument("--patch-only", action="store_true", help="Patch and sign pre-downloaded APKs only")
    mode.add_argument("--check-updates", action="store_true", help="List the apps to rebuild: new CLI or patches release, changed settings, or no successful build")
    mode.add_argument("--check-config", action="store_true", help="List the apps to rebuild: new apps and changed settings only")
    mode.add_argument("--clean", action="store_true", help="Remove build/, BUILD.json, RELEASE.md and LATEST.md")
    parser.add_argument("--dry-run", action="store_true", help="Inspect execution plan without downloading or patching")
    args = parser.parse_args()

    if args.clean:
        clean_workspace()
        return 0

    # A relative path is looked up from the current folder first, then from the repository
    config_path = Path(args.config) if Path(args.config).is_file() else ROOT_DIR / args.config
    if args.check_updates or args.check_config:
        return check_updates(config_path, config_only=args.check_config)

    general, all_apps = load_config(config_path)
    apps = all_apps

    # Filter apps if --app specified (supports comma-separated list)
    if args.app:
        target_names = {x.strip().lower() for x in args.app.split(",") if x.strip()}
        unknown_names = target_names - {app.name.lower() for app in apps} - {app.id.lower() for app in apps}
        if unknown_names or not target_names:
            log_error(f"Not in {config_path.name}: {', '.join(sorted(unknown_names)) or repr(args.app)}. Available: {', '.join(app.name for app in apps)}")
            return 1
        apps = [app for app in apps if app.name.lower() in target_names or app.id.lower() in target_names]
        for app in apps:
            if not app.enabled:
                log_warn(f"Skipped {app.name}: it is turned off in {config_path.name}")

    enabled_apps = [app for app in apps if app.enabled]
    if not enabled_apps:
        log_warn(f"Nothing to build: every chosen app is turned off in {config_path.name}" if args.app else f"Nothing to build: every app is turned off in {config_path.name}")
        return 0

    # Every step from reading the patch bundle to signing needs Java, so check before the long downloads
    if not args.dry_run:
        find_java()

    if args.patch_only:
        downloads = load_json(DOWNLOAD_TARGETS_PATH)
        if not any(app.name in downloads.get("apks", {}) for app in enabled_apps):
            log_error("Nothing is downloaded yet. Run with --download-only first, or without flags")
            return 1
    else:
        downloads = download_phase(enabled_apps, args.dry_run)
        if not _has_success(downloads["apks"]):
            # There is no patch phase to report these
            _annotate_failures(downloads["apks"])
            return 1
        if args.download_only:
            return 0

    build_targets = patch_phase(enabled_apps, general, downloads, args.dry_run)
    _annotate_failures(build_targets)
    release_tag = os.environ.get("RELEASE_TAG", "").strip()
    if release_tag and not args.dry_run:
        write_release_files(build_targets, all_apps, release_tag)
    return 0 if _has_success(build_targets) else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ConfigError, JavaNotFoundError) as e:
        log_error(str(e))
        sys.exit(1)
    except KeyboardInterrupt:
        log_warn("Stopped")
        sys.exit(130)
