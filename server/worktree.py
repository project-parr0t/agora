"""Real git worktree lifecycle helpers for Agora cluster isolation.

All created and purged worktrees are strictly confined inside the caller's
plugin ``worktrees_dir`` root so user repository files can never be deleted.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
from typing import Callable

sys.dont_write_bytecode = True

_SAFE_SLUG_RE = re.compile(r"[^A-Za-z0-9_-]+")


def _slug(value: str, fallback: str) -> str:
    cleaned = _SAFE_SLUG_RE.sub("_", (value or "").strip()).strip("_")
    return cleaned[:48] or fallback


def is_strictly_inside(child: Path, parent: Path) -> bool:
    """Return True iff resolved ``child`` is strictly contained within resolved ``parent``."""
    try:
        rc = os.path.normcase(str(child.resolve()))
        rp = os.path.normcase(str(parent.resolve()))
        if rc == rp:
            return False
        return os.path.commonpath([rc, rp]) == rp
    except ValueError:
        return False


def _git_repo_root(path: Path) -> Path | None:
    if not path.exists():
        return None
    try:
        proc = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=10,
            shell=False,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    top = (proc.stdout or "").strip()
    return Path(top).resolve() if top else None


def _git_common_repo_root(worktree_path: Path) -> Path | None:
    """Find the owning repository root for a linked git worktree."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(worktree_path), "rev-parse", "--git-common-dir"],
            capture_output=True,
            text=True,
            timeout=10,
            shell=False,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    raw = (proc.stdout or "").strip()
    if not raw:
        return None
    common_dir = Path(raw)
    if not common_dir.is_absolute():
        common_dir = (worktree_path / common_dir).resolve()
    else:
        common_dir = common_dir.resolve()
    if common_dir.name == ".git":
        return common_dir.parent
    return common_dir


def _handle_readonly_remove(func: Callable[[str], object], path: str, _exc: object) -> None:
    try:
        os.chmod(path, stat.S_IWRITE)
    except OSError:
        pass
    func(path)


def _safe_rmtree(path: Path) -> None:
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_handle_readonly_remove)
    else:
        shutil.rmtree(path, onerror=_handle_readonly_remove)


def create_cluster_worktree(
    repo_root: str | Path,
    worktrees_dir: str | Path,
    session_id: str,
    cluster_id: str,
) -> str:
    """Create a detached git worktree strictly inside ``worktrees_dir``."""
    src_path = Path(repo_root).resolve()
    git_root = _git_repo_root(src_path)
    if git_root is None:
        raise ValueError(f"Not a git repository: {src_path}")

    wt_root = Path(worktrees_dir).resolve()
    wt_root.mkdir(parents=True, exist_ok=True)
    wt_name = f"{_slug(session_id, 'sess')}-{_slug(cluster_id, 'cls')}"
    wt_path = (wt_root / wt_name).resolve()
    if not is_strictly_inside(wt_path, wt_root):
        raise ValueError(f"Refusing to create worktree outside {wt_root}: {wt_path}")

    if wt_path.exists():
        if (wt_path / ".git").exists():
            return str(wt_path)
        raise FileExistsError(f"Worktree target already exists and is not a git worktree: {wt_path}")

    proc = subprocess.run(
        ["git", "-C", str(git_root), "worktree", "add", "--detach", str(wt_path), "HEAD"],
        capture_output=True,
        text=True,
        timeout=30,
        shell=False,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        raise RuntimeError(f"git worktree add failed: {detail}")
    return str(wt_path)


def remove_cluster_worktree(worktrees_dir: str | Path, worktree_path: str | Path) -> str:
    """Remove a detached git worktree strictly confined inside ``worktrees_dir``."""
    allowed_root = Path(worktrees_dir).resolve()
    target_path = Path(worktree_path).resolve()
    if not is_strictly_inside(target_path, allowed_root):
        return "purge_skipped_outside_temp_worktrees_root"

    owner_root = _git_common_repo_root(target_path) if target_path.exists() else None
    if owner_root is not None and owner_root.exists():
        try:
            subprocess.run(
                ["git", "-C", str(owner_root), "worktree", "remove", "--force", str(target_path)],
                capture_output=True,
                text=True,
                timeout=30,
                shell=False,
                check=False,
            )
            subprocess.run(
                ["git", "-C", str(owner_root), "worktree", "prune"],
                capture_output=True,
                text=True,
                timeout=15,
                shell=False,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass

    if target_path.exists() and is_strictly_inside(target_path, allowed_root):
        _safe_rmtree(target_path)

    return f"purged_temp_worktree:{target_path.name}"
