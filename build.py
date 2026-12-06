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
RELEASE_MD_PATH = ROOT_DIR / "RELEASE.md"
LATEST_MD_PATH = ROOT_DIR / "LATEST.md"


def clean_workspace():
    """Remove temporary and build output files."""
    log_info("Cleaning temporary and output artifacts...")
    for directory in (TEMP_DIR, OUTPUT_DIR):
        if directory.is_dir():
            shutil.rmtree(directory, ignore_errors=True)
    for f in (RELEASE_MD_PATH, LATEST_MD_PATH):
        if f.is_file():
            f.unlink(missing_ok=True)
    log_success("Workspace cleaned.")


def load_release_markdown(path: Path) -> Tuple[Dict[str, str], Dict[str, str]]:
    """Load existing apps and sources mapping from a markdown release notes file."""
    apps: Dict[str, str] = {}
    sources: Dict[str, str] = {}
    if not path.is_file():
        return apps, sources

    text = path.read_text(encoding="utf-8")
    if "## Sources" in text:
        apps_part, sources_part = text.split("## Sources", 1)
    elif "---" in text:
        apps_part, sources_part = text.split("---", 1)
    else:
        apps_part = text
        sources_part = ""

    for line in apps_part.splitlines():
        line_s = line.strip()
        if not line_s or line_s.startswith(("#", "ℹ", "└", "---")):
            continue
        if ":" in line_s:
            name = line_s.split(":", 1)[0].strip()
            apps[name] = line.rstrip() + "  "

    for line in sources_part.splitlines():
        line_s = line.strip()
        if not line_s or line_s.startswith(("#", "ℹ", "└", "---")):
            continue
        if ":" in line_s:
            src = line_s.split(":", 1)[0].strip()
            sources[src] = line.rstrip() + "  "

    return apps, sources


def _extract_tag_from_source_line(line: str) -> str:
    """Extract the version tag from a markdown source line (e.g. 'Owner/repo: [v1.0](url)')."""
    if not line:
        return ""
    if "[" in line and "]" in line:
        return line[line.find("[") + 1 : line.find("]")].strip()
    if ":" in line:
        return line.split(":", 1)[1].strip()
    return ""


def check_updates(config_path: Path) -> int:
    """Check for upstream CLI and patches updates across all enabled apps."""
    general, apps = load_config(config_path)
    enabled_apps = [app for app in apps if app.enabled]

    log_stage("Checking for Upstream Updates")

    # CLI sources first, then patches sources, deduplicated and order-preserving
    all_sources = list(dict.fromkeys(
        [app.cli_source for app in enabled_apps] + [app.patches_source for app in enabled_apps]
    ))
    total_checks = len(all_sources)

    # Read state from LATEST.md (fallback to RELEASE.md)
    latest_file = LATEST_MD_PATH if LATEST_MD_PATH.is_file() else (
        RELEASE_MD_PATH if RELEASE_MD_PATH.is_file() else None
    )
    existing_apps, existing_sources = load_release_markdown(latest_file) if latest_file else ({}, {})
    has_prior_state = bool(existing_apps or existing_sources)

    source_current_tags: Dict[str, str] = {}
    source_latest_tags: Dict[str, str] = {}
    source_has_update: Dict[str, bool] = {}

    source_target_versions: Dict[str, str] = {}
    for app in enabled_apps:
        source_target_versions[app.cli_source] = app.cli_version
        source_target_versions[app.patches_source] = app.patches_version

    for idx, source in enumerate(all_sources, 1):
        group_start(f"Check [{idx}/{total_checks}]: {source}")
        source_line = existing_sources.get(source, "")
        current_tag = _extract_tag_from_source_line(source_line)
        source_current_tags[source] = current_tag

        log_info(f"Current: {current_tag or 'none'}")

        target_version = source_target_versions.get(source, "latest")
        latest_tag = ""
        try:
            rel = github_client.get_release(source, target_version)
            if rel:
                latest_tag = rel.get("tag_name", "")
        except Exception as e:
            log_warn(f"Failed to fetch {target_version} release for {source}: {e}")

        source_latest_tags[source] = latest_tag
        log_info(f"Latest: {latest_tag or 'none'}")

        has_update = bool(latest_tag and (not current_tag or current_tag != latest_tag))
        source_has_update[source] = has_update

        if has_update:
            log_success("Updates available.")
        else:
            log_info("Up to date.")
        group_end()

    # Determine which apps need to be built
    apps_to_build: List[str] = []
    app_summary_rows: List[Tuple[str, str]] = []

    for app in enabled_apps:
        if not has_prior_state:
            apps_to_build.append(app.name)
            components = [
                f"{app.cli_source} {source_latest_tags.get(app.cli_source) or 'latest'}".strip(),
                f"{app.patches_source} {source_latest_tags.get(app.patches_source) or 'latest'}".strip(),
            ]
            app_summary_rows.append((app.name, " + ".join([c for c in components if c])))
            continue

        if app.name not in existing_apps:
            apps_to_build.append(app.name)
            app_summary_rows.append((app.name, "new app"))
            continue

        app_line = existing_apps[app.name]
        cli_has_update = source_has_update.get(app.cli_source, False)
        patches_has_update = source_has_update.get(app.patches_source, False)

        patch_source_changed = f"[`{_get_patch_maker(app.patches_source)}`]" not in app_line

        version_changed = False
        if app.version and app.version.lower() != "auto":
            fmt_ver = _format_version(app.version)
            if f": {fmt_ver} " not in app_line and f": {app.version} " not in app_line:
                version_changed = True

        if cli_has_update or patches_has_update or patch_source_changed or version_changed:
            apps_to_build.append(app.name)
            reasons = []
            if cli_has_update:
                cli_tag = source_latest_tags.get(app.cli_source) or source_current_tags.get(app.cli_source, "")
                reasons.append(f"{app.cli_source} {cli_tag}".strip())
            if patches_has_update:
                patches_tag = source_latest_tags.get(app.patches_source) or source_current_tags.get(app.patches_source, "")
                reasons.append(f"{app.patches_source} {patches_tag}".strip())
            if patch_source_changed:
                reasons.append(f"source -> {app.patches_source}")
            if version_changed:
                reasons.append(f"version -> {app.version}")
            app_summary_rows.append((app.name, " + ".join(reasons) if reasons else "updated"))

    print("=" * 70)
    print(f"{Colors.BOLD}CHECK SUMMARY{Colors.RESET}")
    print("=" * 70)

    if app_summary_rows:
        print("> Sources")
        for source in all_sources:
            current_tag = source_current_tags.get(source, "")
            latest_tag = source_latest_tags.get(source, "")
            if current_tag and latest_tag and current_tag != latest_tag:
                print(f"{source}: {current_tag} -> {latest_tag}")
            else:
                print(f"{source}: {latest_tag or current_tag or 'unknown'}")

        print("> Apps")
        for name, reason_str in app_summary_rows:
            icon = f"{Colors.YELLOW}[~]{Colors.RESET}"
            print(f"{icon} {name}: [{reason_str}] > TO BUILD")

        print("SHOULD_BUILD=1")
        print(f"APPS_TO_BUILD={','.join(apps_to_build)}")
    else:
        print("All sources are up to date.")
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
    Looks for compatible packages matching app.arch (universal, specific archs, or all).
    If a fat package is downloaded when specific archs are configured, it will be reused
    for extracting only what was asked.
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

    if dry_run:
        if app.arch == ["all"]:
            for arch in ("universal", "arm64-v8a", "armeabi-v7a"):
                log_info(f"[DRY-RUN] Would download {app.name} v{resolved_version} ({arch})", indent=1)
                targets.append({
                    **target_info_base,
                    "arch": arch,
                    "stock_apk_path": str(APKS_DIR / f"{app.id}_{resolved_version}_{arch}.apk")
                })
        else:
            for arch in app.arch:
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
            failures.append(BuildResult(
                name=app.name, id=app.id, version=resolved_version, arch=arch,
                success=False, error_message="No download sources configured in config.toml",
                cli_source=app.cli_source, cli_tag=cli_tag,
                patches_source=app.patches_source, patches_tag=patches_tag
            ))
        return targets, failures

    APKS_DIR.mkdir(parents=True, exist_ok=True)

    # Track already downloaded packages for this app: {path: [abis]}
    downloaded_packages: Dict[Path, List[str]] = {}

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

    if app.arch == ["all"]:
        # 1. Discover all available architecture packages for this app version from sources
        available_archs: List[str] = []
        for provider_name, downloader, src_url in sources:
            archs = downloader.get_available_architectures(src_url, resolved_version)
            if archs:
                available_archs = archs
                log_info(f"Discovered available architecture packages via {provider_name}: {', '.join(archs)}", indent=1)
                break

        # If source does not expose an architecture catalog or no archs detected: FAIL
        if not available_archs:
            failures.append(BuildResult(
                name=app.name, id=app.id, version=resolved_version, arch="all",
                success=False, error_message="Could not discover available architecture packages from sources",
                cli_source=app.cli_source, cli_tag=cli_tag,
                patches_source=app.patches_source, patches_tag=patches_tag
            ))
            return targets, failures

        # 2. Download and register a target for EVERY available architecture package
        for arch in available_archs:
            safe_arch = arch.replace(" ", "")
            log_stage(f"Downloading {app.name} ({safe_arch})")
            downloaded = _fetch_package(safe_arch)
            if not downloaded:
                failures.append(BuildResult(
                    name=app.name, id=app.id, version=resolved_version, arch=safe_arch,
                    success=False, error_message=f"Failed to download package for {safe_arch}",
                    cli_source=app.cli_source, cli_tag=cli_tag,
                    patches_source=app.patches_source, patches_tag=patches_tag
                ))
                continue

            targets.append({
                **target_info_base,
                "arch": safe_arch,
                "stock_apk_path": str(downloaded)
            })

        return targets, failures

    # Specific configured architectures (e.g. ["universal"] or ["arm64-v8a", "armeabi-v7a"])
    for arch in app.arch:
        log_stage(f"Downloading {app.name} ({arch})")
        downloaded = _fetch_package(arch)
        if not downloaded:
            failures.append(BuildResult(
                name=app.name, id=app.id, version=resolved_version, arch=arch,
                success=False, error_message=f"Architecture '{arch}' not found on download providers",
                cli_source=app.cli_source, cli_tag=cli_tag,
                patches_source=app.patches_source, patches_tag=patches_tag
            ))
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
    """Build the release APK file name: {app-name}_v{version}_{arch}_{patch-maker}.apk, where patch-maker is the GitHub owner of the patches repository. Universal builds omit the arch."""
    arch_part = "" if arch == "universal" else f"_{arch}"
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
    """Generate console summary, RELEASE.md (current run), and LATEST.md (all apps)."""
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

    # Format current build lines for successful results
    repo = _get_github_repo()
    release_tag = os.environ.get("RELEASE_TAG", "").strip()

    new_app_lines: Dict[str, str] = {}
    new_source_lines: Dict[str, str] = {}

    for name, app_results in grouped.items():
        success_results = [result for result in app_results if result.success]
        if not success_results:
            continue

        first_result = success_results[0]
        version = _format_version(first_result.version)
        patches_source = first_result.patches_source or (
            apps_map[name].patches_source if apps_map and name in apps_map else (
                general.default_patches_source if general else ""
            )
        )

        target_links = []
        is_multi = len(success_results) > 1
        for result in success_results:
            has_arch = is_multi or result.arch not in ("all", "universal", "")
            arch_prefix = f"({result.arch}) " if has_arch else ""

            if repo and release_tag:
                dl_url = f"https://github.com/{repo}/releases/download/{release_tag}/{_get_result_apk_name(result)}"
                target_links.append(f"{arch_prefix}[↓]({dl_url})")
            elif arch_prefix:
                target_links.append(f"({result.arch})")

        targets_suffix = f" {'; '.join(target_links)}" if target_links else ""
        patch_tag = f" [`{_get_patch_maker(patches_source)}`]" if patches_source else ""
        new_app_lines[name] = f"{name}: {version}{patch_tag}{targets_suffix}  "

        cli_tag = first_result.cli_tag or "latest"
        cli_url = f"https://github.com/{first_result.cli_source}/releases/tag/{cli_tag}" if cli_tag != "latest" else f"https://github.com/{first_result.cli_source}/releases/latest"
        new_source_lines[first_result.cli_source] = f"{first_result.cli_source}: [{cli_tag}]({cli_url})  "

        patches_tag = first_result.patches_tag or "latest"
        patches_url = f"https://github.com/{first_result.patches_source}/releases/tag/{patches_tag}" if patches_tag != "latest" else f"https://github.com/{first_result.patches_source}/releases/latest"
        new_source_lines[first_result.patches_source] = f"{first_result.patches_source}: [{patches_tag}]({patches_url})  "

    # 1. Write RELEASE.md for Current Release (only apps built in this run)
    release_sections = []
    if new_app_lines:
        release_sections.append("## Apps\n\n" + "\n".join(new_app_lines.values()))
        release_sections.append(
            "ℹ Install [MicroG ↗](https://github.com/MorpheApp/MicroG-RE/releases/latest) "
            "to enable Google account authentication and services for Morphe apps."
        )

    if new_source_lines:
        release_sections.append("## Sources\n\n" + "\n".join(new_source_lines.values()))

    RELEASE_MD_PATH.write_text("\n\n".join(release_sections) + ("\n" if release_sections else ""), encoding="utf-8")
    log_success(f"Wrote current release notes to {RELEASE_MD_PATH.name}")

    # 2. Write LATEST.md for Pinned Release (cumulative for ALL apps)
    latest_file = LATEST_MD_PATH if LATEST_MD_PATH.is_file() else (
        RELEASE_MD_PATH if RELEASE_MD_PATH.is_file() else None
    )
    existing_apps, existing_sources = load_release_markdown(latest_file) if latest_file else ({}, {})
    existing_apps.update(new_app_lines)
    existing_sources.update(new_source_lines)

    ordered_app_lines: List[str] = []
    if apps_map:
        for app_name in apps_map:
            if app_name in existing_apps:
                ordered_app_lines.append(existing_apps[app_name])
        for app_name, line in existing_apps.items():
            if app_name not in apps_map:
                ordered_app_lines.append(line)
    else:
        ordered_app_lines = list(existing_apps.values())

    latest_sections = []
    if ordered_app_lines:
        latest_sections.append("## Apps\n\n" + "\n".join(ordered_app_lines))
        latest_sections.append(
            "ℹ Install [MicroG ↗](https://github.com/MorpheApp/MicroG-RE/releases/latest) "
            "to enable Google account authentication and services for Morphe apps."
        )

    if existing_sources:
        latest_sections.append("## Sources\n\n" + "\n".join(existing_sources.values()))

    LATEST_MD_PATH.write_text("\n\n".join(latest_sections) + ("\n" if latest_sections else ""), encoding="utf-8")
    log_success(f"Wrote pinned release notes to {LATEST_MD_PATH.name}")

    return 0 if any(r.success for r in results) else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Morphe App Builder")
    parser.add_argument("-c", "--config", default="config.toml", help="Path to config.toml")
    parser.add_argument("-a", "--app", help="Build or download only a specific app by section name (comma-separated for multiple)")
    parser.add_argument("--download-only", action="store_true", help="Download prebuilts and stock APKs only")
    parser.add_argument("--patch-only", action="store_true", help="Patch and sign pre-downloaded APKs only")
    parser.add_argument("--check-updates", action="store_true", help="Check for patch updates without building")
    parser.add_argument("--clean", action="store_true", help="Clean temp, output, RELEASE.md, and LATEST.md artifacts")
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
