#!/usr/bin/env python3
"""
Structured logger with ANSI colors and GitHub Actions group folding support.
"""

import os
import sys

IS_GITHUB_ACTIONS = os.environ.get("GITHUB_ACTIONS") == "true"
# Colors are for terminals and the Actions log, not for output piped to a file (https://no-color.org)
USE_COLORS = not os.environ.get("NO_COLOR") and (IS_GITHUB_ACTIONS or sys.stdout.isatty())

def _color(code: str) -> str:
    return f"\033[{code}m" if USE_COLORS else ""

class Colors:
    RESET = _color("0")
    BOLD = _color("1")
    RED = _color("91")
    GREEN = _color("92")
    YELLOW = _color("93")
    BLUE = _color("94")
    MAGENTA = _color("95")
    CYAN = _color("96")

def log_info(msg: str, indent: int = 0) -> None:
    pad = "  " * indent
    print(f"{pad}{Colors.CYAN}[*]{Colors.RESET} {msg}", flush=True)

def log_success(msg: str, indent: int = 0) -> None:
    pad = "  " * indent
    print(f"{pad}{Colors.GREEN}[+]{Colors.RESET} {msg}", flush=True)

def log_warn(msg: str, indent: int = 0) -> None:
    pad = "  " * indent
    print(f"{pad}{Colors.YELLOW}[!]{Colors.RESET} {msg}", flush=True)

def log_error(msg: str, indent: int = 0) -> None:
    pad = "  " * indent
    print(f"{pad}{Colors.RED}[-]{Colors.RESET} {msg}", flush=True)

def annotate_warning(title: str, msg: str) -> None:
    """Show a warning on the summary page of the GitHub Actions run. Does nothing locally."""
    if IS_GITHUB_ACTIONS:
        print(f"::warning title={title}::{' '.join(msg.split())}", flush=True)

def log_stage(msg: str) -> None:
    print(f"{Colors.BOLD}{Colors.BLUE}==>{Colors.RESET} {Colors.BOLD}{msg}{Colors.RESET}", flush=True)

def log_app_banner(index: int, total: int, name: str, app_id: str) -> None:
    line = "=" * 70
    print(f"{Colors.BOLD}{Colors.CYAN}{line}", flush=True)
    print(f"[{index}/{total}] Processing {name} ({app_id})", flush=True)
    print(f"{line}{Colors.RESET}", flush=True)

def log_summary_header(title: str) -> None:
    line = "=" * 70
    print(f"{line}\n{Colors.BOLD}{title}{Colors.RESET}\n{line}", flush=True)

def group_start(title: str) -> None:
    if IS_GITHUB_ACTIONS:
        print(f"::group::{title}", flush=True)
    else:
        print(f"\n{Colors.BOLD}{Colors.MAGENTA}--- {title} ---{Colors.RESET}", flush=True)

def group_end() -> None:
    if IS_GITHUB_ACTIONS:
        print("::endgroup::", flush=True)
