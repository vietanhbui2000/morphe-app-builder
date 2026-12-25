#!/usr/bin/env python3
"""
Morphe CLI Patcher: compatible version resolver, options JSON generator, and patch runner.
"""

import json
import re
import shlex
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Optional

from core.java import find_java, java_env, run_jar
from core.logger import log_info, log_warn, log_error
from core.models import AppConfig, PatchOutcome
from patchers.base import BasePatcher, VersionResolutionError

def _version_key(version: str):
    """Sort key for semantic / numeric versions (e.g. '21.18.168' -> [21, 18, 168])."""
    parts = re.findall(r"\d+", version)
    return [int(p) for p in parts] if parts else [0]

# One version of list-versions output, such as "21.35.448 (139 patches)" or "5.2 build 7 [versionCodes: ARM64_V8A=70] (1 patch)"
VERSION_LINE_RE = re.compile(r"^(\d.*?)(?: \[versionCodes: [^\]]*\])? \((\d+) patch(?:es)?\)$")

def _parse_version_counts(output: str, app_id: str) -> Optional[dict[str, int]]:
    """
    Read {version: number of patches that support it} for one app from list-versions output. Empty if the patches support
    any version, None if the app is not listed. Only lines of the app's own block count: log lines hold other numbers
    that look like versions, such as the one in the patch bundle's file name.
    """
    counts: Optional[dict[str, int]] = None
    for line in output.splitlines():
        line = line.strip()
        if "Package name: " in line:
            if counts is not None:
                break
            if line.split("Package name: ", 1)[1] == app_id:
                counts = {}
        elif counts is not None and (match := VERSION_LINE_RE.match(line)):
            counts[match.group(1)] = int(match.group(2))
    return counts

# The patch that lets Google apps sign in without root, under its current name and the one before Morphe patches 2.8.0
MICROG_PATCH_RE = re.compile(r"^(?:MicroG|GmsCore) support\b", re.IGNORECASE)

class MorphePatcher(BasePatcher):
    @property
    def name(self) -> str:
        return "morphe"

    def get_compatible_version(
        self,
        cli_path: Path,
        patches_path: Path,
        app_id: str,
        mode: str = "auto"
    ) -> str:
        """Ask Morphe CLI which app versions the patch bundle supports and pick one for this mode."""
        args = ["list-versions", "--patches", str(patches_path), "-f", app_id]
        if mode == "beta":
            args.append("-x")

        result = run_jar(cli_path, *args)
        if result.returncode != 0:
            raise VersionResolutionError(f"Morphe CLI could not read {patches_path.name}: {(result.stderr or result.stdout).strip()}")

        version_counts = _parse_version_counts(result.stdout, app_id)
        if version_counts is None:
            # No entry at all. Patches that are off by default do not count, so check whether those are the only ones.
            result = run_jar(cli_path, *args, "-u")
            version_counts = _parse_version_counts(result.stdout, app_id)
            if version_counts is None:
                raise VersionResolutionError(f"{patches_path.stem} has no patches for {app_id}")
            log_warn(f"All patches for {app_id} are off by default. Turn on the ones you want with 'included_patches'", indent=1)
        if not version_counts:
            raise VersionResolutionError(f"{patches_path.stem} supports any version of {app_id}. Set an exact 'version' in config.toml")

        if mode == "auto":
            # Most patches first, then the newest version among those
            most_patches = max(version_counts.values())
            return max((v for v, count in version_counts.items() if count == most_patches), key=_version_key)
        return max(version_counts, key=_version_key)

    def _build_options_json(self, options_dict: dict[str, dict[str, Any]], output_path: Path) -> bool:
        """
        Converts config.toml [App.options] dictionary to Morphe options format:
        [
          {
            "patches": {
              "Patch Name": {
                "options": {
                  "optionKey": "optionValue"
                }
              }
            }
          }
        ]
        """
        patches_obj = {}
        for patch_name, patch_opts in options_dict.items():
            if isinstance(patch_opts, dict) and patch_opts:
                patches_obj[patch_name] = {
                    "options": patch_opts
                }

        if not patches_obj:
            return False

        payload = [
            {
              "patches": patches_obj
            }
        ]

        with open(output_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        return True

    def _read_report(self, report: dict[str, Any], app_id: str, version: str) -> PatchOutcome:
        """
        Turn Morphe CLI's --result-file report into an outcome. With --force and --continue-on-error the CLI also exits
        with 0 when no patch was applied or when the stock APK is another app or version, so those are checked here.
        A failed MicroG patch is an error too: the app cannot sign in without it, so the last good build is worth keeping.
        """
        outcome = PatchOutcome(
            applied_patches=report.get("appliedPatches", []),
            failed_patches=[failed["name"] for failed in report.get("failedPatches", [])],
        )
        stock_id, stock_version = report.get("packageName"), report.get("packageVersion")
        if (stock_id, stock_version) != (app_id, version):
            outcome.error_message = f"stock APK is {stock_id} {stock_version}, not {app_id} {version}"
        elif not outcome.applied_patches:
            outcome.error_message = "no patch was applied"
            if outcome.failed_patches:
                outcome.error_message += f", {len(outcome.failed_patches)} failed"
        elif microg_patch := next((name for name in outcome.failed_patches if MICROG_PATCH_RE.match(name)), None):
            outcome.error_message = f"required patch '{microg_patch}' failed"
        return outcome

    def patch(
        self,
        cli_path: Path,
        patches_path: Path,
        stock_apk_path: Path,
        output_path: Path,
        app_config: AppConfig,
        version: str,
        keystore_path: Path,
        keystore_alias: str,
        keystore_password: str
    ) -> PatchOutcome:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        temp_dir = Path(tempfile.mkdtemp(prefix="morphe_patch_"))
        options_path = temp_dir / "options.json"
        report_path = temp_dir / "report.json"

        try:
            cmd = [
                find_java(), "-jar", str(cli_path),
                "patch",
                "-p", str(patches_path)
            ]

            if app_config.exclusive_patches:
                cmd.append("--exclusive")

            for included in app_config.included_patches:
                cmd.extend(["-e", included])

            for excluded in app_config.excluded_patches:
                cmd.extend(["-d", excluded])

            if app_config.patcher_args:
                cmd.extend(shlex.split(app_config.patcher_args))

            if app_config.options and self._build_options_json(app_config.options, options_path):
                cmd.extend(["--options-file", str(options_path)])

            if keystore_path.is_file():
                cmd.extend([
                    "--keystore", str(keystore_path),
                    "--keystore-entry-alias", keystore_alias,
                    "--keystore-password", keystore_password,
                    "--keystore-entry-password", keystore_password,
                ])

            cmd.extend([
                "--force",
                "--continue-on-error",
                "-t", str(temp_dir / "work"),
                "--result-file", str(report_path),
                "-o", str(output_path),
                str(stock_apk_path)
            ])

            log_info("Running Morphe CLI...", indent=2)

            process = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                env=java_env()
            )

            # Stream output
            for line in iter(process.stdout.readline, ''):
                line_str = line.strip()
                if not line_str or line_str.startswith("DEBUG:"):
                    continue
                if line_str.startswith("INFO:") or line_str.startswith("Applied:"):
                    log_info(line_str, indent=3)
                elif line_str.startswith("WARN:") or "ERROR" in line_str or "FATAL" in line_str or "Exception" in line_str:
                    log_warn(line_str, indent=3)

            process.stdout.close()
            return_code = process.wait()

            report = json.loads(report_path.read_text(encoding="utf-8")) if report_path.is_file() else {}
            outcome = self._read_report(report, app_config.id, version)
            if return_code != 0 or not output_path.is_file() or output_path.stat().st_size == 0:
                reason = report.get("failureReason") or f"exit code {return_code}"
                outcome.error_message = f"Morphe CLI failed: {reason}"
            if outcome.error_message:
                log_error(outcome.error_message[0].upper() + outcome.error_message[1:], indent=2)
            elif outcome.failed_patches:
                log_warn(f"Patches that failed: {', '.join(outcome.failed_patches)}", indent=2)
            return outcome
        except Exception as e:
            log_error(f"Could not run Morphe CLI: {e}", indent=2)
            return PatchOutcome(error_message=f"could not run Morphe CLI: {e}")
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

morphe_patcher = MorphePatcher()
