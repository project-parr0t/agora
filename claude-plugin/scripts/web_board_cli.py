#!/usr/bin/env python3
"""Thin Claude Code CLI wrapper for the standalone loopback-only Agora Web Board."""
from __future__ import annotations

from pathlib import Path
import sys

sys.dont_write_bytecode = True


def _resolve_runtime_root() -> Path:
    here = Path(__file__).resolve().parent
    for root in (here.parent, here.parent.parent):
        if (root / "server" / "web_board.py").is_file():
            return root
    raise RuntimeError(f"Could not locate server/web_board.py relative to {here}")


RUNTIME_ROOT = _resolve_runtime_root()
if str(RUNTIME_ROOT) not in sys.path:
    sys.path.insert(0, str(RUNTIME_ROOT))

from server.web_board import main as web_board_main  # noqa: E402


if __name__ == "__main__":
    sys.exit(web_board_main())
