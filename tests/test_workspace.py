"""Use fresh temporary local Git fixtures, never the developer's repository."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import os
import shutil
import subprocess
import tempfile
import unittest

from dawn.workspace import (FakeAdapter, WorkspaceError, create_worktree,
                            inspect_worktree, rollback_preview)


@unittest.skipUnless(shutil.which("git", path=os.defpath), "system git is required")
class WorktreeTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.root = Path(self.scratch.name).resolve()
        self.repo = self.root / "source"
        self.repo.mkdir()
        self.pool = self.root / "pool"
        self.git(self.repo, "init", "--initial-branch=main")
        (self.repo / "notes.txt").write_text("seed\n")
        (self.repo / ".gitignore").write_text("*.tmp\n")
        self.git(self.repo, "add", "--", "notes.txt", ".gitignore")
        self.commit(self.repo, "initial fixture")
        self.base = self.git(self.repo, "rev-parse", "HEAD").strip().decode()

    @staticmethod
    def git(where, *args):
        env = {"PATH": os.defpath, "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1",
               "GIT_CONFIG_GLOBAL": os.devnull, "GIT_ALLOW_PROTOCOL": ""}
        return subprocess.run([shutil.which("git", path=os.defpath), "-C", str(where),
                               "-c", f"core.hooksPath={os.devnull}", *args],
                              check=True, capture_output=True, env=env).stdout

    def commit(self, path, msg):
        self.git(path, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "commit", "-m", msg)

    def create(self):
        return create_worktree(self.repo, self.pool, "coffee-1", self.base)

    def test_task_checkout_and_dirty_source_are_separate(self):
        (self.repo / "notes.txt").write_text("uncommitted original\n")
        h = self.create()
        self.assertEqual(h.path.parent, self.pool)
        self.assertEqual((h.path / "notes.txt").read_text(), "seed\n")
        self.assertEqual(self.git(self.repo, "branch", "--show-current"), b"main\n")
        self.assertEqual(inspect_worktree(h).head, self.base)
        self.assertEqual(inspect_worktree(h).tracked_paths, ())
        self.assertEqual(inspect_worktree(h).untracked_paths, ())
        (h.path / "notes.txt").write_text("changed only in task\n")
        self.assertEqual((self.repo / "notes.txt").read_text(), "uncommitted original\n")

    def test_diffs_are_based_on_original_commit_and_nul_delimited(self):
        h = self.create()
        (h.path / "notes.txt").write_text("updated\n")
        self.git(h.path, "add", "notes.txt")
        self.commit(h.path, "fixture progress")
        odd = "space and\nnewline.txt"
        (h.path / odd).write_text("untracked\n")
        (h.path / "noise.tmp").write_text("ignored\n")
        e = inspect_worktree(h)
        self.assertNotEqual(e.head, self.base)
        self.assertEqual(e.tracked_paths, ("notes.txt",))
        self.assertEqual(e.untracked_paths, (odd,))
        plan = rollback_preview(h)
        self.assertTrue(plan.requires_confirmation)
        self.assertEqual(set(plan.affected_paths), {"notes.txt", odd})
        self.assertEqual(inspect_worktree(h), e)
        self.assertTrue((h.path / odd).exists())
        self.assertEqual(self.git(self.repo, "rev-parse", "HEAD").strip().decode(), self.base)

    def test_staged_change_detected_even_when_worktree_matches_base(self):
        h = self.create()
        (h.path / "notes.txt").write_text("intermediate staged edit")
        self.git(h.path, "add", "notes.txt")
        (h.path / "notes.txt").write_text("seed\n")
        self.assertEqual(rollback_preview(h).affected_paths, ("notes.txt",))

    def test_second_checkout_never_reuses_task_or_dirty_output(self):
        first, second = self.create(), self.create()
        self.assertNotEqual(first.branch, second.branch)
        self.assertNotEqual(first.path, second.path)
        (second.path / "local").write_text("private to second")
        self.assertEqual(inspect_worktree(first).untracked_paths, ())

    def test_invalid_input_and_stale_base_rejected_before_pool_created(self):
        bad = ("../walk", "--option", " ", "a/b", ".")
        for value in bad:
            with self.subTest(value=value), self.assertRaises(WorkspaceError):
                create_worktree(self.repo, self.pool, value, self.base)
        for value in ("HEAD", self.base[:8], "0" * 40):
            with self.subTest(value=value), self.assertRaises(WorkspaceError):
                create_worktree(self.repo, self.pool, "task", value)
        self.assertFalse(self.pool.exists())

    def test_invalid_pool_location_and_not_a_repo(self):
        for repo, pool in [(self.root, self.pool), (self.repo, self.repo / "out"),
                           (self.repo, self.root)]:
            with self.subTest(repo=repo, pool=pool), self.assertRaises(WorkspaceError):
                create_worktree(repo, pool, "t", self.base)
        self.pool.mkdir(mode=0o755)
        self.pool.chmod(0o755)
        with self.assertRaises(WorkspaceError):
            self.create()
        link = self.root / "linked"
        link.symlink_to(self.repo, target_is_directory=True)
        with self.assertRaises(WorkspaceError):
            create_worktree(link, self.pool, "t", self.base)

    def test_changed_checkout_or_identity_rejected(self):
        h = self.create()
        with self.assertRaises(WorkspaceError):
            inspect_worktree(replace(h, path=self.repo))
        self.git(h.path, "switch", "--detach")
        with self.assertRaises(WorkspaceError):
            rollback_preview(h)

    def test_replaced_nodes_with_same_bytes_do_not_inherit_original_identity(self):
        # All changes remain in this test's temporary repositories; no Git cleanup.
        h = self.create()
        admin = Path(h.identity.linked_gitdir)
        for original in (h.path, h.pool, h.repo, h.repo / ".git", admin, admin.parent):
            with self.subTest(original=original):
                moved = original.with_name(original.name + "-original")
                replacement = original.with_name(original.name + "-replacement")
                original.rename(moved)
                shutil.copytree(moved, original, symlinks=True)
                with self.assertRaisesRegex(WorkspaceError, "identity"):
                    inspect_worktree(h)
                # Restoring the actual directory, not a copy, restores identity.
                original.rename(replacement)
                moved.rename(original)
                self.assertEqual(inspect_worktree(h).head, self.base)

    def test_replaced_link_file_and_admin_backlink_rejected(self):
        h = self.create()
        admin = Path(h.identity.linked_gitdir)
        for path in (h.path / ".git", admin / "gitdir", admin / "commondir"):
            with self.subTest(path=path):
                old = path.with_name(path.name + ".original")
                path.rename(old)
                shutil.copy2(old, path)
                with self.assertRaisesRegex(WorkspaceError, "identity"):
                    inspect_worktree(h)
                path.rename(path.with_name(path.name + ".replacement"))
                old.rename(path)
                self.assertEqual(inspect_worktree(h).head, self.base)
        # Even an in-place rewrite of the admin backlink fails closed.
        (admin / "gitdir").write_text(str(self.repo / ".git") + "\n")
        with self.assertRaisesRegex(WorkspaceError, "backlink"):
            inspect_worktree(h)

    def test_unsealed_and_malformed_handles_fail_closed(self):
        h = self.create()
        for handle in (None, replace(h, identity=None), replace(h, repo=None),
                       replace(h, path=str(h.path)), replace(h, base=None),
                       replace(h, branch=[]), replace(h, task_id=1)):
            with self.subTest(handle=handle), self.assertRaises(WorkspaceError):
                inspect_worktree(handle)
        for malformed in (None, b"bad", "bad\0path"):
            with self.subTest(malformed=malformed), self.assertRaises(WorkspaceError):
                create_worktree(malformed, self.pool, "task", self.base)

    def test_unsupported_local_config_fails_closed(self):
        self.git(self.repo, "config", "filter.example.required", "true")
        with self.assertRaisesRegex(WorkspaceError, "allowlist"):
            self.create()
        self.assertFalse(self.pool.exists())


class FakeAdapterTests(unittest.TestCase):
    def test_fixtures_and_unknown_scenarios(self):
        self.assertEqual(FakeAdapter.run(), FakeAdapter.run("complete"))
        self.assertEqual(FakeAdapter.run("blocked")[-1].kind, "blocked")
        self.assertEqual(len(FakeAdapter.run("repeat")), 4)
        with self.assertRaises(WorkspaceError):
            FakeAdapter.run("run-external-agent")
