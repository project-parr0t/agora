import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from server.combat_engine import annihilate_cluster
from server.hive_db import connect_db
from server.mcp_server import AgoraService
from server.worktree import create_cluster_worktree, is_strictly_inside, remove_cluster_worktree


class TestWorktreeLifecycle(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name) / "agora_data"
        self.repo_dir = Path(self.tmp.name) / "sample_repo"
        self.repo_dir.mkdir(parents=True)
        self.svc = AgoraService(self.data_dir)
        self._init_temp_git_repo(self.repo_dir)

    def tearDown(self):
        self.tmp.cleanup()

    def _git(self, cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True,
            text=True,
            check=True,
        )

    def _init_temp_git_repo(self, repo: Path) -> None:
        self._git(repo, "init")
        self._git(repo, "config", "user.email", "test@agora.local")
        self._git(repo, "config", "user.name", "Agora Test")
        self._git(repo, "config", "commit.gpgsign", "false")
        (repo / "README.md").write_text("precious user repo content\n", encoding="utf-8")
        self._git(repo, "add", "README.md")
        self._git(repo, "commit", "-m", "initial commit")

    def test_b8_create_and_purge_detached_worktree_without_touching_repo(self):
        sid = self.svc.call_tool(
            "agora_session_create",
            {"title": "WorktreeSession", "workspace_root": str(self.repo_dir)},
        )["structuredContent"]["session_id"]

        # Create cluster via MCP tool with workspace_policy="worktree".
        cls_res = self.svc.call_tool(
            "agora_cluster_create",
            {
                "session_id": sid,
                "name": "IsolatedCluster",
                "workspace_policy": "worktree",
                "workspace_root": str(self.repo_dir),
            },
        )
        self.assertFalse(cls_res["isError"], cls_res["content"][0]["text"])
        cid = cls_res["structuredContent"]["cluster_id"]
        wt_path = Path(cls_res["structuredContent"]["workspace_path"])

        # Must be strictly inside <data_dir>/worktrees/ and be a real detached git worktree.
        self.assertTrue(is_strictly_inside(wt_path, self.svc.worktrees_dir))
        self.assertTrue(wt_path.is_dir())
        self.assertTrue((wt_path / ".git").exists())
        self.assertEqual((wt_path / "README.md").read_text(encoding="utf-8"), "precious user repo content\n")

        head_branch = subprocess.run(
            ["git", "-C", str(wt_path), "branch", "--show-current"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        self.assertEqual(head_branch, "", "cluster worktree must be detached HEAD")

        wt_list_before = self._git(self.repo_dir, "worktree", "list", "--porcelain").stdout
        self.assertIn(wt_path.name, wt_list_before)

        # Put an untracked file inside the original repo to verify it stays untouched.
        untracked = self.repo_dir / "keep_local.txt"
        untracked.write_text("do not delete", encoding="utf-8")

        # Annihilate with disposition="purge_worktree".
        conn = connect_db(self.svc.db_path)
        try:
            res = annihilate_cluster(
                conn, sid, cid, disposition="purge_worktree", plugin_data_dir=self.svc.data_dir
            )
            self.assertEqual(res["status"], "ANNIHILATED")
            self.assertEqual(res["disposition_detail"], f"purged_temp_worktree:{wt_path.name}")
        finally:
            conn.close()

        # Worktree removed & pruned; original repo completely intact.
        self.assertFalse(wt_path.exists())
        self.assertTrue((self.repo_dir / "README.md").is_file())
        self.assertEqual(untracked.read_text(encoding="utf-8"), "do not delete")
        wt_list_after = self._git(self.repo_dir, "worktree", "list", "--porcelain").stdout
        self.assertNotIn(wt_path.name, wt_list_after)

    def test_b8_negative_controls_non_git_and_escape_path(self):
        not_git = Path(self.tmp.name) / "plain_dir"
        not_git.mkdir()
        with self.assertRaises(ValueError):
            create_cluster_worktree(not_git, self.svc.worktrees_dir, "s1", "c1")

        # Direct remove_cluster_worktree refuses repo dir outside worktrees_dir.
        detail = remove_cluster_worktree(self.svc.worktrees_dir, self.repo_dir)
        self.assertEqual(detail, "purge_skipped_outside_temp_worktrees_root")
        self.assertTrue((self.repo_dir / "README.md").is_file())


if __name__ == "__main__":
    unittest.main()
