#!/usr/bin/env python3
"""
BasePatcher abstract interface.
"""

from abc import ABC, abstractmethod
from pathlib import Path

from core.models import AppConfig, PatchOutcome

class VersionResolutionError(Exception):
    """The patch bundle names no version to build. The message says why."""

class BasePatcher(ABC):
    @property
    @abstractmethod
    def name(self) -> str:
        pass

    @abstractmethod
    def get_compatible_version(
        self,
        cli_path: Path,
        patches_path: Path,
        app_id: str,
        mode: str = "auto"
    ) -> str:
        """
        Query patch bundle to find compatible version ('auto' for all patches, 'latest' for newest, 'beta' for beta/pre-release).
        Raises VersionResolutionError if there is none.
        """
        pass

    @abstractmethod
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
        """Run patching process and write final APK. The outcome has an error_message if the APK must not be released."""
        pass
