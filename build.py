#!/usr/bin/env python3
"""
Morphe App Builder — Main CLI Orchestrator.
Supports unified all-in-one builds as well as decoupled --download-only and --patch-only workflows.
"""

import argparse
import json
import os
import shutil
import subprocess
from dataclasses import asdict
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from core.apk import merge_bundle, sign_apk, ensure_apk_editor, ensure_keystore
from core.config import load_config
from core.github import github_client
from core.logger import (
    log_info,
    log_success,
    log_warn,
    log_error,
    log_stage,
    log_app_banner,
    group_start,
    group_end,
    Colors
)
from core.models import AppConfig, BuildResult, GeneralConfig
from downloaders import get_download_sources_for_app
from patchers.morphe import morphe_patcher

ROOT_DIR = Path(__file__).resolve().parent
TEMP_DIR = ROOT_DIR / "temp"
OUTPUT_DIR = ROOT_DIR / "output"
DOWNLOADS_DIR = TEMP_DIR / "downloads"
APKS_DIR = DOWNLOADS_DIR / "apks"
CLI_DIR = DOWNLOADS_DIR / "cli"
PATCHES_DIR = DOWNLOADS_DIR / "patches"
MANIFEST_PATH = DOWNLOADS_DIR / "targets_manifest.json"
# Download failures, kept so a separate --patch-only run can still report them and skip their recipes
FAILURES_PATH = DOWNLOADS_DIR / "failed_downloads.json"
RELEASE_MD_PATH = ROOT_DIR / "RELEASE.md"
LATEST_MD_PATH = ROOT_DIR / "LATEST.md"
# Per-app recipe of the last successful build, used by --check-updates
BUILD_JSON_PATH = ROOT_DIR / "BUILD.json"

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
    """Remove temporary and build output files."""
    log_info("Cleaning temporary and output artifacts...")
    for directory in (TEMP_DIR, OUTPUT_DIR):
        if directory.is_dir():
            shutil.rmtree(directory, ignore_errors=True)
    for f in (BUILD_JSON_PATH, RELEASE_MD_PATH, LATEST_MD_PATH):
        if f.is_file():
            f.unlink(missing_ok=True)
    log_success("Workspace cleaned.")


def load_build_recipes(path: Path) -> Dict[str, Dict[str, Any]]:
    """Load the per-app build recipes from BUILD.json ({app name: recipe}). Missing or unreadable files count as no prior builds."""
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        log_warn(f"Could not read {path.name}: {e}")
        return {}
    return data if isinstance(data, dict) else {}


def _get_recipe_changes(
    app: AppConfig,
    recipe: Dict[str, Any],
    latest_tags: Dict[Tuple[str, str], str],
) -> List[str]:
    """Compare an app's config and the latest upstream tags against the recipe of its last successful build. Returns the reasons to rebuild."""
    outputs = recipe.get("output") or []
    if not outputs:
        return ["no successful build"]

    reasons: List[str] = []
    for kind, source, version in (
        ("cli", app.cli_source, app.cli_version),
        ("patches", app.patches_source, app.patches_version),
    ):
        built_source = recipe.get(f"{kind}_source", "")
        built_tag = outputs[0].get(f"{kind}_tag", "")
        latest_tag = latest_tags.get((source, version), "")
        if built_source != source:
            reasons.append(f"{kind} source {built_source or 'none'} -> {source}")
        elif latest_tag and latest_tag != built_tag:
            reasons.append(f"{source} {built_tag or 'none'} -> {latest_tag}")

    if recipe.get("version") != app.version:
        reasons.append(f"version {recipe.get('version') or 'none'} -> {app.version}")
    if recipe.get("arch") != app.arch:
        reasons.append(f"arch {', '.join(recipe.get('arch') or ['none'])} -> {', '.join(app.arch)}")
    return reasons


def check_updates(config_path: Path) -> int:
    """
    Decide which enabled apps to rebuild by comparing each app against its recipe in BUILD.json:
    a new CLI or patches release, a changed CLI or patches source, or a changed version or arch setting.
    Apps with no output (new apps, or apps that never built successfully) are always rebuilt.
    """
    _, apps = load_config(config_path)
    enabled_apps = [app for app in apps if app.enabled]
    recipes = load_build_recipes(BUILD_JSON_PATH)

    log_stage("Checking for Upstream Updates")

    # Look up each (source, release strategy) pair once, CLI sources first
    lookups = list(dict.fromkeys(
        [(app.cli_source, app.cli_version) for app in enabled_apps]
        + [(app.patches_source, app.patches_version) for app in enabled_apps]
    ))
    latest_tags: Dict[Tuple[str, str], str] = {}
    for idx, (source, version) in enumerate(lookups, 1):
        group_start(f"Check [{idx}/{len(lookups)}]: {source} ({version})")
        latest_tag = ""
        try:
            rel = github_client.get_release(source, version)
            if rel:
                latest_tag = rel.get("tag_name", "")
        except Exception as e:
            log_warn(f"Failed to fetch {version} release for {source}: {e}")
        latest_tags[(source, version)] = latest_tag
        log_info(f"Latest: {latest_tag or 'unknown'}")
        group_end()

    apps_to_build: List[str] = []
    app_summary_rows: List[Tuple[str, str]] = []
    for app in enabled_apps:
        recipe = recipes.get(app.name)
        reasons = _get_recipe_changes(app, recipe if isinstance(recipe, dict) else {}, latest_tags)
        if reasons:
            apps_to_build.append(app.name)
            app_summary_rows.append((app.name, " + ".join(reasons)))

    print("=" * 70)
    print(f"{Colors.BOLD}CHECK SUMMARY{Colors.RESET}")
    print("=" * 70)

    print("> Sources")
    for (source, version), latest_tag in latest_tags.items():
        print(f"{source} ({version}): {latest_tag or 'unknown'}")

    if app_summary_rows:
        print("> Apps")
        for name, reason_str in app_summary_rows:
            icon = f"{Colors.YELLOW}[~]{Colors.RESET}"
            print(f"{icon} {name}: [{reason_str}] > TO BUILD")
        print("SHOULD_BUILD=1")
        print(f"APPS_TO_BUILD={','.join(apps_to_build)}")
    else:
        print("All apps are up to date.")
        print("SHOULD_BUILD=0")
        print("APPS_TO_BUILD=")

    return 0


def resolve_app_version(
    app: AppConfig,
    cli_path: Path,
    patches_path: Path,
    dry_run: bool = False
) -> Optional[str]:
    """
    Resolve target version for app strictly from the patch bundle:
    1. 'auto': Selects the app version from the patch bundle that supports all patches.
    2. 'latest': Always selects the newest version of the app from the patch bundle, even if it does not support all patches.
    3. 'beta': Selects the newest beta/pre-release compatible version from the patch bundle.
    4. Specific version (e.g. '21.04.223'): Uses the exact pinned version.
    """
    if dry_run:
        return app.version

    # Mode 1, 2 & 3: 'auto', 'latest', or 'beta' (resolved strictly from patch bundle)
    if app.version in ("auto", "latest", "beta"):
        if cli_path.is_file() and patches_path.is_file():
            resolved = morphe_patcher.get_compatible_version(
                cli_path=cli_path,
                patches_path=patches_path,
                app_id=app.id,
                mode=app.version
            )
            if resolved:
                log_success(f"Resolved compatible version from patch bundle: {resolved}")
                return resolved

        log_error(f"Could not find compatible version for {app.name} ({app.id}) in patch bundle")
        return None

    # Mode 4: Specific pinned version
    log_info(f"Using explicitly configured version: {app.version}")
    return app.version


def download_app_targets(
    app: AppConfig,
    resolved_version: str,
    cli_tag: str,
    cli_path: Path,
    patches_tag: str,
    patches_path: Path,
    dry_run: bool = False
) -> Tuple[List[Dict[str, Any]], List[BuildResult]]:
    """
    Download phase for an app given its pre-resolved version and configured architectures.
    app.arch is one of:
    - ["auto"]: the best package the source catalog lists (see _auto_arch_rank), or universal without a catalog.
    - ["all"]: every architecture package the source catalog lists.
    - specific archs (e.g. ["universal"] or ["arm64-v8a", "armeabi-v7a"]): exactly those.
    Returns (list_of_targets, list_of_failures).
    """
    targets: List[Dict[str, Any]] = []
    failures: List[BuildResult] = []

    target_info_base = {
        "name": app.name,
        "id": app.id,
        "version": resolved_version,
        "cli_source": app.cli_source,
        "cli_version": app.cli_version,
        "cli_tag": cli_tag,
        "cli_path": str(cli_path),
        "patches_source": app.patches_source,
        "patches_version": app.patches_version,
        "patches_tag": patches_tag,
        "patches_path": str(patches_path),
    }

    def _fail(arch: str, message: str) -> None:
        failures.append(BuildResult(
            name=app.name, id=app.id, version=resolved_version, arch=arch,
            success=False, error_message=message,
            cli_source=app.cli_source, cli_tag=cli_tag,
            patches_source=app.patches_source, patches_tag=patches_tag
        ))

    if dry_run:
        # No catalog lookup in dry runs: 'auto' and 'all' are shown as a single universal target
        dry_archs = ["universal"] if app.arch in (["auto"], ["all"]) else app.arch
        for arch in dry_archs:
            log_info(f"[DRY-RUN] Would download {app.name} v{resolved_version} ({arch})", indent=1)
            targets.append({
                **target_info_base,
                "arch": arch,
                "stock_apk_path": str(APKS_DIR / f"{app.id}_{resolved_version}_{arch}.apk")
            })
        return targets, failures

    sources = get_download_sources_for_app(app)
    if not sources:
        for arch in app.arch:
            _fail(arch, "No download sources configured in config.toml")
        return targets, failures

    APKS_DIR.mkdir(parents=True, exist_ok=True)

    def _discover_architectures() -> List[str]:
        """Return the architecture packages published for this version by the first source that lists them."""
        for provider_name, downloader, src_url in sources:
            archs = downloader.get_available_architectures(src_url, resolved_version)
            if archs:
                log_info(f"Discovered available architecture packages via {provider_name}: {', '.join(archs)}", indent=1)
                return archs
        return []

    def _fetch_package(query_arch: str) -> Optional[Path]:
        stock_apk_base = APKS_DIR / f"{app.id}_{resolved_version}_{query_arch}"
        for provider_name, downloader, src_url in sources:
            log_info(f"Attempting download via {provider_name}...", indent=1)
            try:
                downloaded = downloader.download(
                    url=src_url,
                    version=resolved_version,
                    arch=query_arch,
                    dpi=app.dpi,
                    output_path=stock_apk_base,
                    app_id=app.id
                )
                if downloaded and downloaded.is_file() and downloaded.stat().st_size > 0:
                    log_success(f"Downloaded {downloaded.name} via {provider_name}", indent=1)
                    return downloaded
                else:
                    log_warn(f"Provider {provider_name} returned no file, trying next...", indent=1)
            except Exception as e:
                log_warn(f"Provider {provider_name} failed: {e}", indent=1)
        return None

    archs_to_build: List[str]
    if app.arch == ["auto"]:
        available_archs = _discover_architectures()
        if available_archs:
            chosen = min(available_archs, key=_auto_arch_rank)
            log_info(f"Auto-selected architecture: {chosen}", indent=1)
        else:
            # Sources without an architecture catalog (APKPure, Internet Archive, direct) serve one package per version
            chosen = "universal"
            log_info("No architecture catalog found; falling back to universal", indent=1)
        archs_to_build = [chosen]
    elif app.arch == ["all"]:
        archs_to_build = _discover_architectures()
        if not archs_to_build:
            _fail("all", "Could not discover available architecture packages from sources")
            return targets, failures
    else:
        # Specific configured architectures (e.g. ["universal"] or ["arm64-v8a", "armeabi-v7a"])
        archs_to_build = app.arch

    for arch in archs_to_build:
        log_stage(f"Downloading {app.name} ({arch})")
        downloaded = _fetch_package(arch)
        if not downloaded:
            _fail(arch, f"Architecture '{arch}' not found on download providers")
            continue

        targets.append({
            **target_info_base,
            "arch": arch,
            "stock_apk_path": str(downloaded)
        })

    return targets, failures


def patch_single_target(
    target_info: Dict[str, Any],
    app: AppConfig,
    general: GeneralConfig,
    dry_run: bool = False
) -> BuildResult:
    """Patch and sign phase for a pre-downloaded target."""
    name = target_info.get("name", app.name)
    arch = target_info["arch"]
    version = target_info["version"]
    cli_source = target_info.get("cli_source", app.cli_source)
    cli_tag = target_info.get("cli_tag", "")
    cli_path = Path(target_info.get("cli_path", ""))
    patches_source = target_info.get("patches_source", app.patches_source)
    patches_tag = target_info.get("patches_tag", "")
    patches_path = Path(target_info.get("patches_path", ""))

    log_stage(f"Patching {name} v{version} ({arch})")

    if dry_run:
        log_info(f"[DRY-RUN] Would patch {name} v{version} ({arch})", indent=1)
        return BuildResult(
            name=name,
            id=app.id,
            version=version,
            arch=arch,
            success=True,
            cli_source=cli_source,
            cli_tag=cli_tag,
            patches_source=patches_source,
            patches_tag=patches_tag,
        )

    downloaded_apk_path = Path(target_info.get("stock_apk_path", ""))
    if not downloaded_apk_path.is_file():
        return BuildResult(
            name=name,
            id=app.id,
            version=version,
            arch=arch,
            success=False,
            error_message=f"Stock APK not found at {downloaded_apk_path}",
            cli_source=cli_source,
            cli_tag=cli_tag,
            patches_source=patches_source,
            patches_tag=patches_tag,
        )

    # 1. Ensure Keystore & Merge if Bundle
    stock_apk_path: Path
    keystore_path = ROOT_DIR / general.keystore
    ensure_keystore(
        keystore_path=keystore_path,
        keystore_alias=general.keystore_alias,
        keystore_password=general.keystore_password,
        output_dir=OUTPUT_DIR,
    )

    if downloaded_apk_path.suffix in (".apkm", ".xapk"):
        merged_apk_path = downloaded_apk_path.with_suffix(".merged.apk")
        if not merged_apk_path.is_file():
            log_info(f"Merging split bundle {downloaded_apk_path.name} to standalone APK...", indent=1)
            if not merge_bundle(
                bundle_path=downloaded_apk_path,
                output_path=merged_apk_path,
                keystore_path=keystore_path,
                keystore_alias=general.keystore_alias,
                keystore_password=general.keystore_password,
            ):
                return BuildResult(
                    name=name,
                    id=app.id,
                    version=version,
                    arch=arch,
                    success=False,
                    error_message="Failed to merge split APK bundle",
                    cli_source=cli_source,
                    cli_tag=cli_tag,
                    patches_source=patches_source,
                    patches_tag=patches_tag,
                )
        stock_apk_path = merged_apk_path
    else:
        stock_apk_path = downloaded_apk_path

    # 2. Patching
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    final_apk_name = _format_apk_name(name, version, arch, patches_source)
    output_path = OUTPUT_DIR / final_apk_name
    temp_patched_path = TEMP_DIR / f"patched_{final_apk_name}"

    log_info(f"Applying patches for {name}...", indent=1)
    patch_success = morphe_patcher.patch(
        cli_path=cli_path,
        patches_path=patches_path,
        stock_apk_path=stock_apk_path,
        output_path=temp_patched_path,
        app_config=app,
        keystore_path=keystore_path,
        keystore_alias=general.keystore_alias,
        keystore_password=general.keystore_password,
    )

    if not patch_success or not temp_patched_path.is_file():
        return BuildResult(
            name=name,
            id=app.id,
            version=version,
            arch=arch,
            success=False,
            error_message="Patching execution failed",
            cli_source=cli_source,
            cli_tag=cli_tag,
            patches_source=patches_source,
            patches_tag=patches_tag,
        )

    # 3. Signing
    log_info("Signing release APK...", indent=1)
    if not sign_apk(
        apk_path=temp_patched_path,
        keystore_path=keystore_path,
        keystore_alias=general.keystore_alias,
        keystore_password=general.keystore_password,
        output_path=output_path,
    ):
        return BuildResult(
            name=name,
            id=app.id,
            version=version,
            arch=arch,
            success=False,
            error_message="Signing release APK failed",
            cli_source=cli_source,
            cli_tag=cli_tag,
            patches_source=patches_source,
            patches_tag=patches_tag,
        )

    log_success(f"Successfully generated: {output_path.name}", indent=1)
    return BuildResult(
        name=name,
        id=app.id,
        version=version,
        arch=arch,
        success=True,
        output_path=output_path,
        cli_source=cli_source,
        cli_tag=cli_tag,
        patches_source=patches_source,
        patches_tag=patches_tag,
    )


def save_manifest(targets: List[Dict[str, Any]]):
    DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)
    MANIFEST_PATH.write_text(json.dumps(targets, indent=2), encoding="utf-8")
    log_success(f"Saved download targets manifest to {MANIFEST_PATH.name}")


def load_manifest() -> List[Dict[str, Any]]:
    if not MANIFEST_PATH.is_file():
        return []
    try:
        return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    except Exception:
        return []


def save_failed_downloads(failures: List[BuildResult]):
    DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)
    FAILURES_PATH.write_text(json.dumps([asdict(f) for f in failures], indent=2), encoding="utf-8")


def load_failed_downloads() -> List[BuildResult]:
    if not FAILURES_PATH.is_file():
        return []
    try:
        return [BuildResult(**f) for f in json.loads(FAILURES_PATH.read_text(encoding="utf-8"))]
    except (OSError, ValueError, TypeError):
        return []


def _get_github_repo() -> str:
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if not repo:
        try:
            out = subprocess.run(["git", "config", "--get", "remote.origin.url"], capture_output=True, text=True, check=False)
            url = out.stdout.strip()
            if "github.com" in url:
                cleaned = url.split("github.com", 1)[1].lstrip("/:").removesuffix(".git")
                if "/" in cleaned:
                    repo = cleaned
        except Exception:
            pass
    return repo


def _format_version(raw_version: Optional[str]) -> str:
    """Format version string ensuring consistent 'v' prefix, defaulting to 'vauto'."""
    if not raw_version:
        return "vauto"
    return raw_version if raw_version.startswith("v") else f"v{raw_version}"


def _get_patch_maker(patches_source: str) -> str:
    """Return the GitHub owner of a patches repository (e.g. 'MorpheApp' for 'MorpheApp/morphe-patches')."""
    return patches_source.split("/", 1)[0]


def _format_apk_name(name: str, version: str, arch: str, patches_source: str) -> str:
    """Build the release APK file name: {app-name}_v{version}_{arch}_{patch-maker}.apk, where patch-maker is the GitHub owner of the patches repository. Universal builds omit the arch.
    Combined archs such as 'arm64-v8a+armeabi-v7a' use '-' instead of '+', since GitHub renames release assets with '+' and the download links would break."""
    arch_part = "" if arch == "universal" else f"_{arch.replace('+', '-')}"
    return f"{name}_{_format_version(version)}{arch_part}_{_get_patch_maker(patches_source)}.apk"


def _get_result_apk_name(result: BuildResult) -> str:
    """Return the APK file name of a successful result. Dry runs produce no file, so their name is computed."""
    if result.output_path:
        return result.output_path.name
    return _format_apk_name(result.name, result.version, result.arch, result.patches_source)


def write_download_summary(
    download_targets: List[Dict[str, Any]],
    failed_downloads: List[BuildResult]
) -> int:
    """Generate console summary for the download phase."""
    print("=" * 70)
    print(f"{Colors.BOLD}DOWNLOAD SUMMARY{Colors.RESET}")
    print("=" * 70)

    grouped_success: Dict[str, List[Dict[str, Any]]] = {}
    for target in download_targets:
        name = target.get("name", "")
        if name:
            grouped_success.setdefault(name, []).append(target)

    grouped_failed: Dict[str, List[BuildResult]] = {}
    for failure in failed_downloads:
        grouped_failed.setdefault(failure.name, []).append(failure)

    all_app_names = list(dict.fromkeys(list(grouped_success.keys()) + list(grouped_failed.keys())))

    for name in all_app_names:
        app_targets = grouped_success.get(name, [])
        app_failures = grouped_failed.get(name, [])

        raw_version = ""
        if app_targets:
            raw_version = app_targets[0].get("version", "")
        elif app_failures:
            raw_version = app_failures[0].version
        version = _format_version(raw_version)

        total_targets = len(app_targets) + len(app_failures)
        is_multi = total_targets > 1

        if app_targets and not app_failures:
            icon = f"{Colors.GREEN}[✓]{Colors.RESET}"
            if is_multi:
                parts = [f"({target['arch']}) {Path(target['stock_apk_path']).name}" for target in app_targets]
                print(f"{icon} {name}: {version} > {'; '.join(parts)}")
            else:
                print(f"{icon} {name}: {version} > {Path(app_targets[0]['stock_apk_path']).name}")
        elif app_targets and app_failures:
            icon = f"{Colors.YELLOW}[▲]{Colors.RESET}"
            parts = [f"({target['arch']}) {Path(target['stock_apk_path']).name}" for target in app_targets]
            for failure in app_failures:
                err = failure.error_message or "Download failed"
                parts.append(f"({failure.arch}) FAILED ({err})")
            print(f"{icon} {name}: {version} > {'; '.join(parts)}")
        else:
            icon = f"{Colors.RED}[✗]{Colors.RESET}"
            if is_multi:
                parts = [f"({failure.arch}) FAILED ({failure.error_message or 'Download failed'})" for failure in app_failures]
                print(f"{icon} {name}: {version} > {'; '.join(parts)}")
            else:
                err = app_failures[0].error_message if app_failures else "Download failed"
                print(f"{icon} {name}: {version} > FAILED ({err})")

    if download_targets:
        save_manifest(download_targets)
    save_failed_downloads(failed_downloads)

    return 0 if download_targets else 1


def _format_patch_recipe(
    result: BuildResult,
    general: GeneralConfig,
    apps_map: Optional[Dict[str, AppConfig]] = None,
) -> str:
    """Format patch recipe string for PATCH SUMMARY, omitting CLI if using default CLI."""
    cli_source = result.cli_source
    cli_tag = result.cli_tag or "latest"
    patches_source = result.patches_source
    patches_tag = result.patches_tag or "latest"

    is_default_cli = False
    if apps_map and result.name in apps_map:
        app = apps_map[result.name]
        if not cli_source:
            cli_source = app.cli_source
        if not patches_source:
            patches_source = app.patches_source
        is_default_cli = (
            app.cli_source == general.default_cli_source
            and app.cli_version == general.default_cli_version
        )
    elif general:
        if not cli_source:
            cli_source = general.default_cli_source
        if not patches_source:
            patches_source = general.default_patches_source
        is_default_cli = (cli_source == general.default_cli_source)

    if is_default_cli:
        return f"{patches_source} {patches_tag}"
    return f"{cli_source} {cli_tag} + {patches_source} {patches_tag}"


def write_patch_summary(
    results: List[BuildResult],
    general: Optional[GeneralConfig] = None,
    apps_map: Optional[Dict[str, AppConfig]] = None,
) -> int:
    """Generate console summary, BUILD.json (per-app recipes), RELEASE.md (current run) and LATEST.md (all apps)."""
    if general is None:
        try:
            general, apps = load_config(ROOT_DIR / "config.toml")
            if apps_map is None:
                apps_map = {app.name: app for app in apps}
        except Exception:
            general = GeneralConfig()
            if apps_map is None:
                apps_map = {}
    elif apps_map is None:
        try:
            _, apps = load_config(ROOT_DIR / "config.toml")
            apps_map = {app.name: app for app in apps}
        except Exception:
            apps_map = {}

    print("=" * 70)
    print(f"{Colors.BOLD}PATCH SUMMARY{Colors.RESET}")
    print("=" * 70)

    # Group results by name maintaining order
    grouped: Dict[str, List[BuildResult]] = {}
    for result in results:
        grouped.setdefault(result.name, []).append(result)

    for name, app_results in grouped.items():
        all_success = all(result.success for result in app_results)
        any_success = any(result.success for result in app_results)
        is_multi = len(app_results) > 1

        first_result = app_results[0]
        raw_version = first_result.version
        version = _format_version(raw_version)

        recipe_str = _format_patch_recipe(first_result, general, apps_map)

        if all_success:
            icon = f"{Colors.GREEN}[✓]{Colors.RESET}"
            if is_multi:
                parts = [
                    f"({result.arch}) {_get_result_apk_name(result)}"
                    for result in app_results
                ]
                print(f"{icon} {name}: {version} [{recipe_str}] > {'; '.join(parts)}")
            else:
                print(f"{icon} {name}: {version} [{recipe_str}] > {_get_result_apk_name(first_result)}")
        elif any_success:
            icon = f"{Colors.YELLOW}[▲]{Colors.RESET}"
            parts = []
            for result in app_results:
                if result.success and result.output_path:
                    parts.append(f"({result.arch}) {result.output_path.name}")
                else:
                    err = result.error_message or "Patching failed"
                    parts.append(f"({result.arch}) FAILED ({err})")
            print(f"{icon} {name}: {version} [{recipe_str}] > {'; '.join(parts)}")
        else:
            icon = f"{Colors.RED}[✗]{Colors.RESET}"
            if is_multi:
                parts = [f"({result.arch}) FAILED ({result.error_message or 'Patching failed'})" for result in app_results]
                print(f"{icon} {name}: {version} [{recipe_str}] > {'; '.join(parts)}")
            else:
                err = first_result.error_message or "Patching failed"
                print(f"{icon} {name}: {version} [{recipe_str}] > FAILED ({err})")

    keystore_name = Path(general.keystore).name if general else "keystore.keystore"
    output_keystore_path = OUTPUT_DIR / keystore_name
    if output_keystore_path.is_file():
        icon = f"{Colors.GREEN}[✓]{Colors.RESET}"
        print(f"{icon} Keystore: {keystore_name} > Newly generated & archived in output/ for release & artifact export")

    repo = _get_github_repo()
    release_tag = os.environ.get("RELEASE_TAG", "").strip()

    # 1. Update BUILD.json, one entry per enabled app in config order (disabled and removed apps are dropped).
    # Top level: the config the output was built from. output: one entry per APK of the last complete build.
    # An entry only changes when all of its app's targets succeed, so a failed app keeps its working output
    # and its old inputs, and the next check retries it. Apps that never built get their config and no output.
    old_recipes = load_build_recipes(BUILD_JSON_PATH)
    recipes: Dict[str, Dict[str, Any]] = {}
    for name, app in (apps_map or {}).items():
        if not app.enabled:
            continue
        app_results = grouped.get(name, [])
        if app_results and all(result.success for result in app_results):
            recipes[name] = {
                "version": app.version,
                "arch": app.arch,
                "cli_source": app_results[0].cli_source,
                "patches_source": app_results[0].patches_source,
                "output": [
                    {
                        "version": result.version,
                        "arch": result.arch,
                        "cli_tag": result.cli_tag,
                        "patches_tag": result.patches_tag,
                        "release": release_tag,
                        "file": _get_result_apk_name(result),
                    }
                    for result in app_results
                ],
            }
        elif isinstance(old_recipes.get(name), dict) and old_recipes[name].get("output"):
            recipes[name] = old_recipes[name]
        else:
            recipes[name] = {
                "version": app.version,
                "arch": app.arch,
                "cli_source": app.cli_source,
                "patches_source": app.patches_source,
                "output": [],
            }
    BUILD_JSON_PATH.write_text(json.dumps(recipes, indent=2) + "\n", encoding="utf-8")
    log_success(f"Wrote build recipes to {BUILD_JSON_PATH.name}")

    # 2. Write RELEASE.md for Current Release: every app with at least one APK in this run
    release_app_lines: List[str] = []
    release_sources: Dict[str, str] = {}
    for name, app_results in grouped.items():
        success_results = [result for result in app_results if result.success]
        if not success_results:
            continue
        first_result = success_results[0]
        assets = [(result.arch, _get_result_apk_name(result)) for result in success_results]
        release_app_lines.append(_format_notes_app_line(
            name, first_result.version, first_result.patches_source, assets, repo, release_tag
        ))
        release_sources[first_result.cli_source] = first_result.cli_tag
        release_sources[first_result.patches_source] = first_result.patches_tag
    _write_release_notes(RELEASE_MD_PATH, release_app_lines, release_sources)
    log_success(f"Wrote current release notes to {RELEASE_MD_PATH.name}")

    # 3. Write LATEST.md for Pinned Release from BUILD.json: each built app's last complete build, in config order.
    # All outputs of an app come from one build, so the first output stands for its version, tags and release.
    built = {name: recipe["output"][0] for name, recipe in recipes.items() if recipe["output"]}
    latest_app_lines = [
        _format_notes_app_line(
            name, first_output.get("version", ""), recipes[name]["patches_source"],
            [(o.get("arch", ""), o.get("file", "")) for o in recipes[name]["output"]],
            repo, first_output.get("release", ""),
        )
        for name, first_output in built.items()
    ]
    # List sources in app order; where apps were built against different tags of one source, show the newest build's tag
    latest_sources: Dict[str, str] = {}
    for name in built:
        for kind in ("cli", "patches"):
            latest_sources.setdefault(recipes[name][f"{kind}_source"], "")
    for name in sorted(built, key=lambda n: built[n].get("release", "")):
        for kind in ("cli", "patches"):
            latest_sources[recipes[name][f"{kind}_source"]] = built[name].get(f"{kind}_tag", "")
    latest_sources.pop("", None)
    _write_release_notes(LATEST_MD_PATH, latest_app_lines, latest_sources)
    log_success(f"Wrote pinned release notes to {LATEST_MD_PATH.name}")

    return 0 if any(r.success for r in results) else 1


def _format_notes_app_line(
    name: str,
    version: str,
    patches_source: str,
    assets: List[Tuple[str, str]],
    repo: str,
    release_tag: str,
) -> str:
    """
    Format one app line of the release notes from its (arch, file name) assets, e.g.
    'YouTube: v21.30.216 [`MorpheApp`] [↓](url)' or 'YouTube-Music: v9.30.53 [`MorpheApp`] (arm64-v8a) [↓](url); (x86) [↓](url)'.
    Without a repository or release tag (local runs) the links are left out.
    """
    target_links = []
    is_multi = len(assets) > 1
    for arch, file_name in assets:
        arch_prefix = f"({arch}) " if is_multi or arch not in ("all", "universal", "") else ""
        if repo and release_tag:
            target_links.append(f"{arch_prefix}[↓](https://github.com/{repo}/releases/download/{release_tag}/{file_name})")
        elif arch_prefix:
            target_links.append(arch_prefix.strip())

    targets_suffix = f" {'; '.join(target_links)}" if target_links else ""
    patch_tag = f" [`{_get_patch_maker(patches_source)}`]" if patches_source else ""
    return f"{name}: {_format_version(version)}{patch_tag}{targets_suffix}  "


def _write_release_notes(path: Path, app_lines: List[str], sources: Dict[str, str]):
    """Write a release notes file: the Apps section with the MicroG hint, then the Sources section ({source: tag})."""
    sections = []
    if app_lines:
        sections.append("## Apps\n\n" + "\n".join(app_lines))
        sections.append(
            "ℹ Install [MicroG ↗](https://github.com/MorpheApp/MicroG-RE/releases/latest) "
            "to enable Google account authentication and services for Morphe apps."
        )
    if sources:
        source_lines = []
        for source, tag in sources.items():
            tag = tag or "latest"
            url = f"https://github.com/{source}/releases/" + (f"tag/{tag}" if tag != "latest" else "latest")
            source_lines.append(f"{source}: [{tag}]({url})  ")
        sections.append("## Sources\n\n" + "\n".join(source_lines))
    path.write_text("\n\n".join(sections) + ("\n" if sections else ""), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="Morphe App Builder")
    parser.add_argument("-c", "--config", default="config.toml", help="Path to config.toml")
    parser.add_argument("-a", "--app", help="Build or download only a specific app by section name (comma-separated for multiple)")
    parser.add_argument("--download-only", action="store_true", help="Download prebuilts and stock APKs only")
    parser.add_argument("--patch-only", action="store_true", help="Patch and sign pre-downloaded APKs only")
    parser.add_argument("--check-updates", action="store_true", help="Check for patch updates without building")
    parser.add_argument("--clean", action="store_true", help="Clean temp, output, BUILD.json, RELEASE.md and LATEST.md artifacts")
    parser.add_argument("--dry-run", action="store_true", help="Inspect execution plan without downloading or patching")
    args = parser.parse_args()

    if args.clean:
        clean_workspace()
        return 0

    config_path = ROOT_DIR / args.config
    if args.check_updates:
        return check_updates(config_path)

    general, apps = load_config(config_path)

    # Build a full map before any filtering so --patch-only can resolve all app names from the manifest
    apps_map = {app.name: app for app in apps}

    # Filter apps if --app specified (supports comma-separated list)
    if args.app:
        target_names = {x.strip().lower() for x in args.app.split(",") if x.strip()}
        apps = [app for app in apps if app.name.lower() in target_names or app.id.lower() in target_names]
        if not apps:
            log_error(f"No matching apps found in config for '{args.app}'")
            return 1

    enabled_apps = [app for app in apps if app.enabled]
    if not enabled_apps:
        log_warn("No enabled apps found in configuration.")
        return 0

    # --------------------------------------------------------------------------
    # PHASE 1: DOWNLOAD PHASE
    # --------------------------------------------------------------------------
    targets_to_patch: List[Dict[str, Any]] = []
    failed_downloads: List[BuildResult] = []

    if not args.patch_only:
        log_stage("Starting Download Phase (Prebuilts & Stock APKs)")
        download_targets: List[Dict[str, Any]] = []

        total_download_tasks = len(enabled_apps) + 1

        # 1. Download Prebuilts (Tools, CLI & Patches)
        group_start(f"Download [1/{total_download_tasks}]: Prebuilts (Tools, CLI & Patches)")
        log_stage("Fetching Prebuilt Tools, CLI & Patches")

        # bin tools
        if not args.dry_run:
            ensure_apk_editor()
        else:
            log_info("[DRY-RUN] Would download APKEditor.jar...", indent=1)

        prebuilts_cache: Dict[Tuple[str, str, str, str], Tuple[str, Optional[Path], str, Optional[Path]]] = {}
        unique_prebuilts = list(dict.fromkeys(
            (app.cli_source, app.cli_version, app.patches_source, app.patches_version)
            for app in enabled_apps
        ))

        for cli_source, cli_version, patches_source, patches_version in unique_prebuilts:
            cli_tag, cli_path, patches_tag, patches_path = github_client.get_prebuilts(
                cli_source=cli_source,
                cli_version=cli_version,
                patches_source=patches_source,
                patches_version=patches_version,
                cli_dir=CLI_DIR,
                patches_dir=PATCHES_DIR
            )
            if not cli_path or not patches_path:
                if args.dry_run:
                    cli_tag = "mock"
                    cli_path = CLI_DIR / "morphe-cli-mock.jar"
                    patches_tag = "mock"
                    patches_path = PATCHES_DIR / "morphe-patches-mock.mpp"
            prebuilts_cache[(cli_source, cli_version, patches_source, patches_version)] = (
                cli_tag, cli_path, patches_tag, patches_path
            )
        group_end()

        # 2. Download Stock APKs for each enabled app
        for app_idx, app in enumerate(enabled_apps, 1):
            task_idx = app_idx + 1
            group_start(f"Download [{task_idx}/{total_download_tasks}]: {app.name}")
            log_app_banner(app_idx, len(enabled_apps), app.name, app.id)

            cli_tag, cli_path, patches_tag, patches_path = prebuilts_cache.get(
                (app.cli_source, app.cli_version, app.patches_source, app.patches_version),
                ("", None, "", None)
            )

            if not cli_path or not patches_path:
                group_end()
                for arch in app.arch:
                    failed_downloads.append(BuildResult(
                        name=app.name,
                        id=app.id,
                        version="unknown",
                        arch=arch,
                        success=False,
                        error_message=f"Failed to fetch CLI/patches ({app.cli_source} / {app.patches_source})",
                        cli_source=app.cli_source,
                        cli_tag=cli_tag,
                        patches_source=app.patches_source,
                        patches_tag=patches_tag,
                    ))
                continue

            resolved_version = resolve_app_version(app, cli_path, patches_path, dry_run=args.dry_run)
            if not resolved_version:
                log_error(f"Could not resolve version for {app.name}", indent=1)
                group_end()
                for arch in app.arch:
                    failed_downloads.append(BuildResult(
                        name=app.name,
                        id=app.id,
                        version="unknown",
                        arch=arch,
                        success=False,
                        error_message="Could not resolve version for app",
                        cli_source=app.cli_source,
                        cli_tag=cli_tag,
                        patches_source=app.patches_source,
                        patches_tag=patches_tag,
                    ))
                continue

            app_targets, app_failures = download_app_targets(
                app=app,
                resolved_version=resolved_version,
                cli_tag=cli_tag,
                cli_path=cli_path,
                patches_tag=patches_tag,
                patches_path=patches_path,
                dry_run=args.dry_run
            )
            download_targets.extend(app_targets)
            failed_downloads.extend(app_failures)

            group_end()

        targets_to_patch = download_targets
        download_exit_code = write_download_summary(download_targets, failed_downloads)

        if args.download_only:
            return download_exit_code

    # --------------------------------------------------------------------------
    # PHASE 2: PATCH & BUILD PHASE
    # --------------------------------------------------------------------------
    if args.patch_only:
        targets_to_patch = load_manifest()
        failed_downloads = load_failed_downloads()
        if not targets_to_patch:
            log_error("No downloaded targets found in manifest. Run with --download-only first or without flags.")
            return 1

    log_stage("Starting Patching & Signing Phase")
    results: List[BuildResult] = []

    keystore_path = ROOT_DIR / general.keystore
    if not args.dry_run:
        keystore_existed = keystore_path.is_file() and keystore_path.stat().st_size > 0
        if keystore_existed:
            stale_out_keystore = OUTPUT_DIR / keystore_path.name
            if stale_out_keystore.is_file():
                stale_out_keystore.unlink(missing_ok=True)
            stale_archive = OUTPUT_DIR / f"{keystore_path.stem}.zip"
            if stale_archive.is_file():
                stale_archive.unlink(missing_ok=True)
        ensure_keystore(
            keystore_path=keystore_path,
            keystore_alias=general.keystore_alias,
            keystore_password=general.keystore_password,
            output_dir=OUTPUT_DIR,
        )
    elif not keystore_path.is_file():
        log_info(f"[DRY-RUN] Keystore not found at {keystore_path.name}. Would generate with keytool and copy to output/", indent=1)

    # Group targets by app maintaining order
    targets_by_app: Dict[str, List[Dict[str, Any]]] = {}
    for target in targets_to_patch:
        name = target.get("name", "")
        if name:
            targets_by_app.setdefault(name, []).append(target)

    total_patch_apps = len(targets_by_app)
    for app_idx, (name, app_targets) in enumerate(targets_by_app.items(), 1):
        app = apps_map.get(name)
        if not app:
            continue

        group_start(f"Patch [{app_idx}/{total_patch_apps}]: {app.name}")
        log_app_banner(app_idx, total_patch_apps, app.name, app.id)

        for target in app_targets:
            result = patch_single_target(
                target_info=target,
                app=app,
                general=general,
                dry_run=args.dry_run
            )
            results.append(result)

        group_end()

    all_results = failed_downloads + results
    return write_patch_summary(all_results, general=general, apps_map=apps_map)


if __name__ == "__main__":
    sys.exit(main())
