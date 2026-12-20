#!/usr/bin/env python3
"""
BaseDownloader abstract interface.
"""

import re
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Optional

def mentions_version(text: str, version: str) -> bool:
    """Whether a page title or link text names exactly this version: '1.2.3' is not in 'App 11.2.3' or 'App 1.2.34'."""
    return re.search(rf"(?<![\d.]){re.escape(version)}(?!\.?\d)", text) is not None


class SourceError(Exception):
    """The source itself could not be read, so nothing is known about the version. The message says why."""


class BaseDownloader(ABC):
    @property
    @abstractmethod
    def name(self) -> str:
        """Provider short slug (e.g. apkmirror, apkpure, etc.)"""
        pass

    @property
    @abstractmethod
    def display_name(self) -> str:
        """Provider human-readable display name (e.g. APKMirror, APKPure, etc.)"""
        pass

    def get_available_architectures(self, url: str, version: str) -> list[str]:
        """Fetch list of available architectures/packages for a given version, if supported."""
        return []

    @abstractmethod
    def download(
        self,
        url: str,
        version: str,
        arch: str,
        dpi: str,
        output_path: Path,
        app_id: str = ""
    ) -> Optional[Path]:
        """
        Download the APK or APK bundle for the given version and target specs.
        Returns the path to the downloaded file (.apk, .apkm, .xapk) if successful, None otherwise.
        """
        pass

