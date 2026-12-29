#!/usr/bin/env python3
"""Copy clean Agora runtime files from this repo to the local AGY global plugins directory."""
from __future__ import annotations

import argparse
from pathlib import Path
import shutil
import sys

sys.dont_write_bytecode = True

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DEST = Path.home() / ".gemini" / "config" / "plugins" / "agora"

INCLUDE_ITEMS = (
    "plugin.json",
    "mcp_config.json",
    "hooks.json",
    "README.md",
    "assets",
    "rules",
    "skills",
    "agents",
    "hooks",
    "server",
    "ui/dist",
)

IGNORE_NAMES = {"__pycache__", "node_modules", ".git", ".pytest_cache"}
IGNORE_SUFFIXES = {".pyc", ".pyo", ".sqlite3", ".sqlite3-wal", ".sqlite3-shm", ".log"}


def _ignore(directory: str, names: list[str]) -> set[str]:
    skipped: set[str] = set()
    for n in names:
        if n in IGNORE_NAMES or any(n.endswith(s) for s in IGNORE_SUFFIXES):
            skipped.add(n)
    return skipped


def sync(dest: Path) -> None:
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True, exist_ok=True)
    for rel in INCLUDE_ITEMS:
        src = REPO_ROOT / rel
        if not src.exists():
            continue
        dst = dest / rel
        if src.is_dir():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(src, dst, ignore=_ignore)
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
    print(f"Synced Agora plugin runtime to: {dest}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dest", type=Path, default=DEFAULT_DEST)
    args = parser.parse_args()
    sync(args.dest.resolve())
    return 0


if __name__ == "__main__":
    sys.exit(main())
