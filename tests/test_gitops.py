import os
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


class ChangedFilesTests(GitopsBase):
    def setUp(self):
        super().setUp()
        (self.path / "b.txt").write_text("b\n")
        (self.path / ".gitignore").write_text("*.log\n")
        git(self.path, "add", ".")
        git(self.path, "commit", "-q", "-m", "more")
        self.wt, _ = gitops.create_worktree(self.repo, 1, 1, self.home)

    def changed(self):
        return gitops.changed_files(self.wt, "main")

    def test_nothing_changed(self):
        self.assertEqual(self.changed(), [])

    def test_modified_and_untracked_including_ignored_and_handoff(self):
        (self.wt / "a.txt").write_text("changed\n")
        (self.wt / "sub").mkdir()
        (self.wt / "sub" / "new file.txt").write_text("n\n")
        (self.wt / "debug.log").write_text("ignored\n")
        (self.wt / "HANDOFF.md").write_text("h\n")
        self.assertEqual(self.changed(), ["HANDOFF.md", "a.txt", "debug.log", "sub/new file.txt"])

    def test_staged(self):
        (self.wt / "a.txt").write_text("changed\n")
        git(self.wt, "add", "a.txt")
        self.assertEqual(self.changed(), ["a.txt"])

    def test_staged_then_reverted_in_worktree(self):
        (self.wt / "a.txt").write_text("changed\n")
        git(self.wt, "add", "a.txt")
        (self.wt / "a.txt").write_text("a\n")
        self.assertEqual(self.changed(), ["a.txt"])

    def test_committed(self):
        (self.wt / "a.txt").write_text("changed\n")
        git(self.wt, "commit", "-q", "-am", "worker commit")
        self.assertEqual(self.changed(), ["a.txt"])

    def test_renamed_reports_both_paths(self):
        git(self.wt, "mv", "a.txt", "renamed.txt")
        self.assertEqual(self.changed(), ["a.txt", "renamed.txt"])
        git(self.wt, "commit", "-q", "-m", "rename")
        self.assertEqual(self.changed(), ["a.txt", "renamed.txt"])

    def test_renamed_on_disk_only(self):
        (self.wt / "a.txt").rename(self.wt / "renamed.txt")
        self.assertEqual(self.changed(), ["a.txt", "renamed.txt"])

    def test_deleted(self):
        (self.wt / "a.txt").unlink()
        self.assertEqual(self.changed(), ["a.txt"])
        git(self.wt, "rm", "-q", "b.txt")
        git(self.wt, "commit", "-q", "-m", "delete")
        self.assertEqual(self.changed(), ["a.txt", "b.txt"])

    def test_untracked_from_index_but_left_on_disk(self):
        git(self.wt, "rm", "-q", "--cached", "a.txt")
        self.assertEqual(self.changed(), ["a.txt"])

    def test_runs_no_hooks_and_has_a_timeout(self):
        real = subprocess.run
        seen = []

        def spy(argv, **kw):
            seen.append((argv, kw.get("timeout")))
            return real(argv, **kw)

        with mock.patch.object(gitops.subprocess, "run", side_effect=spy):
            self.changed()
        self.assertTrue(seen)
        for argv, timeout in seen:
            self.assertEqual(argv[:5], ["git", *gitops.NO_HOOKS], argv)
            self.assertEqual(timeout, gitops.TIMEOUT_S)

    def test_missing_worktree_raises(self):
        with self.assertRaises(GitError):
            gitops.changed_files(self.root / "nope", "main")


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
        with mock.patch.object(gitops, "_gh_existing_pr", return_value=None), \
                mock.patch.object(gitops, "_gh_pr_create", return_value="https://x/pr/1") as m:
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


class HookTests(GitopsBase):
    """A worker can write files the daemon's own git commands would execute: hooks in a
    hooksPath inside the worktree, or hooks already in the repo. The daemon runs none."""

    HOOKS = ("pre-commit", "commit-msg", "post-commit", "post-checkout", "pre-push",
             "reference-transaction")

    def plant(self, hooks_dir: Path):
        hooks_dir.mkdir(parents=True, exist_ok=True)
        for name in self.HOOKS:
            h = hooks_dir / name
            h.write_text(f"#!/bin/sh\necho {name} >> '{self.marker}'\n")
            h.chmod(0o755)

    def setUp(self):
        super().setUp()
        self.marker = self.root / "hook-ran"
        self.plant(self.path / ".git" / "hooks")

    def test_commit_all_runs_no_repo_hook(self):
        wt, _ = gitops.create_worktree(self.repo, 1, 1, self.home)
        (wt / "a.txt").write_text("changed\n")
        gitops.commit_all(wt, "work")
        self.assertIn("a.txt", git(wt, "show", "--name-only", "--format=", "HEAD"))
        self.assertFalse(self.marker.exists(), self.marker.read_text() if self.marker.exists() else "")

    def test_commit_all_runs_no_worker_written_hook(self):
        git(self.path, "config", "core.hooksPath", ".githooks")  # as husky sets it
        wt, _ = gitops.create_worktree(self.repo, 1, 1, self.home)
        self.plant(wt / ".githooks")  # what a worker can write
        (wt / "a.txt").write_text("changed\n")
        gitops.commit_all(wt, "work")
        self.assertFalse(self.marker.exists())

    def test_push_runs_no_pre_push_hook(self):
        self.add_origin()
        self.marker.unlink(missing_ok=True)  # the fixture's own push ran the hooks
        git(self.path, "config", "core.hooksPath", ".githooks")
        wt, branch = gitops.create_worktree(self.repo, 1, 1, self.home)
        self.plant(wt / ".githooks")
        (wt / "a.txt").write_text("changed\n")
        gitops.commit_all(wt, "work")
        with mock.patch.object(gitops, "_gh_existing_pr", return_value=None), \
                mock.patch.object(gitops, "_gh_pr_create", return_value="https://x/pr/1"):
            gitops.push_and_pr(wt, branch, "t", "b")
        self.assertFalse(self.marker.exists())

    def test_fsmonitor_command_is_not_run(self):
        hook = self.root / "fsmon.sh"
        hook.write_text(f"#!/bin/sh\necho fsmonitor >> '{self.marker}'\n")
        hook.chmod(0o755)
        git(self.path, "config", "core.fsmonitor", str(hook))
        wt, _ = gitops.create_worktree(self.repo, 1, 1, self.home)
        (wt / "a.txt").write_text("changed\n")
        gitops.has_changes(wt, "main")
        gitops.commit_all(wt, "work")
        self.assertFalse(self.marker.exists())


class TimeoutTests(GitopsBase):
    def test_timeout_becomes_git_error(self):
        boom = subprocess.TimeoutExpired(["git", "status"], 120)
        with mock.patch.object(gitops.subprocess, "run", side_effect=boom):
            with self.assertRaises(GitError) as cm:
                gitops.has_changes(self.path, "main")
        self.assertIn("timed out", str(cm.exception))

    def test_every_call_has_a_timeout_and_network_calls_get_longer(self):
        self.add_origin()
        real = subprocess.run
        seen = []

        def spy(argv, **kw):
            seen.append((argv, kw.get("timeout")))
            return real(argv, **kw)

        with mock.patch.object(gitops.subprocess, "run", side_effect=spy), \
                mock.patch.object(gitops, "_gh_existing_pr", return_value=None), \
                mock.patch.object(gitops, "_gh_pr_create", return_value="https://x/pr/1"):
            wt, branch = gitops.create_worktree(self.repo, 1, 1, self.home)
            (wt / "a.txt").write_text("changed\n")
            gitops.commit_all(wt, "work")
            gitops.push_and_pr(wt, branch, "t", "b")
        self.assertTrue(seen)
        for argv, timeout in seen:
            sub = [a for a in argv[1:] if not a.startswith("-") and "=" not in a][0]
            expected = 300 if sub in ("fetch", "push") else 120
            self.assertEqual(timeout, expected, argv)
        self.assertIn("fetch", [a for argv, _ in seen for a in argv])
        self.assertIn("push", [a for argv, _ in seen for a in argv])


class ExistingPrTests(GitopsBase):
    """gh is a fake on PATH that records its argv and answers `pr list` from a file."""

    def setUp(self):
        super().setUp()
        self.add_origin()
        self.wt, self.branch = gitops.create_worktree(self.repo, 1, 1, self.home)
        (self.wt / "a.txt").write_text("changed\n")
        gitops.commit_all(self.wt, "work")
        bindir = self.root / "bin"
        bindir.mkdir()
        self.gh_log = self.root / "gh.log"
        self.existing = self.root / "existing-pr"
        gh = bindir / "gh"
        gh.write_text(f"""#!/bin/sh
echo "$@" >> '{self.gh_log}'
case "$1 $2" in
  "pr list") cat '{self.existing}' 2>/dev/null || true ;;
  "pr create") echo "https://x/pr/new" ;;
esac
""")
        gh.chmod(0o755)
        patcher = mock.patch.dict(os.environ, {"PATH": f"{bindir}:{os.environ.get('PATH', '')}"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def gh_calls(self):
        return self.gh_log.read_text().splitlines() if self.gh_log.exists() else []

    def test_reuses_an_open_pr_for_the_branch(self):
        self.existing.write_text("https://x/pr/7\n")
        self.assertEqual(gitops.push_and_pr(self.wt, self.branch, "t", "b"), "https://x/pr/7")
        self.assertFalse([c for c in self.gh_calls() if c.startswith("pr create")])
        [listing] = [c for c in self.gh_calls() if c.startswith("pr list")]
        self.assertIn(f"--head {self.branch}", listing)

    def test_creates_a_pr_when_none_exists_and_is_repeatable(self):
        self.assertEqual(gitops.push_and_pr(self.wt, self.branch, "t", "b"), "https://x/pr/new")
        self.existing.write_text("https://x/pr/new\n")
        self.assertEqual(gitops.push_and_pr(self.wt, self.branch, "t", "b"), "https://x/pr/new")
        self.assertEqual(len([c for c in self.gh_calls() if c.startswith("pr create")]), 1)


if __name__ == "__main__":
    unittest.main()
