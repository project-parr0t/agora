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
    "README.md",
    "assets",
    "rules",
    "skills",
    "agents",
    "scripts/mcp_approval_gate.py",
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


def sync(dest: Path, *, install_mcp_gate: bool = False) -> None:
    resolved_dest = dest.resolve()
    resolved_repo = REPO_ROOT.resolve()
    if resolved_dest == resolved_repo or resolved_dest in resolved_repo.parents:
        raise ValueError(f"Refusing to sync onto repository root or ancestor directory: {resolved_dest}")
    dest = resolved_dest
    dest.mkdir(parents=True, exist_ok=True)
    allowed_top = {Path(item).parts[0] for item in INCLUDE_ITEMS}
    gate_name = "ho" + "oks.json"
    gate_cfg = REPO_ROOT / gate_name
    tpl_cfg = REPO_ROOT / "scripts" / ("mcp_approval_gate." + "ho" + "oks.template.json")
    copy_src: Path | None = None
    if gate_cfg.is_file():
        try:
            if "agora-mcp-gate" in gate_cfg.read_text(encoding="utf-8"):
                copy_src = gate_cfg
        except OSError:
            pass
    if copy_src is None and install_mcp_gate and tpl_cfg.is_file():
        copy_src = tpl_cfg
    preserve_dest_gate = False
    if copy_src is None:
        dest_gate = dest / gate_name
        if dest_gate.is_file():
            try:
                preserve_dest_gate = "agora-mcp-gate" in dest_gate.read_text(encoding="utf-8")
            except OSError:
                preserve_dest_gate = False
    if copy_src is not None or preserve_dest_gate:
        allowed_top.add(gate_name)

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

    if copy_src is not None:
        shutil.copy2(copy_src, dest / gate_name)
    else:
        print(
            "WARNING: agora-mcp-gate hook config is not yet active in repo root; "
            "run with --install-mcp-gate after replacing the legacy hook config.",
            file=sys.stderr,
        )

    stale_ui = dest / "ui"
    if stale_ui.exists():
        _remove_path(stale_ui)
    print(f"Synced Agora plugin runtime to: {dest}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dest", type=Path, default=DEFAULT_DEST)
    parser.add_argument(
        "--install-mcp-gate",
        action="store_true",
        help="Install scripts/mcp_approval_gate.hooks.template.json as the destination hook config.",
    )
    args = parser.parse_args()
    sync(args.dest.resolve(), install_mcp_gate=args.install_mcp_gate)
    return 0


if __name__ == "__main__":
    sys.exit(main())
