from __future__ import annotations

import os
import subprocess
import unittest

from tloom.worktree import prepare_worktree, resolve_commit
from tests.helpers import make_env, make_repo


class PortableWorktreeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.core, self.cfg, self.root = make_env()
        self.repo = make_repo(self.root)

    def _envelope(self, task_id: str = "task_abc") -> dict:
        return {
            "repo": self.repo,
            "id": task_id,
            "parent": None,
            "worktree_mode": "per_step",
            "input_commit": resolve_commit(self.repo, "HEAD"),
        }

    def _pointer_target(self, worktree: str) -> str:
        with open(os.path.join(worktree, ".git"), encoding="utf-8") as fh:
            raw = fh.read().strip()
        self.assertTrue(raw.startswith("gitdir:"))
        return raw[len("gitdir:") :].strip()

    def test_new_worktree_uses_relative_gitdir_pointer(self) -> None:
        info = prepare_worktree(self.cfg, self._envelope())
        target = self._pointer_target(info["wsl"])
        self.assertFalse(os.path.isabs(target), target)
        resolved = os.path.realpath(os.path.join(info["wsl"], target))
        expected = os.path.realpath(os.path.join(self.repo, ".git", "worktrees", "task_abc"))
        self.assertEqual(resolved, expected)
        status = subprocess.run(
            ["git", "-C", info["wsl"], "status", "--porcelain"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(status.stdout.strip(), "")
        top = subprocess.run(
            ["git", "-C", info["wsl"], "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        self.assertEqual(os.path.realpath(top), os.path.realpath(info["wsl"]))

    def test_reuse_heals_absolute_pointer_and_worktree_remove_still_works(self) -> None:
        info = prepare_worktree(self.cfg, self._envelope())
        expected = os.path.join(self.repo, ".git", "worktrees", "task_abc")
        with open(os.path.join(info["wsl"], ".git"), "w", encoding="utf-8", newline="\n") as fh:
            fh.write(f"gitdir: {expected}\n")
        self.assertTrue(os.path.isabs(self._pointer_target(info["wsl"])))

        prepare_worktree(self.cfg, self._envelope())
        self.assertFalse(os.path.isabs(self._pointer_target(info["wsl"])))

        subprocess.run(
            ["git", "-C", self.repo, "worktree", "remove", info["wsl"]],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertFalse(os.path.isdir(info["wsl"]))


if __name__ == "__main__":
    unittest.main()
