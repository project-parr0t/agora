#!/usr/bin/env python3
"""Safely sync the self-contained Agora Claude Code plugin to a dedicated directory.

Copies `claude-plugin/` contents plus the pure-Python `server/` runtime and
vanilla static `sidecars/agora_board/` assets (no `main.mjs`, no `package.json`,
no `node_modules`, no `.ts`/`.tsx`). Refuses unsafe destinations including the
repository root, repository ancestors/subdirectories, the AGY global plugin
directory, the user home root, filesystem roots, and non-empty unrelated folders.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import sys
import time
from typing import Any

sys.dont_write_bytecode = True

REPO_ROOT = Path(__file__).resolve().parent.parent
CLAUDE_SRC_DIR = REPO_ROOT / "claude-plugin"
DEFAULT_DEST = Path.home() / ".claude" / "plugins" / "agora"
AGY_PLUGIN_DIR = Path.home() / ".gemini" / "config" / "plugins" / "agora"

CLAUDE_INCLUDE_ITEMS = (
    ".claude-plugin",
    "skills",
    "scripts",
    "README.md",
)

STATIC_BOARD_FILES = (
    "index.html",
    "styles.css",
    "hive.css",
    "hive.js",
    "mcp_bridge.js",
    "app.js",
)

REQUIRED_SKILLS = ("agora", "agora-expert", "agora-cluster", "agora-dogfight", "agora-providers")
IGNORE_NAMES = {"__pycache__", "node_modules", ".git", ".pytest_cache"}
IGNORE_SUFFIXES = (".pyc", ".pyo", ".sqlite3", ".sqlite3-wal", ".sqlite3-shm", ".log", ".ts", ".tsx")
FORBIDDEN_NAMES = {"package-lock.json", "node_modules"}
FORBIDDEN_PREFIXES = ("vite.config.",)


def _is_ignored(name: str) -> bool:
    low = name.lower()
    return (
        name in IGNORE_NAMES
        or any(low.endswith(s) for s in IGNORE_SUFFIXES)
        or low.startswith(FORBIDDEN_PREFIXES)
    )


def _is_same_or_child(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def validate_destination(dest: Path) -> Path:
    """Validate that `dest` is safe to sync into; raise ValueError otherwise."""
    resolved_dest = dest.resolve()
    resolved_repo = REPO_ROOT.resolve()
    resolved_home = Path.home().resolve()
    resolved_agy = AGY_PLUGIN_DIR.resolve()

    if resolved_dest == resolved_dest.parent:
        raise ValueError(f"Refusing to sync onto filesystem root: {resolved_dest}")
    if resolved_dest == resolved_home:
        raise ValueError(f"Refusing to sync onto user home directory: {resolved_dest}")
    if resolved_dest == resolved_repo or resolved_dest in resolved_repo.parents:
        raise ValueError(f"Refusing to sync onto repository root or ancestor directory: {resolved_dest}")
    if _is_same_or_child(resolved_dest, resolved_repo):
        raise ValueError(f"Refusing to sync inside repository working tree: {resolved_dest}")
    if (
        resolved_dest == resolved_agy
        or resolved_dest in resolved_agy.parents
        or _is_same_or_child(resolved_dest, resolved_agy)
    ):
        raise ValueError(f"Refusing to touch AGY global plugin directory: {resolved_dest}")

    if resolved_dest.exists():
        if not resolved_dest.is_dir():
            raise ValueError(f"Destination exists and is not a directory: {resolved_dest}")
        entries = list(resolved_dest.iterdir())
        if entries:
            manifest = resolved_dest / ".claude-plugin" / "plugin.json"
            is_agora_claude = False
            if manifest.is_file():
                try:
                    data = json.loads(manifest.read_text(encoding="utf-8"))
                    is_agora_claude = isinstance(data, dict) and data.get("name") == "agora"
                except (OSError, json.JSONDecodeError):
                    is_agora_claude = False
            if not is_agora_claude:
                raise ValueError(
                    f"Refusing to overwrite non-empty unrelated directory (missing Agora .claude-plugin/plugin.json): {resolved_dest}"
                )
    return resolved_dest


def _assert_inside(target: Path, root: Path) -> None:
    try:
        target.resolve().relative_to(root.resolve())
    except ValueError as exc:
        raise ValueError(f"SECURITY_ERROR: Path escapes target directory ({target} not inside {root}).") from exc


def _remove_path(path: Path, retries: int = 8, delay_sec: float = 0.1) -> None:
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


def collect_sync_manifest() -> list[tuple[Path, str]]:
    """Return sorted list of (source_file, relative_dest_posix) pairs."""
    pairs: list[tuple[Path, str]] = []

    def _walk_dir(src_root: Path, dest_prefix: str) -> None:
        if not src_root.is_dir():
            return
        for dirpath, dirnames, filenames in os.walk(src_root):
            dirnames[:] = sorted(d for d in dirnames if not _is_ignored(d))
            cur = Path(dirpath)
            for fn in sorted(filenames):
                if _is_ignored(fn):
                    continue
                src_file = cur / fn
                if src_file.is_symlink():
                    continue
                rel = src_file.relative_to(src_root).as_posix()
                dest_rel = f"{dest_prefix}/{rel}" if dest_prefix else rel
                pairs.append((src_file, dest_rel))

    for item in CLAUDE_INCLUDE_ITEMS:
        src = CLAUDE_SRC_DIR / item
        if src.is_dir():
            _walk_dir(src, item)
        elif src.is_file() and not _is_ignored(src.name):
            pairs.append((src, item))

    _walk_dir(REPO_ROOT / "server", "server")

    board_dir = REPO_ROOT / "sidecars" / "agora_board"
    for fn in STATIC_BOARD_FILES:
        src_file = board_dir / fn
        if src_file.is_file():
            pairs.append((src_file, f"sidecars/agora_board/{fn}"))

    pairs.sort(key=lambda pair: pair[1])
    return pairs


def check_layout(root: Path, *, is_source: bool = False) -> dict[str, Any]:
    """Read-only verification of Claude plugin manifest, skills, scripts, and runtime files."""
    errors: list[str] = []
    manifest_path = (root / ".claude-plugin" / "plugin.json") if not is_source else (CLAUDE_SRC_DIR / ".claude-plugin" / "plugin.json")
    skills_base = (root / "skills") if not is_source else (CLAUDE_SRC_DIR / "skills")
    scripts_base = (root / "scripts") if not is_source else (CLAUDE_SRC_DIR / "scripts")
    server_base = root / "server"
    board_base = root / "sidecars" / "agora_board"

    if not manifest_path.is_file():
        errors.append(f"Missing manifest: {manifest_path}")
    else:
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if not isinstance(manifest, dict) or manifest.get("name") != "agora" or not manifest.get("version"):
                errors.append("Invalid .claude-plugin/plugin.json (requires object with name='agora' and version).")
        except (OSError, json.JSONDecodeError) as exc:
            errors.append(f"Unreadable manifest JSON: {exc}")

    for skill in REQUIRED_SKILLS:
        skill_md = skills_base / skill / "SKILL.md"
        if not skill_md.is_file():
            errors.append(f"Missing skill: {skill_md}")

    for script_name in ("agora_cli.py", "web_board_cli.py"):
        if not (scripts_base / script_name).is_file():
            errors.append(f"Missing CLI script: {scripts_base / script_name}")

    for server_req in ("mcp_server.py", "sidecar_api.py", "web_board.py"):
        if not (server_base / server_req).is_file():
            errors.append(f"Missing server runtime module: {server_base / server_req}")

    for asset in STATIC_BOARD_FILES:
        if not (board_base / asset).is_file():
            errors.append(f"Missing static Web Board asset: {board_base / asset}")

    scan_roots = [CLAUDE_SRC_DIR] if is_source else [root]
    for sroot in scan_roots:
        if not sroot.exists():
            continue
        for dirpath, dirnames, filenames in os.walk(sroot):
            for d in list(dirnames):
                if d in FORBIDDEN_NAMES:
                    errors.append(f"Forbidden directory present: {Path(dirpath) / d}")
            for fn in filenames:
                low = fn.lower()
                if low.endswith((".ts", ".tsx")) or low.startswith(FORBIDDEN_PREFIXES) or low in FORBIDDEN_NAMES:
                    errors.append(f"Forbidden file present: {Path(dirpath) / fn}")

    if not is_source:
        expected_map = {rel: src for src, rel in collect_sync_manifest()}
        for rel, src_file in expected_map.items():
            dst_file = root / rel
            if not dst_file.is_file():
                errors.append(f"Missing synced file: {rel}")
            else:
                try:
                    if dst_file.read_bytes() != src_file.read_bytes():
                        errors.append(f"Content drift: {rel}")
                except OSError as exc:
                    errors.append(f"Failed comparing {rel}: {exc}")

    return {
        "ok": len(errors) == 0,
        "mode": "check",
        "target": str(root),
        "is_source": is_source,
        "error_count": len(errors),
        "errors": errors,
    }


def sync(dest: Path, *, dry_run: bool = False) -> dict[str, Any]:
    validated = validate_destination(dest)
    pairs = collect_sync_manifest()
    expected_rels = {rel for _, rel in pairs}

    if dry_run:
        return {
            "ok": True,
            "mode": "dry_run",
            "dest": str(validated),
            "file_count": len(pairs),
            "files": [rel for _, rel in pairs],
        }

    validated.mkdir(parents=True, exist_ok=True)

    # Remove stale files/directories inside validated destination.
    for dirpath, dirnames, filenames in os.walk(validated, topdown=False):
        cur = Path(dirpath)
        for fn in filenames:
            p = cur / fn
            _assert_inside(p, validated)
            rel = p.relative_to(validated).as_posix()
            if rel not in expected_rels or _is_ignored(fn):
                _remove_path(p)
        for dn in dirnames:
            d = cur / dn
            _assert_inside(d, validated)
            try:
                if not any(d.iterdir()):
                    _remove_path(d)
            except OSError:
                pass

    copied = 0
    for src_file, rel in pairs:
        dst_file = validated / rel
        _assert_inside(dst_file, validated)
        dst_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_file, dst_file)
        copied += 1

    return {
        "ok": True,
        "mode": "sync",
        "dest": str(validated),
        "file_count": copied,
    }


def validate_skills_dir(skills_dir: Path) -> Path:
    """Validate standalone skills destination (allows shared dir without touching unrelated skills)."""
    resolved = skills_dir.resolve()
    resolved_repo = REPO_ROOT.resolve()
    resolved_home = Path.home().resolve()
    resolved_agy = AGY_PLUGIN_DIR.resolve()

    if resolved == resolved.parent:
        raise ValueError(f"Refusing to sync skills onto filesystem root: {resolved}")
    if resolved == resolved_home:
        raise ValueError(f"Refusing to sync skills onto user home directory: {resolved}")
    if resolved == resolved_repo or resolved in resolved_repo.parents:
        raise ValueError(f"Refusing to sync skills onto repository root or ancestor directory: {resolved}")
    if _is_same_or_child(resolved, resolved_repo):
        raise ValueError(f"Refusing to sync skills inside repository working tree: {resolved}")
    if (
        resolved == resolved_agy
        or resolved in resolved_agy.parents
        or _is_same_or_child(resolved, resolved_agy)
    ):
        raise ValueError(f"Refusing to touch AGY global plugin directory: {resolved}")
    if resolved.exists() and not resolved.is_dir():
        raise ValueError(f"Skills destination exists and is not a directory: {resolved}")
    return resolved


def sync_skills(skills_dir: Path, *, dry_run: bool = False) -> dict[str, Any]:
    """Install/update only the 5 Agora skills inside a standalone skills directory."""
    validated = validate_skills_dir(skills_dir)
    planned_files: list[tuple[Path, str]] = []
    for skill in REQUIRED_SKILLS:
        src_skill = CLAUDE_SRC_DIR / "skills" / skill
        if not src_skill.is_dir():
            raise FileNotFoundError(f"Missing source skill directory: {src_skill}")
        for dirpath, dirnames, filenames in os.walk(src_skill):
            dirnames[:] = sorted(d for d in dirnames if not _is_ignored(d))
            cur = Path(dirpath)
            for fn in sorted(filenames):
                if _is_ignored(fn):
                    continue
                src_file = cur / fn
                if src_file.is_symlink():
                    continue
                rel = src_file.relative_to(CLAUDE_SRC_DIR / "skills").as_posix()
                planned_files.append((src_file, rel))

    if dry_run:
        return {
            "ok": True,
            "mode": "dry_run_skills",
            "skills_dir": str(validated),
            "skills": list(REQUIRED_SKILLS),
            "file_count": len(planned_files),
            "files": [rel for _, rel in planned_files],
        }

    validated.mkdir(parents=True, exist_ok=True)
    for skill in REQUIRED_SKILLS:
        dst_skill = validated / skill
        _assert_inside(dst_skill, validated)
        if dst_skill.exists():
            _remove_path(dst_skill)

    copied = 0
    for src_file, rel in planned_files:
        dst_file = validated / rel
        _assert_inside(dst_file, validated)
        dst_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_file, dst_file)
        copied += 1

    return {
        "ok": True,
        "mode": "sync_skills",
        "skills_dir": str(validated),
        "skills": list(REQUIRED_SKILLS),
        "file_count": copied,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dest", type=Path, default=None, help=f"Destination directory (default on sync: {DEFAULT_DEST}).")
    parser.add_argument(
        "--skills-dir",
        type=Path,
        default=None,
        help="Optional standalone Claude skills directory (updates only the 5 agora* skills and preserves unrelated skills).",
    )
    parser.add_argument("--dry-run", action="store_true", help="Plan sync operations without writing any files.")
    parser.add_argument("--check", action="store_true", help="Verify Claude plugin source (or --dest if supplied) read-only.")
    args = parser.parse_args(argv)

    try:
        if args.check:
            if args.dest is None:
                out = check_layout(REPO_ROOT, is_source=True)
            else:
                out = check_layout(args.dest.resolve(), is_source=False)
            print(json.dumps(out, ensure_ascii=False))
            return 0 if out["ok"] else 1

        if args.skills_dir is not None:
            if args.dest is None:
                out = sync_skills(args.skills_dir, dry_run=bool(args.dry_run))
            else:
                plugin_out = sync(args.dest, dry_run=bool(args.dry_run))
                skills_out = sync_skills(args.skills_dir, dry_run=bool(args.dry_run))
                out = {"ok": True, "plugin": plugin_out, "skills": skills_out}
            print(json.dumps(out, ensure_ascii=False))
            return 0

        dest = args.dest if args.dest is not None else DEFAULT_DEST
        out = sync(dest, dry_run=bool(args.dry_run))
        print(json.dumps(out, ensure_ascii=False))
        return 0
    except Exception as exc:
        print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    sys.exit(main())
