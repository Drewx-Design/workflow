from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import json
import shutil
import subprocess
import os
import tempfile
import unittest

import adapters
import finish
import herdr_coord
import registry
import start
from test_finish import FakeOps, failure, success, pr


class SweepOps(FakeOps):
    """FakeOps plus the worktree sweep adapter, recording its calls."""

    def __init__(self):
        super().__init__()
        self.sweep_reply = success({"marked": True})

    def sweep(self, *args, **kwargs):
        return self._reply("sweep", args, kwargs, self.sweep_reply)


class CleanupMarksDoneTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=os.path.realpath(tempfile.gettempdir()))
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        (root / "repo").mkdir()
        (root / "tree").mkdir()
        self.worker = {
            "worker_id": "repo#7", "issue": 7, "repo_path": str(root / "repo"), "worktree_path": str(root / "tree"),
            "branch": "issue/7", "agent_name": "issue-7-probe", "workspace_id": "workspace-7",
        }
        self.ops = SweepOps()
        self.ops.workspace.data["result"]["workspace"].update(
            workspace_id="workspace-7", worktree={"checkout_path": self.worker["worktree_path"],
                                                 "is_linked_worktree": True})

    def sweep_calls(self):
        return [call[1] for call in self.ops.calls if call[0] == "sweep"]

    def test_merged_cleanup_marks_the_tree_done_after_closing_the_workspace(self):
        self.ops.prs = success([pr(state="MERGED")])
        result = finish.cleanup(self.worker, ops=self.ops)
        self.assertEqual(result, {"cleaned": True, "reason": "worker finished; worktree marked done for the nightly sweep; branch retained"})
        kinds = [(call[0], call[1][:2]) for call in self.ops.calls]
        self.assertLess(kinds.index(("herdr", ("workspace", "close"))), kinds.index(("sweep", ("mark-done.mjs", self.worker["worktree_path"]))))
        self.assertEqual(self.sweep_calls(), [("mark-done.mjs", self.worker["worktree_path"], "--note", "herdr cleanup: PR merged")])

    def test_abandoned_cleanup_notes_abandonment(self):
        self.worker["abandoned"] = True
        self.ops.prs = AssertionError("abandoned worker must not query GitHub")
        self.assertTrue(finish.cleanup(self.worker, ops=self.ops)["cleaned"])
        self.assertEqual(self.sweep_calls()[0][-1], "herdr cleanup: abandoned")

    def test_a_failed_mark_still_cleans_and_says_why(self):
        self.ops.prs = success([pr(state="MERGED")])
        self.ops.sweep_reply = failure("not a linked worktree", "command_failed")
        result = finish.cleanup(self.worker, ops=self.ops)
        self.assertTrue(result["cleaned"])
        self.assertIn("left for the nightly sweep (mark done failed:", result["reason"])

    def test_a_refused_cleanup_never_marks_done(self):
        self.ops.prs = success([pr(state="OPEN")])
        self.assertFalse(finish.cleanup(self.worker, ops=self.ops)["cleaned"])
        self.assertEqual(self.sweep_calls(), [])

    def test_start_records_the_tree_as_herdr_with_the_issue_purpose(self):
        start._record_owner(self.worker, self.ops)
        self.assertEqual(self.sweep_calls(), [("record-hook.mjs", "--path", self.worker["worktree_path"], "--purpose", "issue #7",
                                               "--creator", "herdr", "--session", "repo#7")])

    def test_start_ignores_a_record_failure(self):
        self.ops.sweep_reply = OSError("node missing")
        start._record_owner(self.worker, self.ops)


@unittest.skipUnless(shutil.which("node") and shutil.which("git") and adapters.SWEEP_DIR.is_dir(), "needs node, git, and the sweep")
class RealSweepAdapterTest(unittest.TestCase):
    def test_record_then_mark_done_on_a_real_worktree(self):
        temporary = tempfile.TemporaryDirectory(dir=os.path.realpath(tempfile.gettempdir()))
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        repo, tree = root / "repo", root / "tree"
        run = lambda *args, cwd=repo: subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)
        repo.mkdir()
        run("init", "-q", "-b", "main")
        run("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "--allow-empty", "-m", "seed")
        run("worktree", "add", "-q", "-b", "issue/7", str(tree))
        worker = {"worker_id": "repo#7", "issue": 7, "worktree_path": str(tree), "abandoned": True}
        start._record_owner(worker, adapters)
        self.assertEqual(finish._mark_done(worker, adapters), "worker finished; worktree marked done for the nightly sweep; branch retained")
        admin = subprocess.run(["git", "rev-parse", "--absolute-git-dir"], cwd=tree, check=True, capture_output=True, text=True).stdout.strip()
        record = json.loads(Path(admin, "sweep-owner.json").read_text(encoding="utf-8"))
        self.assertEqual((record["creator"]["kind"], record["purpose"]), ("herdr", "issue #7"))
        self.assertEqual(record["done"]["note"], "herdr cleanup: abandoned")
        self.assertTrue(tree.exists())


@unittest.skipUnless(shutil.which("git"), "needs git")
class ImmediateCleanupAndGcTest(unittest.TestCase):
    def _init_repo_and_tree(self, root: Path, *, branch="issue/7"):
        repo, tree = root / "repo", root / "repo-wt-issue-7"
        run = lambda *args, cwd=repo: subprocess.run(
            ["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
        )
        repo.mkdir()
        run("init", "-q", "-b", "main")
        (repo / ".gitignore").write_text("node_modules/\n.next/\n", encoding="utf-8")
        run("add", ".gitignore")
        run("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "seed")
        run("worktree", "add", "-q", "-b", branch, str(tree))
        head = run("rev-parse", "HEAD", cwd=tree).stdout.strip()
        return repo, tree, head

    def _ops_for_real_git(self, *, panes=None):
        ops = SweepOps()
        ops.git = adapters.git
        panes_reply = success({"result": {"panes": panes or []}})
        orig_herdr = ops.herdr

        def herdr(*args, **kwargs):
            if args[:2] == ("pane", "list"):
                return ops._reply("herdr", args, kwargs, panes_reply)
            return orig_herdr(*args, **kwargs)

        ops.herdr = herdr
        return ops

    def test_clean_merged_worktree_is_removed_immediately_without_touching_symlink_target(self):
        temporary = tempfile.TemporaryDirectory(dir=os.path.realpath(tempfile.gettempdir()))
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        repo, tree, head = self._init_repo_and_tree(root)
        # Symlinked node_modules pointing at main repo + real .next cache
        (repo / "node_modules" / "pkg").mkdir(parents=True)
        (repo / "node_modules" / "pkg" / "index.js").write_text("keep", encoding="utf-8")
        os.symlink(repo / "node_modules", tree / "node_modules")
        (tree / ".next").mkdir()
        (tree / ".next" / "cache.txt").write_text("temp", encoding="utf-8")

        ops = self._ops_for_real_git()
        merged_pr = pr(state="MERGED")
        merged_pr["headRefOid"] = head
        ops.prs = success([merged_pr])
        worker = {
            "worker_id": "repo#7", "issue": 7, "repo_path": str(repo), "worktree_path": str(tree),
            "branch": "issue/7", "agent_name": "issue-7-probe", "workspace_id": "workspace-7",
        }
        ops.workspace.data["result"]["workspace"].update(
            workspace_id="workspace-7", worktree={"checkout_path": str(tree), "is_linked_worktree": True})

        result = finish.cleanup(worker, ops=ops)
        self.assertEqual(result, {"cleaned": True, "reason": "worker finished; worktree removed; branch retained"})
        self.assertFalse(tree.exists())
        # Target of symlink and branch must both survive.
        self.assertEqual((repo / "node_modules" / "pkg" / "index.js").read_text(encoding="utf-8"), "keep")
        branches = subprocess.run(["git", "branch", "--list", "issue/7"], cwd=repo, capture_output=True, text=True).stdout
        self.assertIn("issue/7", branches)

    def test_dirty_or_live_pane_worktree_falls_back_to_mark_done(self):
        temporary = tempfile.TemporaryDirectory(dir=os.path.realpath(tempfile.gettempdir()))
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        repo, tree, head = self._init_repo_and_tree(root)
        (tree / "uncommitted.txt").write_text("wip", encoding="utf-8")
        ops = self._ops_for_real_git()
        merged_pr = pr(state="MERGED")
        merged_pr["headRefOid"] = head
        ops.prs = success([merged_pr])
        worker = {
            "worker_id": "repo#7", "issue": 7, "repo_path": str(repo), "worktree_path": str(tree),
            "branch": "issue/7", "agent_name": "issue-7-probe", "workspace_id": "workspace-7",
        }
        ops.workspace.data["result"]["workspace"].update(
            workspace_id="workspace-7", worktree={"checkout_path": str(tree), "is_linked_worktree": True})

        result = finish.cleanup(worker, ops=ops)
        self.assertTrue(result["cleaned"])
        self.assertIn("marked done", result["reason"])
        self.assertTrue(tree.exists())
        self.assertTrue((tree / "uncommitted.txt").exists())

        # Clean tree with a live Herdr pane inside it must also fall back to mark_done.
        (tree / "uncommitted.txt").unlink()
        ops_live = self._ops_for_real_git(panes=[{"pane_id": "w1:p2", "cwd": str(tree)}])
        ops_live.prs = success([merged_pr])
        ops_live.workspace.data["result"]["workspace"].update(
            workspace_id="workspace-7", worktree={"checkout_path": str(tree), "is_linked_worktree": True})
        result2 = finish.cleanup(worker, ops=ops_live)
        self.assertTrue(result2["cleaned"])
        self.assertIn("marked done", result2["reason"])
        self.assertTrue(tree.exists())

    def test_abandoned_worktree_clears_caches_preserves_code_and_marks_done(self):
        temporary = tempfile.TemporaryDirectory(dir=os.path.realpath(tempfile.gettempdir()))
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        repo, tree, _ = self._init_repo_and_tree(root)
        (tree / "wip.txt").write_text("save me", encoding="utf-8")
        (tree / "node_modules" / "pkg").mkdir(parents=True)
        (tree / "node_modules" / "pkg" / "big.js").write_text("cache", encoding="utf-8")
        (tree / ".next").mkdir()
        (tree / ".next" / "build").write_text("cache", encoding="utf-8")
        ops = self._ops_for_real_git()
        ops.prs = AssertionError("abandoned must not query GitHub")
        worker = {
            "worker_id": "repo#7", "issue": 7, "repo_path": str(repo), "worktree_path": str(tree),
            "branch": "issue/7", "agent_name": "issue-7-probe", "workspace_id": "workspace-7", "abandoned": True,
        }
        ops.workspace.data["result"]["workspace"].update(
            workspace_id="workspace-7", worktree={"checkout_path": str(tree), "is_linked_worktree": True})
        result = finish.cleanup(worker, ops=ops)
        self.assertTrue(result["cleaned"])
        self.assertIn("marked done", result["reason"])
        self.assertFalse((tree / "node_modules").exists())
        self.assertFalse((tree / ".next").exists())
        self.assertEqual((tree / "wip.txt").read_text(encoding="utf-8"), "save me")

    def test_gc_prunes_missing_worktrees_removes_stale_push_logs_and_reports_sweep_health(self):
        temporary = tempfile.TemporaryDirectory(dir=os.path.realpath(tempfile.gettempdir()))
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        repo, tree, _ = self._init_repo_and_tree(root)
        shutil.rmtree(tree)
        old_log = root / "repo-wt-old.push.log"
        new_log = root / "repo-wt-new.push.log"
        old_log.write_text("old", encoding="utf-8")
        new_log.write_text("new", encoding="utf-8")
        now = 1_800_000_000.0
        os.utime(old_log, (now - 48 * 3600, now - 48 * 3600))
        os.utime(new_log, (now - 3600, now - 3600))

        report = root / "latest.md"
        report.write_text("# Worktree sweep\n\n## Run-level failures\n\n- ` codex transcripts: bad json `\n\nWarnings:\n", encoding="utf-8")
        os.utime(report, (now - 3600, now - 3600))

        old_home = os.environ.get("HERDR_COORD_HOME")
        os.environ["HERDR_COORD_HOME"] = str(root / "coord-state")
        try:
            dry = herdr_coord._gc(str(repo), apply=False, ops=adapters, report_path=report, now=now)
            self.assertEqual(len(dry["prunable_worktrees"]), 1)
            self.assertFalse(dry["pruned"])
            self.assertEqual(dry["stale_push_logs"], [str(old_log)])
            self.assertEqual(dry["removed_push_logs"], [])
            self.assertEqual(dry["sweep"]["status"], "failures")
            self.assertTrue(old_log.exists())

            applied = herdr_coord._gc(str(repo), apply=True, ops=adapters, report_path=report, now=now)
            self.assertTrue(applied["pruned"])
            self.assertEqual(applied["removed_push_logs"], [str(old_log)])
            self.assertFalse(old_log.exists())
            self.assertTrue(new_log.exists())

            # Healthy report check
            report.write_text("# Worktree sweep\n\n## Run-level failures\n\nNone.\n", encoding="utf-8")
            os.utime(report, (now - 3600, now - 3600))
            self.assertEqual(herdr_coord._sweep_health(report_path=report, now=now)["status"], "ok")
            os.utime(report, (now - 40 * 3600, now - 40 * 3600))
            self.assertEqual(herdr_coord._sweep_health(report_path=report, now=now)["status"], "stale")
        finally:
            if old_home is None:
                os.environ.pop("HERDR_COORD_HOME", None)
            else:
                os.environ["HERDR_COORD_HOME"] = old_home


if __name__ == "__main__":
    unittest.main()
