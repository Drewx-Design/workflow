import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
for key in ("HERDR_WORKSPACE_ID", "HERDR_TAB_ID", "HERDR_PANE_ID"):
    __import__("os").environ.pop(key, None)  # a suite run inside herdr must not resolve a real lane

import io
import json
from datetime import datetime, timezone
from pathlib import Path
import os
import tempfile
import unittest
from unittest import mock

import actions
import finish
import herdr_coord
import registry
import start
import watch


class CleanupCommandTest(unittest.TestCase):
    def test_cleanup_records_finished_worker_without_storage_receipt(self):
        with mock.patch.object(finish, "cleanup", return_value={"cleaned": True}):
            herdr_coord._cleanup(ops=object())
        self.assertEqual(registry.load()["workers"]["w-done"]["state"], "cleaned")
        self.assertEqual(registry.read_events(0)[-1]["payload"], {"worker_id": "w-done", "issue": 1})

    def setUp(self):
        self.home = tempfile.TemporaryDirectory(dir=os.path.realpath(tempfile.gettempdir()))
        self.env = mock.patch.dict(os.environ, {"HERDR_COORD_HOME": self.home.name})
        self.env.start()

        def seed(doc):
            doc["workers"] = {
                "w-done": {"worker_id": "w-done", "issue": 1, "agent_name": "a-done", "state": "done"},
                "w-running": {"worker_id": "w-running", "issue": 2, "agent_name": "a-run", "state": "running"},
                "w-cleaned": {"worker_id": "w-cleaned", "issue": 3, "agent_name": "a-old", "state": "cleaned"},
            }
        registry.update(seed)

    def tearDown(self):
        self.env.stop()
        self.home.cleanup()

    def test_named_cleanup_resolves_issue_numbers_and_agent_names(self):
        for option in ("abandon", "merged_pr"):
            for name in ("1930", "#1930", "a-1930"):
                with self.subTest(option=option, name=name):
                    worker = {"worker_id": "w-1930", "issue": 1930, "agent_name": "a-1930",
                              "state": "ended_without_proof", "repo_path": self.home.name}
                    registry.update(lambda doc: doc["workers"].update({"w-1930": worker}))
                    options = {"abandon": name} if option == "abandon" else {"merged_pr": (name, "9")}
                    with mock.patch.object(finish, "cleanup", return_value={"cleaned": True}) as cleanup, \
                            mock.patch.object(finish, "named_pr_merged", return_value=(True, "")):
                        result = herdr_coord._cleanup(ops=object(), **options)
                    cleanup.assert_called_once()
                    self.assertEqual(cleanup.call_args.args[0]["worker_id"], "w-1930")
                    self.assertEqual(result["results"], [{"issue": 1930, "cleaned": True}])
                    self.assertEqual(registry.load()["workers"]["w-done"]["state"], "done")

    def test_named_cleanup_prefers_an_agent_name_over_an_issue_number(self):
        for options in ({"abandon": "1930"}, {"merged_pr": ("1930", "9")}):
            with self.subTest(options=options):
                registry.update(lambda doc: doc["workers"].update({
                    "w-issue": {"worker_id": "w-issue", "issue": 1930, "state": "done"},
                    "w-agent": {"worker_id": "w-agent", "issue": 1931, "agent_name": "1930", "state": "done"},
                }))
                with mock.patch.object(finish, "cleanup", return_value={"cleaned": True}) as cleanup, \
                        mock.patch.object(finish, "named_pr_merged", return_value=(True, "")):
                    herdr_coord._cleanup(ops=object(), **options)
                cleanup.assert_called_once()
                self.assertEqual(cleanup.call_args.args[0]["worker_id"], "w-agent")
                self.assertEqual(registry.load()["workers"]["w-issue"]["state"], "done")

    def test_named_cleanup_refuses_ambiguous_issue_or_agent_matches(self):
        for by_agent in (False, True):
            for option in ("abandon", "merged_pr"):
                with self.subTest(by_agent=by_agent, option=option):
                    name = "shared-agent" if by_agent else "#1930"
                    registry.update(lambda doc: doc["workers"].update({
                        "w-first": {"worker_id": "w-first", "issue": 1930, "state": "done",
                                    "agent_name": "shared-agent" if by_agent else "first-agent"},
                        "w-second": {"worker_id": "w-second", "issue": 1931 if by_agent else 1930,
                                     "state": "done", "lane": "seo",
                                     "agent_name": "shared-agent" if by_agent else "second-agent"},
                    }))
                    before = registry.load()
                    options = {"abandon": name} if option == "abandon" else {"merged_pr": (name, "9")}
                    with mock.patch.object(finish, "cleanup") as cleanup, \
                            mock.patch.object(finish, "named_pr_merged") as merged:
                        with self.assertRaisesRegex(ValueError, "found 2"):
                            herdr_coord._cleanup(ops=object(), **options)
                    cleanup.assert_not_called()
                    merged.assert_not_called()
                    self.assertEqual(registry.load(), before)

    def test_named_cleanup_by_issue_refuses_another_lane_without_marks(self):
        registry.update(lambda doc: doc["workers"]["w-done"].update(issue=1930, lane="seo"))
        before = registry.load()
        for name in ("1930", "#1930"):
            for options in ({"abandon": name}, {"merged_pr": (name, "9")}):
                with self.subTest(options=options), mock.patch.object(finish, "cleanup") as cleanup, \
                        mock.patch.object(finish, "named_pr_merged") as merged:
                    with self.assertRaisesRegex(ValueError, "lane seo"):
                        herdr_coord._cleanup(ops=object(), **options)
                    cleanup.assert_not_called()
                    merged.assert_not_called()
                    self.assertEqual(registry.load(), before)

    def test_abandon_by_issue_cleans_a_worker_that_never_had_an_agent(self):
        from test_finish import FakeOps

        worktree = Path(self.home.name) / "unrecorded tree"
        worktree.mkdir()
        registry.update(lambda doc: doc["workers"].update({"w-1930": {
            "worker_id": "w-1930", "issue": 1930, "state": "start_failed", "phase": None,
            "branch": "issue/1930", "repo_path": self.home.name, "worktree_path": str(worktree),
        }}))
        ops = FakeOps()

        result = herdr_coord._cleanup("1930", ops=ops)

        self.assertTrue(result["results"][0]["cleaned"])
        worker = registry.load()["workers"]["w-1930"]
        self.assertEqual(worker["state"], "cleaned")
        self.assertTrue(worker["abandoned"])
        self.assertEqual(worker["branch"], "issue/1930")
        self.assertEqual(ops.calls, [])
        self.assertTrue(worktree.is_dir())

    def test_cleans_only_eligible_workers_and_records_the_result(self):
        calls = []

        def fake_cleanup(worker, *, ops):
            calls.append(worker["worker_id"])
            return {"cleaned": True, "reason": "merged and exited"}

        with mock.patch.object(finish, "cleanup", fake_cleanup):
            result = herdr_coord._cleanup(ops=object())
        self.assertEqual(calls, ["w-done"])
        self.assertEqual(registry.load()["workers"]["w-done"]["state"], "cleaned")
        self.assertEqual(registry.load()["workers"]["w-running"]["state"], "running")
        self.assertEqual([e["kind"] for e in registry.read_events(0)], ["worker_cleaned"])
        self.assertEqual(result["results"][0]["issue"], 1)

    def test_named_cleanup_refuses_another_lane_without_marks(self):
        for options in ({"abandon": "a-done"}, {"merged_pr": ("a-done", "9")}):
            with self.subTest(options=options):
                registry.update(lambda doc: doc["workers"]["w-done"].update(lane="seo"))
                before = registry.load()
                with mock.patch.object(finish, "cleanup") as cleanup, \
                        mock.patch.object(finish, "named_pr_merged", return_value=(True, "")):
                    with self.assertRaisesRegex(ValueError, "lane seo"):
                        herdr_coord._cleanup(ops=object(), **options)
                cleanup.assert_not_called()
                self.assertEqual(registry.load(), before)

    def test_named_cleanup_checks_lane_at_claim_after_racing_handoff(self):
        for options in ({"abandon": "a-done"}, {"merged_pr": ("a-done", "9")}):
            with self.subTest(options=options):
                registry.update(lambda doc: doc["workers"]["w-done"].update(lane="main"))
                claim = herdr_coord._claim_for_cleanup

                def move_then_claim(worker, **kwargs):
                    registry.update(lambda doc: doc["workers"]["w-done"].update(lane="seo"))
                    return claim(worker, **kwargs)

                with mock.patch.object(herdr_coord, "_claim_for_cleanup", side_effect=move_then_claim), \
                        mock.patch.object(finish, "named_pr_merged", return_value=(True, "")), \
                        mock.patch.object(finish, "cleanup") as cleanup:
                    with self.assertRaisesRegex(ValueError, "lane seo"):
                        herdr_coord._cleanup(ops=object(), **options)
                cleanup.assert_not_called()
                worker = registry.load()["workers"]["w-done"]
                self.assertEqual(worker["state"], "done")
                for key in ("abandoned", "merged_pr_named", "cleanup_from", "pr"):
                    self.assertNotIn(key, worker)

    def test_named_marks_are_saved_only_together_with_cleanup_claim(self):
        save = registry.save
        snapshots = []

        def inspect_save(doc):
            current = doc["workers"]["w-done"]
            if current.get("abandoned") or current.get("merged_pr_named"):
                snapshots.append(dict(current))
                self.assertEqual(current["state"], "cleaning")
                self.assertIn("cleanup_from", current)
            save(doc)

        for options in ({"abandon": "a-done"}, {"merged_pr": ("a-done", "9")}):
            with self.subTest(options=options):
                registry.update(lambda doc: doc["workers"]["w-done"].update(
                    state="done", abandoned=False, merged_pr_named=False))
                # Crash after the claim, before any release: only claim-time snapshots are inspected.
                with mock.patch.object(registry, "save", side_effect=inspect_save), \
                        mock.patch.object(finish, "named_pr_merged", return_value=(True, "")), \
                        mock.patch.object(finish, "cleanup", side_effect=RuntimeError("after claim")):
                    with self.assertRaisesRegex(RuntimeError, "after claim"):
                        herdr_coord._cleanup(ops=object(), **options)
                worker = registry.load()["workers"]["w-done"]
                self.assertEqual(worker["lane"], "main")
                self.assertEqual(worker["state"], "cleaning")
                self.assertTrue(worker.get("abandoned") or worker.get("merged_pr_named"))
        self.assertEqual(len(snapshots), 2)

    def test_stale_cleanup_cannot_leave_authorization_marks(self):
        worker = registry.load()["workers"]["w-done"]
        registry.update(lambda doc: doc["workers"]["w-done"].update(state_token="new"))
        for options in ({"abandon": True}, {"merged_pr": 9}):
            with self.subTest(options=options):
                self.assertIsNone(herdr_coord._claim_for_cleanup(worker, lane="main", **options))
                current = registry.load()["workers"]["w-done"]
                self.assertNotIn("abandoned", current)
                self.assertNotIn("merged_pr_named", current)

    def test_live_handoff_claim_refuses_cleanup_without_marks(self):
        registry.update(lambda doc: doc["workers"]["w-done"].update(
            handoff_claim={"owner": start._start_owner(), "target": "seo"}))
        before = registry.load()
        for options in ({"abandon": "a-done"}, {"merged_pr": ("a-done", "9")}, {}):
            with self.subTest(options=options), \
                    mock.patch.object(finish, "named_pr_merged", return_value=(True, "")), \
                    mock.patch.object(finish, "cleanup") as cleanup:
                with self.assertRaisesRegex(ValueError, "handoff"):
                    herdr_coord._cleanup(ops=object(), **options)
                cleanup.assert_not_called()
                self.assertEqual(registry.load(), before)

    def test_bare_cleanup_sweeps_only_the_caller_lane(self):
        registry.update(lambda doc: doc["workers"].update({"w-seo": {
            "worker_id": "w-seo", "issue": 4, "agent_name": "a-seo", "state": "done", "lane": "seo"}}))
        seen = []
        with mock.patch.object(finish, "cleanup", side_effect=lambda worker, *, ops:
                               seen.append(worker["worker_id"]) or {"cleaned": True}):
            herdr_coord._cleanup(lane="seo", ops=object())
        self.assertEqual(seen, ["w-seo"])
        self.assertEqual(registry.load()["workers"]["w-done"]["state"], "done")
        self.assertEqual(registry.load()["workers"]["w-seo"]["state"], "cleaned")

    def test_cleanup_cli_passes_the_resolved_lane(self):
        context = {"lane": "seo", "tab_id": "w1:t1", "pane_id": "w1:t1:p1", "workspace_id": "w1",
                   "controller": {"agent": "claude", "kind": "id", "value": "coordinator-session"},
                   "source": "tab label"}
        with mock.patch.object(herdr_coord.lanes, "resolve_context", return_value=context), \
                mock.patch.object(herdr_coord, "_cleanup", return_value={}) as cleanup, \
                mock.patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(herdr_coord.main(["cleanup", "--abandon", "a-run"]), 0)
        cleanup.assert_called_once_with("a-run", merged_pr=None, closeout=False, lane="seo")

    def test_refusal_leaves_state_unchanged(self):
        with mock.patch.object(finish, "cleanup", lambda worker, *, ops: {"cleaned": False, "reason": "PR open"}):
            result = herdr_coord._cleanup(ops=object())
        self.assertEqual(registry.load()["workers"]["w-done"]["state"], "done")
        self.assertEqual(result["results"], [{"issue": 1, "cleaned": False, "reason": "PR open"}])
        self.assertEqual(registry.read_events(0), [])

    def test_cleanup_refuses_a_worker_with_queued_relays_and_abandon_reports_them(self):
        queue = {"action_id": "q1", "parts": [{"id": "p1", "text": "Drew's comment", "queued_at": 1}]}
        registry.update(lambda doc: doc["workers"]["w-done"].update(queued_relay=queue))
        with mock.patch.object(finish, "cleanup", return_value={"cleaned": True}) as cleanup:
            result = herdr_coord._cleanup(ops=object())
            cleanup.assert_not_called()
            self.assertIn("1 relay(s) are queued", result["results"][0]["reason"])
            self.assertEqual(registry.load()["workers"]["w-done"]["state"], "done")
            self.assertEqual(registry.load()["workers"]["w-done"]["queued_relay"], queue)
            result = herdr_coord._cleanup("a-done", ops=object())
        self.assertEqual(result["results"], [{"issue": 1, "cleaned": True, "dropped_relays": ["Drew's comment"]}])
        worker = registry.load()["workers"]["w-done"]
        self.assertEqual(worker["state"], "cleaned")
        self.assertNotIn("queued_relay", worker)
        [event] = [event for event in registry.read_events(0) if event["kind"] == "relay_queue_dropped"]
        self.assertEqual(event["payload"]["texts"], ["Drew's comment"])
        self.assertTrue(registry.event_actionable(event))

    def test_abandon_marks_a_running_worker_eligible(self):
        seen = []

        def fake_cleanup(worker, *, ops):
            seen.append((worker["worker_id"], worker.get("abandoned")))
            return {"cleaned": False, "reason": "agent alive"}

        with mock.patch.object(finish, "cleanup", fake_cleanup):
            herdr_coord._cleanup("a-run", ops=object())
        self.assertIn(("w-running", True), seen)

    def test_merged_pr_marks_a_finished_worker_eligible_after_verifying_it(self):
        registry.update(lambda doc: doc["workers"].update({"w-ended": {
            "worker_id": "w-ended", "issue": 308, "agent_name": "a-ended", "state": "ended_without_proof",
            "repo_path": self.home.name}}))

        def fake_merged(worker, number, ops):
            return (number == 309, "" if number == 309 else f"PR #{number} is not merged")

        seen = []

        def fake_cleanup(worker, *, ops):
            seen.append(worker["worker_id"])
            return {"cleaned": True, "reason": "ok"}

        with mock.patch.object(finish, "named_pr_merged", fake_merged), \
                mock.patch.object(finish, "cleanup", fake_cleanup):
            with self.assertRaisesRegex(ValueError, "not merged"):
                herdr_coord._cleanup(merged_pr=("a-ended", "310"), ops=object())
            self.assertNotIn("merged_pr_named", registry.load()["workers"]["w-ended"])
            self.assertEqual(seen, [])
            with self.assertRaisesRegex(ValueError, "only a finished or lost worker"):
                herdr_coord._cleanup(merged_pr=("a-run", "309"), ops=object())
            with self.assertRaisesRegex(ValueError, "must be a number"):
                herdr_coord._cleanup(merged_pr=("a-ended", "abc"), ops=object())
            herdr_coord._cleanup(merged_pr=("a-ended", "#309"), ops=object())
        worker = registry.load()["workers"]["w-ended"]
        self.assertEqual((worker["pr"], worker["merged_pr_named"], worker["state"]), (309, True, "cleaned"))
        self.assertEqual(seen, ["w-ended"])  # the named worker only; w-done waits for a bare cleanup
        self.assertEqual(registry.load()["workers"]["w-done"]["state"], "done")

    def test_a_named_cleanup_never_sweeps_another_worker(self):
        # example-repo, 2026-10-20: `cleanup --merged-pr example-repo-2458-4e760b 2467` also cleaned #2394,
        # parked on purpose in ended_without_proof with measurements still to run.
        registry.update(lambda doc: doc["workers"].update({
            "w-parked": {"worker_id": "w-parked", "issue": 2394, "agent_name": "a-parked",
                         "state": "ended_without_proof", "abandoned": True},
            "w-named": {"worker_id": "w-named", "issue": 2458, "agent_name": "a-named", "state": "done"}}))
        seen = []

        def fake_cleanup(worker, *, ops):
            seen.append(worker["worker_id"])
            return {"cleaned": True, "reason": "ok"}

        with mock.patch.object(finish, "cleanup", fake_cleanup), \
                mock.patch.object(finish, "named_pr_merged", lambda worker, number, ops: (True, "")):
            for options, expected in (({"merged_pr": ("a-named", "2467")}, ["w-named"]),
                                      ({"abandon": "a-run"}, ["w-running"])):
                with self.subTest(options=options):
                    seen.clear()
                    result = herdr_coord._cleanup(ops=object(), **options)
                    self.assertEqual(seen, expected)
                    self.assertEqual(len(result["results"]), 1)
            with self.assertRaisesRegex(ValueError, "not both"):
                herdr_coord._cleanup("a-run", merged_pr=("a-named", "2467"), ops=object())
            self.assertEqual(registry.load()["workers"]["w-parked"]["state"], "ended_without_proof")
            self.assertEqual(registry.load()["workers"]["w-done"]["state"], "done")
            seen.clear()
            herdr_coord._cleanup(ops=object())  # the bare form still sweeps
            self.assertEqual(sorted(seen), ["w-done", "w-parked"])

    def test_status_says_when_a_failed_start_left_its_session_open(self):
        # example-repo #2422: a failed start's session sat idle for four days; status read "start_failed PR=-".
        worker = {"worker_id": "w", "issue": 2422, "agent_name": "a-2422", "state": "start_failed"}

        class Ops:
            def __init__(self, result):
                self.result = result

            def herdr(self, *args, timeout=None):
                if isinstance(self.result, Exception):
                    raise self.result
                return self.result

        from test_finish import failure, success
        self.assertIn("budget spent", herdr_coord._start_failed_session(
            worker, Ops(AssertionError("no probe once the budget is spent")), deadline=0))
        for result, expected in ((success({"result": {"agent": {"agent_status": "idle"}}}), "session=OPEN"),
                                 (failure("No agent occupies the pane", "agent_not_found"), "session=closed"),
                                 (failure("HTTP 503"), "session=unknown"),
                                 (TimeoutError("slow"), "session=unknown")):
            with self.subTest(expected=expected):
                self.assertTrue(herdr_coord._start_failed_session(worker, Ops(result)).startswith(expected))

    def test_cleanup_claims_the_worker_so_a_watcher_transition_cannot_revive_it(self):
        # Codex review, 2026-10-13: a watcher reopen or quota resume between cleanup's checks and
        # the window close would have been closed anyway, then overwritten with `cleaned`.
        registry.update(lambda doc: doc["workers"]["w-done"].update(state_token="done-token"))
        states = []

        def racing_cleanup(worker, *, ops):
            states.append(registry.load()["workers"]["w-done"]["state"])
            # The watcher's reopen and quota resume both require the state they saw.
            actions.change_worker("w-done", "running", expected="done")
            states.append(registry.load()["workers"]["w-done"]["state"])
            self.assertIn("cleaning", watch.TERMINAL_STATES)
            return {"cleaned": True, "reason": "ok"}

        with mock.patch.object(finish, "cleanup", racing_cleanup):
            herdr_coord._cleanup(ops=object())
        self.assertEqual(states, ["cleaning", "cleaning"])
        worker = registry.load()["workers"]["w-done"]
        self.assertEqual(worker["state"], "cleaned")
        self.assertNotIn("cleanup_from", worker)

    def test_a_refused_cleanup_restores_the_claimed_state_and_token(self):
        registry.update(lambda doc: doc["workers"]["w-done"].update(state_token="done-token"))
        with mock.patch.object(finish, "cleanup", lambda worker, *, ops: {"cleaned": False, "reason": "busy"}):
            herdr_coord._cleanup(ops=object())
        worker = registry.load()["workers"]["w-done"]
        self.assertEqual((worker["state"], worker["state_token"]), ("done", "done-token"))
        self.assertNotIn("cleanup_from", worker)

    def test_a_worker_that_changed_before_the_claim_is_not_cleaned(self):
        stale = dict(registry.load()["workers"]["w-done"], state_token="old-token")
        registry.update(lambda doc: doc["workers"]["w-done"].update(state_token="new-token"))
        self.assertFalse(herdr_coord._claim_for_cleanup(stale))
        self.assertEqual(registry.load()["workers"]["w-done"]["state"], "done")

    def test_an_interrupted_cleanup_resumes_from_the_claimed_state(self):
        registry.update(lambda doc: doc["workers"]["w-done"].update(
            state="cleaning", state_token="claim", cleanup_from={"state": "done", "state_token": "done-token"}))
        seen = []

        def fake_cleanup(worker, *, ops):
            seen.append(worker["state"])
            return {"cleaned": True, "reason": "ok"}

        with mock.patch.object(finish, "cleanup", fake_cleanup):
            herdr_coord._cleanup(ops=object())
        self.assertEqual(seen, ["done"])
        self.assertEqual(registry.load()["workers"]["w-done"]["state"], "cleaned")

    def test_claim_owners_slots_and_merged_pr_tokens(self):
        # Decision table from the delta review of the claim (2026-10-13), closed by test.
        import start

        def cleaning(owner, claimed_state="done"):
            registry.update(lambda doc: doc["workers"]["w-done"].update(
                state="cleaning", state_token="claim-a",
                cleanup_from={"state": claimed_state, "state_token": "done-token", "owner": owner}))

        seen = []

        def fake_cleanup(worker, *, ops):
            seen.append(worker["state"])
            return {"cleaned": True, "reason": "ok"}

        # 1. A live owner's claim is left alone; a dead owner's claim is taken over.
        cleaning(start._process_identity(os.getpid()))
        with mock.patch.object(finish, "cleanup", fake_cleanup):
            result = herdr_coord._cleanup(ops=object())
        self.assertEqual(seen, [])
        self.assertIn("in progress", result["results"][0]["reason"])
        self.assertEqual(registry.load()["workers"]["w-done"]["state_token"], "claim-a")
        cleaning({"pid": os.getpid(), "created": 0})
        with mock.patch.object(finish, "cleanup", fake_cleanup):
            herdr_coord._cleanup(ops=object())
        self.assertEqual((seen, registry.load()["workers"]["w-done"]["state"]), (["done"], "cleaned"))
        # A release by a claim that no longer holds the worker changes nothing.
        cleaning(None)
        herdr_coord._release_cleanup_claim("w-done", "someone-else", cleaned=False)
        self.assertEqual(registry.load()["workers"]["w-done"]["state"], "cleaning")
        # 2. A claimed worker keeps the slot it held.
        cleaning(None, claimed_state="quota_wait")
        self.assertEqual(start._slots(registry.load()), 2)  # w-running plus the claimed quota_wait
        cleaning(None, claimed_state="done")
        self.assertEqual(start._slots(registry.load()), 1)
        # 3. A merged-PR mark covers only the settle it was named for.
        worker = {"merged_pr_named": True, "merged_pr_token": "t1", "state_token": "t1"}
        self.assertTrue(finish.merged_pr_applies(worker))
        self.assertFalse(finish.merged_pr_applies({**worker, "state_token": "t2"}))
        registry.update(lambda doc: doc["workers"].update({"w-marked": {
            "worker_id": "w-marked", "issue": 9, "agent_name": "a-marked", "state": "ended_without_proof",
            "state_token": "t2", "merged_pr_named": True, "merged_pr_token": "t1", "pr": 9}}))
        seen.clear()
        with mock.patch.object(finish, "cleanup", fake_cleanup):
            herdr_coord._cleanup(ops=object())
        self.assertEqual(registry.load()["workers"]["w-marked"]["state"], "ended_without_proof")

    def test_abandon_unknown_name_is_refused(self):
        with self.assertRaises(ValueError):
            herdr_coord._cleanup("nobody", ops=object())

    def closeout_ops(self):
        from test_finish import FakeOps, success

        registry.update(lambda doc: doc["workers"]["w-done"].update(
            pr=42, branch="issue/1", repo_path=self.home.name, worktree_path=self.home.name,
            workspace_id="worker-workspace", pane_id="worker-pane", last_change=100,
            state="done", state_token="done-token", final_message="Delivered."))
        ops = FakeOps()
        ops.prs = success([{"number": 42, "state": "MERGED"}])
        ops.pr_view = success({"state": "MERGED", "body": "## Decisions and open uncertainty\nNone.\n",
                               "closingIssuesReferences": [{"number": 1}], "headRefOid": "abc123"})
        ops.agent = success({"result": {"agent": {"agent_status": "idle"}}})
        ops.workspace.data["result"]["workspace"].update(
            worktree={"checkout_path": self.home.name, "is_linked_worktree": True})
        ops.git_status = __import__("adapters").CommandResult(True, 0, "", "")
        ops.git_head = __import__("adapters").CommandResult(True, 0, "abc123\n", "")
        ops.git_ahead = __import__("adapters").CommandResult(True, 0, "0\n", "")
        def git(*args, **kwargs):
            if args == ("status", "--porcelain"):
                return ops._reply("git", args, kwargs, ops.git_status)
            if args == ("rev-parse", "HEAD"):
                return ops._reply("git", args, kwargs, ops.git_head)
            if args == ("rev-list", "--count", "@{u}..HEAD"):
                return ops._reply("git", args, kwargs, ops.git_ahead)
            return ops._reply("git", args, kwargs, success())
        ops.git = git
        ops.sweep = lambda *args, **kwargs: ops._reply("sweep", args, kwargs, success())
        return ops

    def test_closeout_clear_worker_uses_the_same_close_calls_as_bare_cleanup(self):
        for own_workspace in (True, False):
            with self.subTest(own_workspace=own_workspace):
                ops = self.closeout_ops()
                ops.workspace.data["result"]["workspace"]["worktree"]["is_linked_worktree"] = own_workspace
                bare = herdr_coord._cleanup(ops=ops)
                expected = [call for call in ops.calls if call[0] not in ("gh", "git")]
                ops = self.closeout_ops()
                ops.workspace.data["result"]["workspace"]["worktree"]["is_linked_worktree"] = own_workspace
                result = herdr_coord._cleanup(closeout=True, ops=ops)
                self.assertEqual(result, bare)
                self.assertEqual([call for call in ops.calls if call[0] not in ("gh", "git")], expected)
                self.assertEqual(registry.load()["workers"]["w-done"]["state"], "cleaned")
                self.assertIn(("workspace", "close", "worker-workspace") if own_workspace else
                              ("pane", "close", "worker-pane"), [call[1] for call in ops.calls])
                self.assertEqual(ops.calls[-1][0], "sweep")

    def test_closeout_closes_an_ended_worker_drew_typed_ready_into_but_bare_cleanup_does_not(self):
        # Bug report #3 (2026-11-19): typing "mark ready and auto merge" left fixer workers ended_without_proof.
        def ended(doc):
            doc["workers"]["w-done"].update(state="ended_without_proof", pr=None, typed_turn=True,
                                            typed_prompts=["ok, mark ready adn auto merge"])

        ops = self.closeout_ops()
        registry.update(ended)
        self.assertEqual(herdr_coord._cleanup(ops=ops)["results"], [])
        self.assertEqual(registry.load()["workers"]["w-done"]["state"], "ended_without_proof")
        result = herdr_coord._cleanup(closeout=True, ops=ops)
        self.assertEqual(result["results"][0]["cleaned"], True, result)
        self.assertEqual(registry.load()["workers"]["w-done"]["state"], "cleaned")
        self.assertIn(("pr", "view", "42", "--json", "state,body,closingIssuesReferences,mergedAt,headRefOid"),
                      [call[1] for call in ops.calls])

    def test_an_interrupted_closeout_of_an_ended_worker_is_finished_only_by_closeout(self):
        def interrupted(doc):
            doc["workers"]["w-done"].update(
                state="cleaning", state_token="claim-a", pr=None,
                cleanup_from={"state": "ended_without_proof", "state_token": "done-token",
                              "owner": {"pid": os.getpid(), "created": 0}})

        ops = self.closeout_ops()
        registry.update(interrupted)
        self.assertEqual(herdr_coord._cleanup(ops=ops)["results"], [])
        self.assertEqual(registry.load()["workers"]["w-done"]["state"], "cleaning")
        self.assertEqual(ops.calls, [])
        result = herdr_coord._cleanup(closeout=True, ops=ops)
        self.assertEqual(result["results"][0]["cleaned"], True, result)
        self.assertEqual(registry.load()["workers"]["w-done"]["state"], "cleaned")

    def test_closeout_each_signal_records_a_reason_without_closing_or_emitting_an_event(self):
        from test_finish import failure

        cases = (
            ("dirty_tree", "worktree has uncommitted changes"),
            ("unpushed", "worktree has unpushed commits"),
            ("relay", "more was asked of it after it finished"),
            ("typed_turn", "more was asked of it after it finished"),
            ("pr_failure", "could not check: HTTP 503"),
        )
        for signal, reason in cases:
            with self.subTest(signal=signal):
                ops = self.closeout_ops()
                if signal == "dirty_tree":
                    ops.git_status = __import__("adapters").CommandResult(True, 0, " M dirty.ts\n", "")
                elif signal == "unpushed":
                    ops.git_head = __import__("adapters").CommandResult(True, 0, "def456\n", "")
                    ops.git_ahead = __import__("adapters").CommandResult(True, 0, "1\n", "")
                elif signal == "pr_failure":
                    ops.pr_view = failure("HTTP 503")

                def seed(doc):
                    worker = doc["workers"]["w-done"]
                    worker.pop("followup", None)
                    worker.pop("typed_turn", None)
                    worker["state_token"] = "done-token"
                    if signal == "typed_turn":
                        worker["typed_turn"] = {"at": 101}
                    doc["actions"] = ({"a": {"kind": "relay", "worker_id": "w-done", "created_at": 101}}
                                      if signal == "relay" else {})

                registry.update(seed)
                before = registry.load()["workers"]["w-done"]
                with mock.patch.object(herdr_coord.time, "time", return_value=1000):
                    result = herdr_coord._cleanup(closeout=True, ops=ops)
                worker = registry.load()["workers"]["w-done"]
                followup = {"reasons": [reason], "checked_at": 1000, "pr": 42, "token": "done-token"}
                self.assertEqual(worker, {**before, "followup": followup})
                self.assertEqual(result["results"], [{"issue": 1, "cleaned": False, "followup": followup}])
                self.assertTrue(all(call[0] in ("gh", "git") for call in ops.calls))
                self.assertEqual(registry.read_events(0), [])

    def test_closeout_skips_unmerged_or_missing_pr_without_recording_anything(self):
        for state in ("OPEN", "CLOSED", None):
            with self.subTest(state=state):
                ops = self.closeout_ops()
                if state:
                    ops.pr_view.data["state"] = state
                else:
                    registry.update(lambda doc: doc["workers"]["w-done"].pop("pr"))
                before = registry.load()
                self.assertEqual(herdr_coord._cleanup(closeout=True, ops=ops), {"state": "cleanup", "results": []})
                self.assertEqual(registry.load(), before)
                self.assertEqual(registry.read_events(0), [])
                self.assertTrue(all(call[0] == "gh" for call in ops.calls))

    def test_closeout_additions_alone_do_not_hold_the_worker_open(self):
        ops = self.closeout_ops()
        ops.pr_view.data["body"] += "\n## Additions not traced to plan\nTODO: remaining follow-up.\n"
        result = herdr_coord._cleanup(closeout=True, ops=ops)
        self.assertTrue(result["results"][0]["cleaned"])

    def test_closeout_never_checks_unsettled_adhoc_workers_or_other_lanes(self):
        ops = self.closeout_ops()
        registry.update(lambda doc: doc["workers"].update({
            "adhoc": {"worker_id": "adhoc", "adhoc": True, "state": "done", "lane": "main"},
            "no-issue": {"worker_id": "no-issue", "state": "done", "lane": "main"},
            "other": {"worker_id": "other", "issue": 9, "state": "done", "lane": "other"},
        }))
        before = registry.load()["workers"]
        result = herdr_coord._cleanup(closeout=True, ops=ops)
        self.assertEqual(len(result["results"]), 1)
        after = registry.load()["workers"]
        for key in ("adhoc", "no-issue", "other", "w-running", "w-cleaned"):
            self.assertEqual(after[key], before[key])

    def test_closeout_still_refuses_to_close_a_working_agent(self):
        from test_finish import success
        ops = self.closeout_ops()
        ops.agent = success({"result": {"agent": {"agent_status": "working"}}})
        result = herdr_coord._cleanup(closeout=True, ops=ops)
        self.assertFalse(result["results"][0]["cleaned"])
        self.assertIn("working", result["results"][0]["reason"])
        self.assertFalse([call for call in ops.calls if call[1][1] == "close" or call[0] == "sweep"])

    def test_closeout_keeps_bare_cleanup_eligibility_for_previously_marked_workers(self):
        for fields in ({"state": "awaiting_merge"},
                       {"state": "ended_without_proof", "merged_pr_named": True, "merged_pr_token": "done-token"},
                       {"state": "ended_without_proof", "merged_pr_named": False, "abandoned": True}):
            with self.subTest(fields=fields):
                ops = self.closeout_ops()
                ops.pr_view.data["number"] = 42
                registry.update(lambda doc: doc["workers"]["w-done"].update(fields))
                self.assertTrue(herdr_coord._cleanup(closeout=True, ops=ops)["results"][0]["cleaned"])

    def test_closeout_cli_dispatch_and_mutually_exclusive_options(self):
        context = {"lane": "main", "tab_id": None, "pane_id": None, "controller": None, "source": "explicit"}
        with mock.patch.object(herdr_coord.lanes, "resolve_context", return_value=context), \
                mock.patch.object(herdr_coord, "_cleanup", return_value={}) as cleanup, \
                mock.patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(herdr_coord.main(["cleanup", "--closeout"]), 0)
        cleanup.assert_called_once_with(None, merged_pr=None, closeout=True, lane="main")
        for options in (("--abandon", "a-done"), ("--merged-pr", "a-done", "42")):
            with self.subTest(options=options), mock.patch("sys.stderr", new_callable=io.StringIO), \
                    self.assertRaises(SystemExit) as error:
                herdr_coord.main(["cleanup", "--closeout", *options])
            self.assertEqual(error.exception.code, 2)

    def test_closeout_status_displays_the_first_followup_reason(self):
        registry.update(lambda doc: doc["workers"]["w-done"].update(
            state_token="done-token", followup={"reasons": ["PR does not close #1", "issue #1 is still open"],
                                                "pr": 42, "checked_at": 1000, "token": "done-token"}))
        line = self.status_line("#1\t")
        self.assertIn("\tfollowup=PR does not close #1", line)
        self.assertNotIn("issue #1 is still open", line)

    def status_line(self, prefix):
        context = {"lane": "main", "tab_id": None, "pane_id": None, "controller": None, "source": "explicit"}
        with mock.patch.object(herdr_coord.lanes, "resolve_context", return_value=context), \
                mock.patch.object(herdr_coord.lanes, "read_snapshot", return_value=None), \
                mock.patch.object(herdr_coord.lanes, "claude_session_names", return_value={}), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(herdr_coord.main(["status"]), 0)
        return next(line for line in output.getvalue().splitlines() if line.startswith(prefix))

    def test_a_followup_note_holds_only_for_the_state_it_was_computed_for(self):
        # c15-build, 2026-12-01: a hold written while the worker had ended without proof still showed
        # after Drew answered and the worker moved on.
        ops = self.closeout_ops()
        ops.git_status = __import__("adapters").CommandResult(True, 0, " M wip.ts\n", "")
        registry.update(lambda doc: doc["workers"]["w-done"].update(
            state="ended_without_proof", state_token="ended-token"))
        with mock.patch.object(herdr_coord.time, "time", return_value=1000):
            herdr_coord._cleanup(closeout=True, ops=ops)
        reason = "worktree has uncommitted changes"
        worker = registry.load()["workers"]["w-done"]
        self.assertEqual((worker["state"], worker["followup"]["token"]), ("ended_without_proof", "ended-token"))
        self.assertIn(f"\tfollowup={reason}", self.status_line("#1\t"))  # still current: it shows

        registry.update(lambda doc: doc["workers"]["w-done"].update(
            state="waiting_background", state_token="moved-on-token"))
        self.assertNotIn("followup=", self.status_line("#1\t"))
        self.assertEqual(registry.followup_reasons(registry.load()["workers"]["w-done"]), [])

        # held(): the same reason found again for the new state is a new hold, reported once.
        def hold_again(**kwargs):
            registry.update(lambda doc: doc["workers"]["w-done"].update(
                state="done", state_token="done-token",
                followup={"reasons": [reason], "checked_at": 2000, "pr": 42, "token": "done-token"}))
        with mock.patch.object(herdr_coord, "_cleanup", side_effect=hold_again):
            self.assertEqual([entry["followup"] for entry in herdr_coord._auto_closeout("main")], [[reason]])
        self.assertIn(f"\tfollowup={reason}", self.status_line("#1\t"))  # a done worker's hold shows

    def test_a_followup_note_without_a_token_is_stale(self):
        registry.update(lambda doc: doc["workers"]["w-done"].update(
            state_token="done-token", followup={"reasons": ["issue #1 is still open"], "checked_at": 1000}))
        self.assertNotIn("followup=", self.status_line("#1\t"))

    # Ad-hoc sessions (Drew, 2026-11-30: finished sessions close on their own, and ones still needed stay open).
    MERGED_AT = "2026-11-30T12:00:00Z"
    MERGED_TS = 1796040000.0  # MERGED_AT as a timestamp

    def adhoc_ops(self, *, pr_state="MERGED", last_change=None, prompts=(), **fields):
        """prompts: (seconds after the merge or None for no time, text, "typed" or "queued")."""
        from test_finish import FakeOps, success

        tree = tempfile.TemporaryDirectory(dir=os.path.realpath(tempfile.gettempdir()))
        self.addCleanup(tree.cleanup)
        session = Path(tree.name) / "session.jsonl"
        with session.open("w", encoding="utf-8") as handle:
            for offset, text, kind in prompts:
                record = ({"type": "user", "message": {"role": "user", "content": text}} if kind == "typed" else
                          {"type": "attachment", "attachment": {"type": "queued_command", "commandMode": "prompt",
                                                                 "prompt": text}})
                if offset is not None:
                    stamp = datetime.fromtimestamp(self.MERGED_TS + offset, timezone.utc)
                    record["timestamp"] = stamp.isoformat().replace("+00:00", "Z")
                handle.write(json.dumps(record) + "\n")
        fields.setdefault("transcript_path", str(session))
        worker = {"worker_id": "w-adhoc", "adhoc": True, "issue": None, "agent_name": "c2-adhoc",
                  "state": "ended_without_proof", "state_token": "settled-token", "lane": "main",
                  "repo_path": self.home.name, "worktree_path": tree.name, "pane_id": "adhoc-pane",
                  "workspace_id": "coordinator-space", "final_message": "Delivered.",
                  "last_change": self.MERGED_TS - 3600 if last_change is None else last_change, **fields}
        registry.update(lambda doc: doc["workers"].update({"w-adhoc": worker}))
        ops = FakeOps()
        ops.prs = success([{"number": 77, "state": pr_state, "createdAt": "2026-11-30T10:00:00Z"}] if pr_state else [])
        ops.pr_view = success({"state": pr_state or "OPEN", "body": "Done.", "closingIssuesReferences": [],
                               "mergedAt": self.MERGED_AT if pr_state == "MERGED" else None, "headRefOid": "abc123"})
        ops.agent = success({"result": {"agent": {"agent_status": "idle"}}})
        adapters_mod = __import__("adapters")
        branch = adapters_mod.CommandResult(True, 0, "c2/adhoc\n", "")
        ops.git_status = adapters_mod.CommandResult(True, 0, "", "")
        ops.git_head = adapters_mod.CommandResult(True, 0, "abc123\n", "")
        ops.git_ahead = adapters_mod.CommandResult(True, 0, "0\n", "")
        def git(*args, **kwargs):
            if args == ("branch", "--show-current"):
                return ops._reply("git", args, kwargs, branch)
            if args == ("status", "--porcelain"):
                return ops._reply("git", args, kwargs, ops.git_status)
            if args == ("rev-parse", "HEAD"):
                return ops._reply("git", args, kwargs, ops.git_head)
            if args == ("rev-list", "--count", "@{u}..HEAD"):
                return ops._reply("git", args, kwargs, ops.git_ahead)
            return ops._reply("git", args, kwargs, branch)
        ops.git = git
        ops.sweep = lambda *args, **kwargs: ops._reply("sweep", args, kwargs, success())
        return ops

    def closeout_at(self, ops, now):
        with mock.patch.object(herdr_coord.time, "time", return_value=now), \
                mock.patch.object(finish, "_own_worktree_workspace", return_value=False):
            return herdr_coord._cleanup(closeout=True, ops=ops)["results"]

    def test_closeout_closes_a_settled_adhoc_worker_whose_branch_pr_merged(self):
        ops = self.adhoc_ops(typed_prompts=["Brainstorm the plan."])  # typed before it settled and merged
        results = self.closeout_at(ops, self.MERGED_TS + 60)
        self.assertEqual([result["cleaned"] for result in results], [True], results)
        worker = registry.load()["workers"]["w-adhoc"]
        self.assertEqual((worker["state"], worker["pr"]), ("cleaned", 77))
        self.assertIn(("git", ("branch", "--show-current")), [(call[0], call[1]) for call in ops.calls])
        self.assertIn(("pane", "close", "adhoc-pane"), [call[1] for call in ops.calls])
        self.assertEqual(ops.calls[-1][1][-1], "herdr cleanup: PR #77 merged")
        # Issue checks are not made for a worker with no issue.
        self.assertFalse([call for call in ops.calls if call[1][:2] == ("issue", "view")])

    def test_closeout_holds_a_merged_adhoc_worker_on_each_follow_up_signal(self):
        after = self.MERGED_TS + 300
        settled_after = {"last_change": after + 60}
        cases = (
            ("typed_after_merge", {**settled_after, "prompts": [(-600, "Build it.", "typed"),
                                                                (300, "Now build U2.", "typed")]},
             "more was asked of it after it finished"),
            # GLM F1: typed while it still ran after the merge, so nothing reopened it.
            ("queued_while_running", {**settled_after, "prompts": [(300, "Now build U2.", "queued")]},
             "more was asked of it after it finished"),
            # GLM F9: a prompt within the clock margin of the merge counts as after it.
            ("near_merge", {**settled_after, "prompts": [(-60, "Now build U2.", "typed")]},
             "more was asked of it after it finished"),
            ("undated_prompt", {**settled_after, "prompts": [(None, "Now build U2.", "typed")]},
             "could not check: no readable transcript"),
            ("no_transcript", {**settled_after, "transcript_path": "/nonexistent/session.jsonl"},
             "could not check: no readable transcript"),
            ("relay", settled_after, "more was asked of it after it finished"),
            # GLM delta R6: settled before the merge, but a prompt the watcher has not yet seen.
            ("unseen_prompt", {"prompts": [(300, "Now build U2.", "typed")]},
             "more was asked of it after it finished"),
            ("decision", {"drew_decision": {"state_token": "settled-token"}}, "a decision waits on Drew"),
        )
        for signal, fields, reason in cases:
            with self.subTest(signal=signal):
                ops = self.adhoc_ops(**fields)
                registry.update(lambda doc: doc.update(actions={"a": {
                    "kind": "relay", "worker_id": "w-adhoc", "created_at": after, "text": "Now build U2."}}
                    if signal == "relay" else {}))
                results = self.closeout_at(ops, after + 120)
                worker = registry.load()["workers"]["w-adhoc"]
                self.assertEqual(worker["state"], "ended_without_proof")
                self.assertEqual(worker["followup"]["reasons"], [reason])
                self.assertEqual(results[0]["followup"]["reasons"], [reason])
                self.assertNotIn("closeout", worker)
                self.assertFalse([call for call in ops.calls if call[0] in ("herdr", "sweep")])

    def test_closeout_closes_a_merged_adhoc_worker_after_only_housekeeping_turns(self):
        after = self.MERGED_TS + 300
        ops = self.adhoc_ops(last_change=after + 60, typed_prompts=["Brainstorm it.", "did it merge?"],
                             prompts=[(-3600, "Brainstorm it.", "typed"), (300, "did it merge?", "typed")])
        self.assertTrue(self.closeout_at(ops, after + 120)[0]["cleaned"])

    def test_closeout_leaves_an_adhoc_worker_with_an_open_pr_or_in_the_main_checkout(self):
        for case in ("open_pr", "main_checkout", "not_settled"):
            with self.subTest(case=case):
                fields = {"worktree_path": self.home.name} if case == "main_checkout" else (
                    {"state": "running"} if case == "not_settled" else {})
                ops = self.adhoc_ops(pr_state="OPEN" if case == "open_pr" else "MERGED", **fields)
                before = registry.load()
                self.assertEqual(self.closeout_at(ops, self.MERGED_TS + 10 * 86400), [])
                self.assertEqual(registry.load(), before)
                self.assertFalse([call for call in ops.calls if call[0] in ("herdr", "sweep")])

    def test_closeout_closes_an_adhoc_worker_without_a_pr_only_after_72_idle_hours(self):
        settled = 1_000_000.0
        for pr_state in (None, "CLOSED"):
            with self.subTest(pr_state=pr_state):
                ops = self.adhoc_ops(pr_state=pr_state, last_change=settled)
                self.assertEqual(self.closeout_at(ops, settled + finish.ADHOC_IDLE_CLOSE_SECONDS - 1), [])
                self.assertEqual(registry.load()["workers"]["w-adhoc"]["state"], "ended_without_proof")
                results = self.closeout_at(ops, settled + finish.ADHOC_IDLE_CLOSE_SECONDS)
                self.assertTrue(results[0]["cleaned"], results)
                self.assertEqual(ops.calls[-1][1][-1], "herdr cleanup: ad-hoc session idle")
                self.assertNotIn("pr", registry.load()["workers"]["w-adhoc"])

    def test_closeout_closes_an_idle_adhoc_worker_even_if_final_message_mentions_follow_up(self):
        ops = self.adhoc_ops(pr_state=None, last_change=0, final_message="Requirements done; U2 is still need-to-do, TODO.")
        results = self.closeout_at(ops, 10 * 86400)
        self.assertTrue(results[0]["cleaned"], results)
        self.assertEqual(registry.load()["workers"]["w-adhoc"]["state"], "cleaned")

    def test_closeout_never_closes_a_busy_adhoc_session_and_drops_its_mark(self):
        from test_finish import success
        ops = self.adhoc_ops()
        ops.agent = success({"result": {"agent": {"agent_status": "working"}}})
        results = self.closeout_at(ops, self.MERGED_TS + 60)
        self.assertFalse(results[0]["cleaned"])
        self.assertIn("working", results[0]["reason"])
        worker = registry.load()["workers"]["w-adhoc"]
        self.assertEqual((worker["state"], worker["state_token"]), ("ended_without_proof", "settled-token"))
        self.assertFalse({"closeout", "pr"} & set(worker))  # GLM F7: the claim's PR goes with it
        self.assertFalse([call for call in ops.calls if call[1][1:2] == ("close",) or call[0] == "sweep"])

    def test_bare_cleanup_and_a_stale_closeout_mark_never_close_an_adhoc_worker(self):
        ops = self.adhoc_ops()
        self.assertNotIn(None, [result["issue"] for result in herdr_coord._cleanup(ops=ops)["results"]])
        self.assertEqual(registry.load()["workers"]["w-adhoc"]["state"], "ended_without_proof")
        stale = {**registry.load()["workers"]["w-adhoc"], "closeout": {"token": "an-earlier-settle", "pr": 77}}
        self.assertFalse(finish.adhoc_closeout_applies(stale))
        self.assertIn("closeout or cleanup --abandon", finish.cleanup(stale, ops=ops)["reason"])

    def test_auto_closeout_reports_closes_and_new_holds_only(self):
        ops = self.adhoc_ops()
        real = herdr_coord._cleanup
        with mock.patch.object(herdr_coord.time, "time", return_value=self.MERGED_TS + 60), \
                mock.patch.object(finish, "_own_worktree_workspace", return_value=False), \
                mock.patch.object(herdr_coord, "_cleanup", side_effect=lambda **kwargs: real(ops=ops, **kwargs)):
            beats = []
            news = herdr_coord._auto_closeout("main", beat=lambda: beats.append(True))
        self.assertEqual(len(beats), len(registry.load()["workers"]))  # a heartbeat before each worker
        self.assertEqual([(entry["agent_name"], entry["cleaned"], entry["pr"]) for entry in news],
                         [("c2-adhoc", True, 77)])
        # A hold is reported once; the same hold again, or a failed lookup alone, is not.
        def hold(reasons):
            def run(**kwargs):
                registry.update(lambda doc: doc["workers"]["w-done"].update(
                    state_token="done-token", followup={"reasons": reasons, "token": "done-token"}))
            return run
        both = ["PR notes unresolved work", "issue #1 is still open"]
        for reasons, expected in ((["PR notes unresolved work"], 1), (["PR notes unresolved work"], 0),
                                  (["could not check: HTTP 503"], 0), (both, 1),
                                  (both[::-1], 0), (both[1:], 0)):  # reordered or shrunk is not news
            with mock.patch.object(herdr_coord, "_cleanup", side_effect=hold(reasons)):
                self.assertEqual(len(herdr_coord._auto_closeout("main")), expected, reasons)

    def test_a_failed_lookup_between_two_holds_reports_nothing(self):
        # c14-email, 2026-12-04: a flaky gh lookup replaced a held worker's note with "could not check"
        # (hidden as no hold), so the next good lookup reported the same hold again, wake after wake.
        from test_finish import failure, success

        ops = self.adhoc_ops(final_message="Merged.")
        ops.git_status = __import__("adapters").CommandResult(True, 0, " M wip.ts\n", "")
        held = ["worktree has uncommitted changes"]
        real, good = herdr_coord._cleanup, ops.prs

        def closeout(prs=good, relay=False):
            ops.prs = prs
            if relay:
                registry.update(lambda doc: doc.update(actions={"a": {
                    "kind": "relay", "worker_id": "w-adhoc", "created_at": self.MERGED_TS + 300,
                    "text": "Now build U2."}}))
            with mock.patch.object(herdr_coord.time, "time", return_value=self.MERGED_TS + 600), \
                    mock.patch.object(finish, "_own_worktree_workspace", return_value=False), \
                    mock.patch.object(herdr_coord, "_cleanup",
                                      side_effect=lambda **kwargs: real(ops=ops, **kwargs)):
                news = herdr_coord._auto_closeout("main")
            return [entry["followup"] for entry in news if entry["agent_name"] == "c2-adhoc"]

        self.assertEqual(closeout(), [held])  # run 1: the hold is reported once
        self.assertEqual(closeout(prs=failure("connect timeout")), [])  # run 2: the lookup fails
        self.assertEqual(closeout(), [])  # run 3: the same hold again is not news
        self.assertEqual(registry.load()["workers"]["w-adhoc"]["state"], "ended_without_proof")
        # A genuinely new reason for the same settle is still reported, once.
        more = [*held, "more was asked of it after it finished"]
        self.assertEqual(closeout(relay=True), [more])
        self.assertEqual(closeout(prs=failure("connect timeout")), [])
        self.assertEqual(closeout(), [])
        # A dead closeout claim hides nothing: its note is the settle it was claimed from.
        registry.update(lambda doc: doc["workers"]["w-adhoc"].update(
            state="cleaning", state_token="dead-claim", closeout={"token": "settled-token", "pr": 77},
            cleanup_from={"state": "ended_without_proof", "state_token": "settled-token",
                          "owner": {"pid": 999999, "created": 0}}))
        with mock.patch.object(herdr_coord.lanes, "claim_owner_alive", return_value=False):
            self.assertEqual(closeout(prs=failure("connect timeout")), [])
        # A later merged PR on the branch does not inherit the earlier PR's hold through a failed lookup.
        ops.pr_view = failure("connect timeout")
        newer = success([*good.data, {"number": 78, "state": "MERGED", "createdAt": "2026-11-30T11:00:00Z"}])
        self.assertEqual(closeout(prs=newer), [])
        ops.pr_view = success({"state": "MERGED", "body": "Done.", "closingIssuesReferences": [],
                               "mergedAt": self.MERGED_AT, "headRefOid": "abc123"})
        self.assertEqual(closeout(prs=newer), [more])
        self.assertEqual(registry.load()["workers"]["w-adhoc"]["followup"]["pr"], 78)
        # A hold on another PR is news even with fewer reasons (the relay predates this merge).
        ops.pr_view.data["mergedAt"] = "2026-11-30T13:00:00Z"
        newest = success([*newer.data, {"number": 79, "state": "MERGED", "createdAt": "2026-11-30T12:30:00Z"}])
        self.assertEqual(closeout(prs=newest), [held])

    def test_a_failed_lookup_keeps_no_hold_whose_pr_the_note_does_not_name(self):
        # Codex delta review: an issue worker that ended without proof and has no recorded PR finds its PR
        # by branch, so its note names none; a failed lookup of a newer PR must not carry the old hold.
        from test_finish import failure, success

        ops = self.closeout_ops()
        registry.update(lambda doc: doc["workers"]["w-done"].update(
            pr=None, state="ended_without_proof", state_token="ended-token"))
        ops.git_status = __import__("adapters").CommandResult(True, 0, " M wip.ts\n", "")
        real, held = herdr_coord._cleanup, [["worktree has uncommitted changes"]]

        def closeout():
            with mock.patch.object(herdr_coord, "_cleanup", side_effect=lambda **kwargs: real(ops=ops, **kwargs)):
                return [entry["followup"] for entry in herdr_coord._auto_closeout("main") if entry["issue"] == 1]

        self.assertEqual(closeout(), held)
        ops.prs, view = success([*ops.prs.data, {"number": 43, "state": "MERGED"}]), ops.pr_view
        ops.pr_view = failure("HTTP 503")
        self.assertEqual(closeout(), [])
        ops.pr_view = view
        self.assertEqual(closeout(), held)  # PR #43's own hold, reported once

    # Closeout's hold contract, one row per sequence of checks on one settle of an issue worker: each
    # check is (reasons, the PR it read), and each closeout says whether follow --wake hears of it.
    # This table closes the contract after two review rounds whose finding the previous fix introduced.
    FAIL = "could not check: HTTP 503"
    HOLD_TABLE = (
        ("same PR, lookup fails before finding it", ((["R"], 42, True), ([FAIL], None, False), (["R"], 42, False))),
        ("same PR, its detail lookup fails", ((["R"], 42, True), ([FAIL], 42, False), (["R"], 42, False))),
        ("partial failure", ((["R", "S"], 42, True), (["R", FAIL], 42, False), (["R", "S"], 42, False))),
        ("shrunk or reordered", ((["R", "S"], 42, True), (["S", "R"], 42, False), (["S"], 42, False))),
        ("new reason", ((["R"], 42, True), (["R", "S"], 42, True), (["R", "S"], 42, False))),
        ("newer PR, same reasons", ((["R"], 42, True), (["R"], 43, True))),
        ("newer PR, fewer reasons", ((["R", "S"], 42, True), (["R"], 43, True))),
        ("newer PR behind a failure", ((["R"], 42, True), ([FAIL], 43, False), (["R"], 43, True))),
        ("no PR, then one", ((["F"], None, True), ([FAIL], None, False), (["F"], None, False), (["F"], 77, True))),
        ("failure first", (([FAIL], None, False), (["R"], 42, True))),
    )

    def test_closeout_hold_decision_table(self):
        for name, checks in self.HOLD_TABLE:
            with self.subTest(name):
                registry.update(lambda doc: doc["workers"]["w-done"].update(
                    state="ended_without_proof", state_token=f"token-{name}", followup=None))
                for step, (reasons, pr, heard) in enumerate(checks):
                    def check(worker, doc, ops, checked=None):
                        if checked is not None:
                            checked["pr"] = pr
                        return list(reasons)
                    with mock.patch.object(finish, "followup_reasons", side_effect=check):
                        news = [entry for entry in herdr_coord._auto_closeout("main") if entry["issue"] == 1]
                    self.assertEqual(bool(news), heard, (step, reasons, pr))

    def test_closeout_does_not_claim_an_adhoc_worker_once_a_decision_waits_on_drew(self):
        # GLM F2: a decision recorded after closeout looked, without changing the worker's token.
        ops = self.adhoc_ops()
        real = finish.adhoc_closeout

        def decided_meanwhile(*args, **kwargs):
            outcome = real(*args, **kwargs)
            registry.update(lambda doc: doc["workers"]["w-adhoc"].update(
                drew_decision={"state_token": "settled-token", "recommendation": "keep"}))
            return outcome

        with mock.patch.object(finish, "adhoc_closeout", side_effect=decided_meanwhile):
            results = self.closeout_at(ops, self.MERGED_TS + 60)
        self.assertFalse(results[0]["cleaned"])
        worker = registry.load()["workers"]["w-adhoc"]
        self.assertEqual((worker["state"], worker["state_token"]), ("ended_without_proof", "settled-token"))
        self.assertFalse({"cleanup_from", "closeout", "pr"} & set(worker))
        self.assertFalse([call for call in ops.calls if call[0] in ("herdr", "sweep")])

    def test_a_held_takeover_of_a_dead_closeout_claim_gives_the_worker_back(self):
        # GLM F3: the hold path left the worker in `cleaning`, out of reach of the watcher and relays.
        ops = self.adhoc_ops(last_change=self.MERGED_TS + 600)
        ops.git_status = __import__("adapters").CommandResult(True, 0, " M wip.ts\n", "")
        registry.update(lambda doc: doc["workers"]["w-adhoc"].update(
            state="cleaning", state_token="dead-claim", pr=77, closeout={"token": "settled-token", "pr": 77},
            cleanup_from={"state": "ended_without_proof", "state_token": "settled-token",
                          "owner": {"pid": 999999, "created": 0}}))
        with mock.patch.object(herdr_coord.lanes, "claim_owner_alive", return_value=False):
            results = self.closeout_at(ops, self.MERGED_TS + 900)
        self.assertEqual(results[0]["followup"]["reasons"], ["worktree has uncommitted changes"])
        self.assertEqual(results[0]["followup"]["pr"], 77)
        worker = registry.load()["workers"]["w-adhoc"]
        self.assertEqual((worker["state"], worker["state_token"]), ("ended_without_proof", "settled-token"))
        self.assertFalse({"cleanup_from", "closeout", "pr"} & set(worker))  # GLM delta R3

    def test_closeout_leaves_a_session_working_inside_the_main_checkout(self):
        # GLM F10: a subfolder of the repository is still the main checkout.
        inside = Path(self.home.name) / "sub"
        inside.mkdir()
        ops = self.adhoc_ops(pr_state=None, last_change=0, worktree_path=str(inside))
        self.assertEqual(self.closeout_at(ops, 10 * 86400), [])
        self.assertEqual(registry.load()["workers"]["w-adhoc"]["state"], "ended_without_proof")

    def test_auto_closeout_reports_only_its_own_lane_and_ignores_lookup_noise(self):
        # GLM F6 and F8.
        registry.update(lambda doc: doc["workers"].update({
            "w-other": {"worker_id": "w-other", "issue": 9, "lane": "other", "state": "done"},
            "w-flaky": {"worker_id": "w-flaky", "issue": 8, "lane": "main", "state": "done", "state_token": "t8",
                        "followup": {"reasons": ["issue #8 is still open", "could not check: timeout 30.01s"],
                                     "token": "t8"}}}))

        def run(**kwargs):
            def change(doc):
                doc["workers"]["w-other"].update(followup={"reasons": ["PR notes unresolved work"]})
                doc["workers"]["w-flaky"]["followup"]["reasons"][1] = "could not check: timeout 30.02s"
            registry.update(change)

        with mock.patch.object(herdr_coord, "_cleanup", side_effect=run):
            self.assertEqual(herdr_coord._auto_closeout("main"), [])


    def test_a_decision_refusal_of_a_taken_over_claim_gives_the_worker_back_clean(self):
        # GLM delta R2: the dead claim's mark and PR must not outlive the refusal.
        ops = self.adhoc_ops()
        registry.update(lambda doc: doc["workers"]["w-adhoc"].update(
            state="cleaning", state_token="dead-claim", pr=77, closeout={"token": "settled-token", "pr": 77},
            cleanup_from={"state": "ended_without_proof", "state_token": "settled-token",
                          "owner": {"pid": 999999, "created": 0}}))
        real = finish.adhoc_closeout

        def decided_meanwhile(*args, **kwargs):
            outcome = real(*args, **kwargs)
            registry.update(lambda doc: doc["workers"]["w-adhoc"].update(
                drew_decision={"state_token": "settled-token", "recommendation": "keep"}))
            return outcome

        with mock.patch.object(herdr_coord.lanes, "claim_owner_alive", return_value=False), \
                mock.patch.object(finish, "adhoc_closeout", side_effect=decided_meanwhile):
            results = self.closeout_at(ops, self.MERGED_TS + 60)
        self.assertFalse(results[0]["cleaned"])
        worker = registry.load()["workers"]["w-adhoc"]
        self.assertEqual((worker["state"], worker["state_token"]), ("ended_without_proof", "settled-token"))
        self.assertFalse({"cleanup_from", "closeout", "pr"} & set(worker))
        self.assertFalse([call for call in ops.calls if call[0] in ("herdr", "sweep")])

    def test_an_unreadable_transcript_record_holds_the_worker_open(self):
        # GLM delta R5: any failure reading prompts holds rather than escaping closeout.
        ops = self.adhoc_ops(prompts=[(300, "did it merge?", "typed")])
        with mock.patch.object(watch, "_prompt_texts", side_effect=KeyError("message")):
            results = self.closeout_at(ops, self.MERGED_TS + 600)
        self.assertEqual(results[0]["followup"]["reasons"], ["could not check: no readable transcript"])


if __name__ == "__main__":
    unittest.main()
