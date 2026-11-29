import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from machinations import gitops
from machinations.config import RepoCfg
from machinations.gitops import GitError


def git(cwd, *args):
    env = {"PATH": "/usr/bin:/bin:/opt/homebrew/bin", "HOME": str(cwd), "GIT_CONFIG_NOSYSTEM": "1"}
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "init.defaultBranch=main", *args],
        cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout


class GitopsBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.home = self.root / "home"
        self.path = self.root / "repo"
        self.path.mkdir()
        git(self.path, "init", "-q", "-b", "main")
        (self.path / "a.txt").write_text("a\n")
        git(self.path, "add", ".")
        git(self.path, "commit", "-q", "-m", "init")
        self.repo = RepoCfg(name="demo", path=self.path, default_branch="main",
                            verify={}, writable_caches=[], notes="")

    def add_origin(self):
        bare = self.root / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
        git(self.path, "remote", "add", "origin", str(bare))
        git(self.path, "push", "-q", "origin", "main")
        return bare


class WorktreeTests(GitopsBase):
    def test_created_on_expected_branch(self):
        wt, branch = gitops.create_worktree(self.repo, 7, 2, self.home)
        self.assertEqual(branch, "mach/7-a2")
        self.assertEqual(wt, self.home / "worktrees" / "demo" / "7-a2")
        self.assertTrue((wt / "a.txt").exists())
        self.assertEqual(git(wt, "rev-parse", "--abbrev-ref", "HEAD").strip(), "mach/7-a2")

    def test_based_on_origin_after_fetch(self):
        bare = self.add_origin()
        other = self.root / "other"
        subprocess.run(["git", "clone", "-q", str(bare), str(other)], check=True)
        (other / "b.txt").write_text("b\n")
        git(other, "add", ".")
        git(other, "commit", "-q", "-m", "more")
        git(other, "push", "-q", "origin", "main")
        wt, _ = gitops.create_worktree(self.repo, 1, 1, self.home)
        self.assertTrue((wt / "b.txt").exists())

    def test_missing_repo_path(self):
        repo = RepoCfg("demo", self.root / "nope", "main", {}, [], "")
        with self.assertRaises(GitError):
            gitops.create_worktree(repo, 1, 1, self.home)

    def test_missing_default_branch(self):
        repo = RepoCfg("demo", self.path, "nonexistent", {}, [], "")
        with self.assertRaises(GitError):
            gitops.create_worktree(repo, 1, 1, self.home)

    def test_existing_branch_raises(self):
        gitops.create_worktree(self.repo, 1, 1, self.home)
        with self.assertRaises(GitError):
            gitops.create_worktree(self.repo, 1, 1, self.home)

    def test_base_ref_matches_what_create_worktree_uses(self):
        self.assertEqual(gitops.base_ref(self.repo), "main")
        self.add_origin()
        self.assertEqual(gitops.base_ref(self.repo), "origin/main")

    def test_merge_base_is_fork_point_even_after_base_moves(self):
        bare = self.add_origin()
        wt, _ = gitops.create_worktree(self.repo, 1, 1, self.home)
        fork = git(wt, "rev-parse", "HEAD").strip()
        (wt / "mine.txt").write_text("m\n")
        gitops.commit_all(wt, "work")
        other = self.root / "other"
        subprocess.run(["git", "clone", "-q", str(bare), str(other)], check=True)
        (other / "theirs.txt").write_text("t\n")
        git(other, "add", ".")
        git(other, "commit", "-q", "-m", "upstream")
        git(other, "push", "-q", "origin", "main")
        git(self.path, "fetch", "-q", "origin")
        base = gitops.merge_base(wt, gitops.base_ref(self.repo))
        self.assertEqual(base, fork)
        d = gitops.diff(wt, base)
        self.assertIn("mine.txt", d)
        self.assertNotIn("theirs.txt", d)

    def test_remove(self):
        wt, _ = gitops.create_worktree(self.repo, 1, 1, self.home)
        gitops.remove_worktree(self.path, wt)
        self.assertFalse(wt.exists())
        gitops.remove_worktree(self.path, wt)  # already gone: fine


class ChangeTests(GitopsBase):
    def setUp(self):
        super().setUp()
        self.wt, self.branch = gitops.create_worktree(self.repo, 1, 1, self.home)

    def test_has_changes(self):
        self.assertFalse(gitops.has_changes(self.wt, "main"))
        (self.wt / "HANDOFF.md").write_text("## Changed\n")
        self.assertFalse(gitops.has_changes(self.wt, "main"))
        (self.wt / "a.txt").write_text("changed\n")
        self.assertTrue(gitops.has_changes(self.wt, "main"))
        gitops.commit_all(self.wt, "work")
        self.assertTrue(gitops.has_changes(self.wt, "main"))

    def test_untracked_counts(self):
        (self.wt / "new.txt").write_text("n\n")
        self.assertTrue(gitops.has_changes(self.wt, "main"))

    def test_diff_includes_untracked_not_handoff(self):
        (self.wt / "a.txt").write_text("changed\n")
        (self.wt / "new.txt").write_text("brand new\n")
        (self.wt / "HANDOFF.md").write_text("secret handoff\n")
        d = gitops.diff(self.wt, "main")
        self.assertIn("+changed", d)
        self.assertIn("+brand new", d)
        self.assertNotIn("secret handoff", d)

    def test_commit_all_leaves_handoff_out(self):
        (self.wt / "a.txt").write_text("changed\n")
        (self.wt / "HANDOFF.md").write_text("h\n")
        gitops.commit_all(self.wt, "work")
        files = git(self.wt, "show", "--name-only", "--format=%an <%ae>", "HEAD").split()
        self.assertIn("a.txt", files)
        self.assertNotIn("HANDOFF.md", files)
        self.assertIn("machinations", files[0])
        self.assertIn("<machinations@localhost>", git(self.wt, "log", "-1", "--format=%an <%ae>"))

    def test_commit_all_noop(self):
        before = git(self.wt, "rev-parse", "HEAD")
        (self.wt / "HANDOFF.md").write_text("h\n")
        gitops.commit_all(self.wt, "nothing")
        self.assertEqual(git(self.wt, "rev-parse", "HEAD"), before)


class PushTests(GitopsBase):
    def setUp(self):
        super().setUp()
        self.wt, self.branch = gitops.create_worktree(self.repo, 1, 1, self.home)
        (self.wt / "a.txt").write_text("changed\n")
        gitops.commit_all(self.wt, "work")

    def test_no_remote(self):
        self.assertIsNone(gitops.push_and_pr(self.wt, self.branch, "t", "b"))

    def test_refuses_default_branch(self):
        self.add_origin()
        with self.assertRaises(GitError):
            gitops.push_and_pr(self.path, "main", "t", "b")
        with self.assertRaises(GitError):
            gitops.push_and_pr(self.wt, "master", "t", "b")

    def test_pushes_only_branch_then_opens_pr(self):
        bare = self.add_origin()
        main_before = git(bare, "rev-parse", "main").strip()
        with mock.patch.object(gitops, "_gh_pr_create", return_value="https://x/pr/1") as m:
            url = gitops.push_and_pr(self.wt, self.branch, "title", "body")
        self.assertEqual(url, "https://x/pr/1")
        m.assert_called_once()
        self.assertEqual(git(bare, "rev-parse", self.branch).strip(),
                         git(self.wt, "rev-parse", "HEAD").strip())
        self.assertEqual(git(bare, "rev-parse", "main").strip(), main_before)

    def test_env_is_minimal(self):
        with mock.patch.dict("os.environ", {"SECRET_TOKEN": "s3"}):
            env = gitops._env()
        self.assertNotIn("SECRET_TOKEN", env)
        self.assertIn("PATH", env)
        self.assertIn("HOME", env)


if __name__ == "__main__":
    unittest.main()
