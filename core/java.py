#!/usr/bin/env python3
"""
Java runtime lookup, and the environment that Java subprocesses run in.
"""

import functools
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import List, Optional

MIN_JAVA_VERSION = 21

# Patch bundles are third-party code that runs inside the Java process, so it only gets the variables it needs.
# Everything else, GITHUB_TOKEN above all, stays out of its environment.
ENV_ALLOWLIST = (
    "PATH", "HOME", "USER", "JAVA_HOME", "JAVA_TOOL_OPTIONS", "TMPDIR", "TMP", "TEMP", "LANG", "LC_ALL", "TZ",
    "SYSTEMROOT", "USERPROFILE", "APPDATA", "LOCALAPPDATA",
)


class JavaNotFoundError(RuntimeError):
    """No usable Java runtime on this machine."""


def java_env() -> dict[str, str]:
    return {key: os.environ[key] for key in ENV_ALLOWLIST if key in os.environ}


def _java_candidates() -> List[str]:
    """Java executables to try, in order: JAVA_HOME, PATH, then the places macOS keeps JDKs that are not on PATH."""
    candidates: List[Optional[str]] = []
    if os.environ.get("JAVA_HOME"):
        candidates.append(str(Path(os.environ["JAVA_HOME"]) / "bin" / "java"))
    candidates.append(shutil.which("java"))
    if sys.platform == "darwin":
        for prefix in ("/opt/homebrew/opt", "/usr/local/opt"):
            candidates += [f"{prefix}/openjdk@{MIN_JAVA_VERSION}/bin/java", f"{prefix}/openjdk/bin/java"]
        java_home = subprocess.run(["/usr/libexec/java_home", "-v", f"{MIN_JAVA_VERSION}+"], capture_output=True, text=True, check=False)
        if java_home.returncode == 0:
            candidates.append(f"{java_home.stdout.strip()}/bin/java")
    return [c for c in dict.fromkeys(candidates) if c]


def _java_major_version(java: str) -> Optional[int]:
    """Major version of a Java executable. None if it does not run, such as the macOS /usr/bin/java stub without a JDK."""
    try:
        result = subprocess.run([java, "-version"], capture_output=True, text=True, check=False, env=java_env())
    except OSError:
        return None
    match = re.search(r'version "(\d+)', result.stderr + result.stdout)
    return int(match.group(1)) if result.returncode == 0 and match else None


@functools.lru_cache(maxsize=None)
def find_java() -> str:
    """Path of the first Java runtime that is new enough. Raises JavaNotFoundError if there is none."""
    too_old: List[str] = []
    for java in _java_candidates():
        major = _java_major_version(java)
        if major is None:
            continue
        if major >= MIN_JAVA_VERSION:
            return java
        too_old.append(f"{java} is Java {major}")
    found = f" ({'; '.join(too_old)})" if too_old else ""
    raise JavaNotFoundError(
        f"Java {MIN_JAVA_VERSION}+ is required{found}. Install it (macOS: brew install openjdk@{MIN_JAVA_VERSION}, "
        f"Debian/Ubuntu: apt install openjdk-{MIN_JAVA_VERSION}-jre-headless) or point JAVA_HOME to one"
    )


def run_jar(jar_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Run a JAR to completion and capture its output."""
    return subprocess.run([find_java(), "-jar", str(jar_path), *args], capture_output=True, text=True, check=False, env=java_env())
