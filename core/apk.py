#!/usr/bin/env python3
"""
APK manipulation utilities: APKEditor bundle merger, stock APK checks, and apksigner.
"""

import shutil
import subprocess
import zipfile
from pathlib import Path
from typing import Optional

from core.github import github_client
from core.http import http_client
from core.java import find_java, java_env, run_jar
from core.logger import log_info, log_success, log_warn, log_error

BIN_DIR = Path(__file__).resolve().parent.parent / "bin"
APK_EDITOR = BIN_DIR / "APKEditor.jar"
APK_SIGNER = BIN_DIR / "apksigner.jar"

ARCH_ALIAS_MAP = {
    "arm64": "arm64-v8a",
    "arm64-v8a": "arm64-v8a",
    "arm": "armeabi-v7a",
    "armeabi": "armeabi-v7a",
    "armeabi-v7a": "armeabi-v7a",
    "x86": "x86",
    "x86_64": "x86_64",
}

def ensure_keystore(
    keystore_path: Path,
    keystore_alias: str = "vietanhbui2000",
    keystore_password: str = "1234567890",
    output_dir: Optional[Path] = None
) -> bool:
    """Ensure a valid keystore exists; generate a default one using keytool if missing."""
    if keystore_path.is_file() and keystore_path.stat().st_size > 0:
        return True

    keystore_path.parent.mkdir(parents=True, exist_ok=True)
    log_info(f"Generating {keystore_path.name}...")

    cmd = [
        str(Path(find_java()).with_name("keytool")), "-genkeypair", "-v",
        "-keystore", str(keystore_path),
        "-storetype", "PKCS12",
        "-alias", keystore_alias,
        "-keyalg", "RSA",
        "-keysize", "2048",
        "-validity", "10000",
        "-storepass", keystore_password,
        "-keypass", keystore_password,
        "-dname", f"CN={keystore_alias}, O=Morphe"
    ]

    try:
        result = subprocess.run(cmd, capture_output=True, text=True, check=False, env=java_env())
        if result.returncode == 0 and keystore_path.is_file() and keystore_path.stat().st_size > 0:
            log_success(f"Generated {keystore_path.name}")
            if output_dir:
                out_dir = Path(output_dir)
                out_dir.mkdir(parents=True, exist_ok=True)
                out_keystore = out_dir / keystore_path.name
                shutil.copy2(keystore_path, out_keystore)
                archive_path = out_dir / f"{keystore_path.stem}.zip"
                with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_DEFLATED) as zf:
                    zf.write(keystore_path, arcname=keystore_path.name)
                log_success(f"Copied {keystore_path.name} and {archive_path.name} to build/output/")
            return True
        log_error(f"Could not generate {keystore_path.name}: {(result.stderr or result.stdout).strip()}")
    except Exception as e:
        log_error(f"Could not run keytool: {e}")

    return False

def _resolve_apk_editor_asset() -> Optional[dict]:
    """Resolve the latest APKEditor JAR asset from GitHub."""
    release = github_client.get_release("REAndroid/APKEditor", "latest")
    if release:
        for asset in release.get("assets", []):
            name = asset.get("name", "")
            if name.startswith("APKEditor") and name.endswith(".jar"):
                return asset
    return None

def download_apk_editor() -> None:
    """Download APKEditor.jar unless it is there from an earlier run. Only split bundles need it, so a failure does not stop the build."""
    if zipfile.is_zipfile(APK_EDITOR):
        log_success(f"Reused {APK_EDITOR.name} from an earlier run", indent=1)
        return
    log_info(f"Downloading {APK_EDITOR.name}...", indent=1)
    asset = _resolve_apk_editor_asset()
    if asset and http_client.download_file(asset.get("browser_download_url", ""), APK_EDITOR):
        log_success(f"Downloaded {APK_EDITOR.name} from GitHub", indent=1)
    else:
        log_warn(f"Could not download {APK_EDITOR.name}, so split bundles cannot be merged", indent=1)

def merge_bundle(
    bundle_path: Path,
    output_path: Path,
    keystore_path: Path,
    keystore_alias: str,
    keystore_password: str
) -> bool:
    """Merge a split APK bundle (.apkm, .xapk, or split zip) into a standalone, signed APK."""
    if not APK_EDITOR.is_file():
        log_error(f"{APK_EDITOR.name} is missing, run the download again", indent=2)
        return False

    output_path.parent.mkdir(parents=True, exist_ok=True)
    temp_unsigned_path = output_path.parent / f"{output_path.name}.unsigned.apk"

    try:
        result = run_jar(APK_EDITOR, "merge", "-i", str(bundle_path), "-o", str(temp_unsigned_path), "-clean-meta", "-f")
        if result.returncode != 0 or not zipfile.is_zipfile(temp_unsigned_path):
            log_error(f"Could not merge {bundle_path.name}: {(result.stderr or result.stdout).strip()}", indent=2)
            return False
        return sign_apk(
            apk_path=temp_unsigned_path,
            keystore_path=keystore_path,
            keystore_alias=keystore_alias,
            keystore_password=keystore_password,
            output_path=output_path
        )
    except Exception as e:
        log_error(f"Could not run APKEditor: {e}", indent=2)
    finally:
        temp_unsigned_path.unlink(missing_ok=True)

    return False

def get_apk_architectures(apk_path: Path) -> list[str]:
    """Inspect native architectures contained within an APK."""
    if not apk_path.is_file():
        return []

    abis = set()

    try:
        with zipfile.ZipFile(apk_path, "r") as z:
            for name in z.namelist():
                if name.startswith("lib/"):
                    parts = name.split("/")
                    if len(parts) >= 2 and parts[1]:
                        norm = ARCH_ALIAS_MAP.get(parts[1], parts[1])
                        abis.add(norm)
                elif name.endswith(".apk"):
                    name_lower = name.lower()
                    if "arm64" in name_lower or "arm64_v8a" in name_lower:
                        abis.add("arm64-v8a")
                    if "armeabi_v7a" in name_lower or "armeabi-v7a" in name_lower or "arm-v7a" in name_lower or "arm_v7a" in name_lower:
                        abis.add("armeabi-v7a")
                    if "x86_64" in name_lower:
                        abis.add("x86_64")
                    elif "x86" in name_lower:
                        abis.add("x86")
    except Exception as e:
        log_warn(f"Could not read the architectures of {apk_path.name}: {e}", indent=2)

    order = ["arm64-v8a", "armeabi-v7a", "x86_64", "x86"]
    return sorted(list(abis), key=lambda x: order.index(x) if x in order else 99)

def check_stock_architecture(apk_path: Path, arch: str) -> Optional[str]:
    """
    Check that a downloaded stock APK or bundle holds native libraries for every requested ABI. Returns what is wrong
    with it, or None if it is fine. Apps without native libraries fit all ABIs.
    """
    if arch in ("universal", "all", ""):
        return None
    wanted = {ARCH_ALIAS_MAP.get(a, a) for a in arch.split("+")}
    available = get_apk_architectures(apk_path)
    if available and not wanted <= set(available):
        return f"it is built for {', '.join(available)}, not {arch}"
    return None

def sign_apk(
    apk_path: Path,
    keystore_path: Path,
    keystore_alias: str,
    keystore_password: str,
    output_path: Path
) -> bool:
    """Sign an APK using apksigner with PKCS12 keystore. A failed run leaves no file at output_path, so it can never be released."""
    if not APK_SIGNER.is_file():
        log_error("apksigner.jar is missing", indent=2)
        return False


    try:
        result = run_jar(
            APK_SIGNER, "sign",
            "--ks", str(keystore_path),
            "--ks-type", "PKCS12",
            "--ks-pass", f"pass:{keystore_password}",
            "--key-pass", f"pass:{keystore_password}",
            "--ks-key-alias", keystore_alias,
            # v4 only serves incremental adb installs and leaves an .idsig file next to the APK
            "--v4-signing-enabled", "false",
            "--out", str(output_path),
            str(apk_path)
        )
        if result.returncode == 0 and zipfile.is_zipfile(output_path):
            return True
        log_error(f"Could not sign {output_path.name}: {(result.stderr or result.stdout).strip()}", indent=2)
    except Exception as e:
        log_error(f"Could not run apksigner: {e}", indent=2)

    output_path.unlink(missing_ok=True)
    return False
