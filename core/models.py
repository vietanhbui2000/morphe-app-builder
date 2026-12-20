#!/usr/bin/env python3
"""
Data models for configuration and patcher results.
"""

from dataclasses import dataclass, field
from typing import Any, Optional


@dataclass
class GeneralConfig:
    keystore: str = "keystore.keystore"
    keystore_alias: str = "vietanhbui2000"
    keystore_password: str = "1234567890"
    default_cli_source: str = "MorpheApp/morphe-desktop"
    default_cli_version: str = "latest"
    default_patches_source: str = "MorpheApp/morphe-patches"
    default_patches_version: str = "latest"


@dataclass
class AppConfig:
    name: str
    id: str
    enabled: bool = True
    version: str = "auto"
    arch: list[str] = field(default_factory=lambda: ["auto"])
    dpi: str = ""
    apkmirror_url: Optional[str] = None
    apkpure_url: Optional[str] = None
    ia_url: Optional[str] = None
    direct_url: Optional[str] = None
    cli_source: str = ""
    cli_version: str = "latest"
    patches_source: str = ""
    patches_version: str = "latest"
    exclusive_patches: bool = False
    included_patches: list[str] = field(default_factory=list)
    excluded_patches: list[str] = field(default_factory=list)
    patcher_args: str = ""
    options: dict[str, dict[str, Any]] = field(default_factory=dict)


@dataclass
class PatchOutcome:
    """What a patcher run did. error_message is set only if the run produced no usable APK."""
    error_message: Optional[str] = None
    applied_patches: list[str] = field(default_factory=list)
    failed_patches: list[str] = field(default_factory=list)
