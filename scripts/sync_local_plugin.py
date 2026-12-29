#!/usr/bin/env python3
"""Copy clean Agora runtime files from this repo to the local AGY global plugins directory."""
from __future__ import annotations

import argparse
from pathlib import Path
import shutil
import sys
import time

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
    "sidecars",
)

IGNORE_NAMES = {"__pycache__", "node_modules", ".git", ".pytest_cache"}
IGNORE_SUFFIXES = {".pyc", ".pyo", ".sqlite3", ".sqlite3-wal", ".sqlite3-shm", ".log"}


def _is_ignored(name: str) -> bool:
    return name in IGNORE_NAMES or any(name.endswith(s) for s in IGNORE_SUFFIXES)


def _remove_path(path: Path, retries: int = 8, delay_sec: float = 0.15) -> None:
    if not path.exists() and not path.is_symlink():
        return
    last_err: Exception | None = None
    for attempt in range(retries):
        try:
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink()
            return
        except PermissionError as exc:
            last_err = exc
            if attempt + 1 < retries:
                time.sleep(delay_sec)
    if last_err is not None:
        raise last_err


def _mirror_dir(src: Path, dst: Path) -> None:
    """Sync directory tree in-place so live running sidecars/MCP processes keep CWD handles."""
    dst.mkdir(parents=True, exist_ok=True)
    src_entries = {p.name: p for p in src.iterdir() if not _is_ignored(p.name)}
    for existing in list(dst.iterdir()):
        if existing.name not in src_entries or _is_ignored(existing.name):
            _remove_path(existing)
    for name, src_child in src_entries.items():
        dst_child = dst / name
        if src_child.is_dir():
            if dst_child.exists() and not dst_child.is_dir():
                _remove_path(dst_child)
            _mirror_dir(src_child, dst_child)
        else:
            if dst_child.exists() and dst_child.is_dir():
                _remove_path(dst_child)
            shutil.copy2(src_child, dst_child)


def sync(dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    allowed_top = set(INCLUDE_ITEMS)
    for child in list(dest.iterdir()):
        if child.name not in allowed_top:
            _remove_path(child)

    for rel in INCLUDE_ITEMS:
        src = REPO_ROOT / rel
        if not src.exists():
            continue
        dst = dest / rel
        if src.is_dir():
            if dst.exists() and not dst.is_dir():
                _remove_path(dst)
            _mirror_dir(src, dst)
        else:
            if dst.exists() and dst.is_dir():
                _remove_path(dst)
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)

    stale_ui = dest / "ui"
    if stale_ui.exists():
        _remove_path(stale_ui)
    print(f"Synced Agora plugin runtime to: {dest}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dest", type=Path, default=DEFAULT_DEST)
    args = parser.parse_args()
    sync(args.dest.resolve())
    return 0


if __name__ == "__main__":
    sys.exit(main())
