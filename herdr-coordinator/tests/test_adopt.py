"""Adoption and its downstream paths use only temporary files and fake external ops."""

import copy
import io
import json
import os
import shlex
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import actions
import adapters
import finish
import herdr_coord
import lanes
import registry
import repo_root
import start
import transcript
import watch
from test_actions import FakeOps as ActionOps, PROMPT, END, TOOL, RESULT, QUOTA
from test_start import TRUST_DIALOG_SCREEN, failure, success
from test_transcript import background_pair


class AdoptOps(ActionOps):
    def __init__(self, root):
        super().__init__(root / "projects")
        self.repo = root / "repo"
        self.tree = root / "linked tree"
        self.repo.mkdir()
        self.tree.mkdir()
        self.agent = {
            "agent": "claude", "name": "research", "agent_session": {"kind": "id", "value": "session-1"},
            "agent_status": "idle", "cwd": str(self.tree), "pane_id": "w2:p1",
            "workspace_id": "w2", "terminal_title_stripped": "Automation ideation brief",
        }
        self.sessions["research"] = "session-1"
        self.listed = [self.repo, self.tree]
        self.agent_missing = False
        self.status_output = ""
        self.others = []  # further live agents, looked up by name
        self.worktrees = {}  # git cwd -> listed worktrees, for other repositories
        self.start_failures = []  # error codes `agent start` returns before it succeeds
        self.pane_screen = None  # what `pane read` returns; None fails the read
        self.workspaces = {"w2": self.tree}  # workspace id -> the checkout herdr opened it on
        self.write("session-1", [PROMPT, END])

    def tab_cwd(self):
        (create,) = [args for args, _ in self.calls if args[:2] == ("tab", "create")][-1:]
        return create[create.index("--cwd") + 1]

    def herdr(self, *args, **kwargs):
        if args[:2] == ("agent", "get"):
            self.calls.append((args, kwargs))
            other = next((agent for agent in self.others if agent.get("name") == args[2]), None)
            if other is not None:
                return success({"result": {"agent": copy.deepcopy(other)}})
            if self.agent_missing or args[2] != self.agent["name"]:
                return failure("agent_not_found")
            return success({"result": {"agent": copy.deepcopy(self.agent)}})
        if args[:2] == ("agent", "list"):
            self.calls.append((args, kwargs))
            return success({"result": {"agents": [copy.deepcopy(agent) for agent in (self.agent, *self.others)]}})
        if args[:2] == ("pane", "get"):
            self.calls.append((args, kwargs))
            return success({"result": {"pane": {"pane_id": args[2], "workspace_id": "w17", "tab_id": "w17:t1"}}})
        if args[:2] in {("tab", "create"), ("tab", "close")}:
            self.calls.append((args, kwargs))
            return success({"result": {"tab": {"tab_id": "w17:t2"}, "root_pane": {"pane_id": "w17:p2"}}})
        if args[:2] == ("pane", "read"):
            self.calls.append((args, kwargs))
            if self.pane_screen is None:
                return failure("pane_not_found")
            return adapters.CommandResult(True, 0, self.pane_screen, "")
        if args[:2] == ("agent", "start"):
            self.calls.append((args, kwargs))
            if self.start_failures:
                return failure(self.start_failures.pop(0))
            # A fresh session: herdr knows its id, but no transcript exists before the first prompt.
            self.agent = {"agent": "claude", "name": args[2], "agent_session": {"kind": "id", "value": "session-adhoc"},
                          "agent_status": "idle", "cwd": self.tab_cwd(), "pane_id": args[args.index("--pane") + 1],
                          "workspace_id": "w17", "tab_id": "w17:t2"}
            return success({"result": {"agent": copy.deepcopy(self.agent)}})
        if args[:2] == ("agent", "rename"):
            self.calls.append((args, kwargs))
            assert args[2] == self.agent["pane_id"], args
            self.agent["name"] = args[3]
            return success({"result": {"agent": copy.deepcopy(self.agent)}})
        if args[:2] in {("workspace", "close"), ("pane", "close")}:
            self.calls.append((args, kwargs))
            return success()
        if args[:2] == ("workspace", "get"):
            # Worktree provenance as herdr 0.9.5 reports it (tests/fixtures/herdr-workspace-get-worker.json).
            if args[2] in self.workspace_labels:
                result = super().herdr(*args, **kwargs)  # the label handoff reads
            else:
                self.calls.append((args, kwargs))
                result = success({"result": {"workspace": {"workspace_id": args[2]}}})
            workspace = result.data["result"]["workspace"]
            workspace.pop("worktree", None)
            checkout = self.workspaces.get(args[2])
            if checkout is not None:
                workspace["worktree"] = {"checkout_path": str(checkout), "is_linked_worktree": checkout != self.repo}
            return result
        return super().herdr(*args, **kwargs)

    def git(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if args == ("worktree", "list", "--porcelain"):
            listed = self.worktrees.get(str(kwargs.get("cwd")), self.listed)
            return adapters.CommandResult(True, 0, "".join(
                f"worktree {path}\nHEAD abc\nbranch refs/heads/test\n\n" for path in listed), "")
        if args == ("status", "--porcelain"):
            return adapters.CommandResult(True, 0, self.status_output, "")
        if args == ("fetch", "origin", "main"):
            return adapters.CommandResult(True, 0, "", "")
        if args[:3] == ("rev-parse", "--verify", "--quiet"):
            return adapters.CommandResult(False, 1, "", "")
        if args[:3] == ("worktree", "add", "-b"):
            Path(args[4]).mkdir()
            self.listed.append(Path(args[4]))
            return adapters.CommandResult(True, 0, "", "")
        raise AssertionError(f"unexpected git operation: {args}")


class AdoptTests(unittest.TestCase):
    def setUp(self):
        if sys.platform != "win32":
            # Watcher sleep mocks must not interrupt the real ps subprocess's wait loop.
            self.enterContext(mock.patch.object(subprocess, "time", SimpleNamespace(sleep=time.sleep)))
        temporary = tempfile.TemporaryDirectory(dir=os.path.realpath(tempfile.gettempdir()))
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        environment = dict(os.environ, HERDR_COORD_HOME=str(self.root / "home"),
                           HERDR_COORD_BASE=str(self.root / "base"), LOCALAPPDATA=str(self.root / "local"))
        for key in ("HERDR_WORKSPACE_ID", "HERDR_TAB_ID", "HERDR_PANE_ID", "HERDR_COORD_REPO"):
            environment.pop(key, None)
        self.enterContext(mock.patch.dict(os.environ, environment, clear=True))
        self.ops = AdoptOps(self.root)
        self.enterContext(mock.patch.object(herdr_coord, "_ensure_watcher", return_value=None))
        self.enterContext(mock.patch.object(adapters, "herdr", side_effect=self.ops.herdr))
        self.enterContext(mock.patch.object(adapters, "git", side_effect=self.ops.git))
        self.enterContext(mock.patch.object(start, "PROJECTS_ROOT", self.ops.projects_root))
        self.enterContext(mock.patch.object(lanes, "read_snapshot", return_value=None))
        self.enterContext(mock.patch.object(lanes, "claude_session_names", return_value={}))
        watch._TRANSCRIPTS.clear()
        watch._SETTLED_PROBES.clear()
        registry.create_lane("research-lane")
        self.context = {"lane": "research-lane", "tab_id": "w1:t1", "pane_id": "w1:p1",
                        "controller": {"agent": "claude", "kind": "id", "value": "coordinator"}}
        registry.update(lambda doc: doc["tab_bindings"].update({"w1:t1": {
            "lane": "research-lane", "pane_id": "w1:p1", "controller": self.context["controller"]}}))

    def adopt(self, **kwargs):
        return start.adopt(self.ops.repo, kwargs.pop("name", "research"), lane="research-lane",
                           ops=self.ops, **kwargs)

    def worker(self):
        return next(iter(registry.load()["workers"].values()))

    def update_worker(self, **fields):
        worker_id = self.worker()["worker_id"]
        registry.update(lambda doc: doc["workers"][worker_id].update(fields))

    def poll(self, now=100):
        return watch.poll_once(ops=self.ops, now=now)

    def test_records_fields_offset_and_bookkeeping_event(self):
        worker = self.adopt(tag="C2 - coordinator")
        expected = {
            "worker_id": f"{os.path.normcase(str(self.ops.repo))}@research", "adhoc": True, "issue": None,
            "repo_path": str(self.ops.repo), "lane": "research-lane", "label_tag": "C2",
            "title": "Automation ideation brief", "agent_name": "research", "pane_id": "w2:p1",
            "workspace_id": "w2", "session_id": "session-1", "worktree_path": str(self.ops.tree),
            "transcript_path": str(self.ops.path("session-1")),
            "transcript_offset": self.ops.path("session-1").stat().st_size,
            "state": "awaiting_merge", "phase": "mode_checked",
        }
        self.assertEqual({key: worker[key] for key in expected}, expected)
        self.assertEqual(self.worker(), worker)
        (event,) = registry.read_events(0, lane="research-lane")
        self.assertEqual(event["kind"], "worker_adopted")
        self.assertEqual(event["lanes"], ["research-lane"])
        self.assertIn("worker_adopted", registry.BOOKKEEPING_EVENT_KINDS)
        self.assertFalse(registry.event_actionable(event))
        self.assertFalse(registry.read_events(0, lane="main"))
        self.assertFalse(self.ops.sends)

    def test_offset_stops_before_a_record_still_being_written(self):
        complete = self.ops.path("session-1").stat().st_size
        with self.ops.path("session-1").open("ab") as handle:
            handle.write(b'{"type": "assistant", "partial')
        worker = self.adopt()
        self.assertEqual((worker["transcript_offset"], worker["adopted_offset"]), (complete, complete))

    def test_title_label_then_agent_name_fallback_and_working_state(self):
        self.ops.agent.update(agent_status="working", terminal_title_stripped="")
        worker = self.adopt()
        self.assertEqual(worker["title"], "research")
        self.assertEqual(worker["state"], "running")
        self.update_worker(state="cleaned")
        self.assertEqual(self.adopt(label="Research choices")["title"], "Research choices")

    def test_pane_id_resolves_to_agent_name(self):
        self.assertEqual(self.adopt(name="w2:p1")["agent_name"], "research")
        self.assertIn(("agent", "list"), [args for args, _ in self.ops.calls])

    def test_adopting_mid_turn_settles_without_replaying_its_old_prompt(self):
        self.ops.agent["agent_status"] = "working"
        self.adopt()
        self.assertFalse(self.poll())
        self.ops.write("session-1", [END], append=True)
        events = self.poll(101)
        self.assertEqual(self.worker()["state"], "ended_without_proof")
        (event,) = [event for event in events if event["kind"] == "worker_state"]
        self.assertEqual(event["payload"]["state"], "ended_without_proof")
        self.assertEqual(actions.records_for(self.worker(), self.ops), [END])
        self.assertFalse(self.ops.sends)

    def test_accepts_repository_and_registered_worktree_subdirectories(self):
        for root in (self.ops.repo, self.ops.tree):
            with self.subTest(root=root):
                cwd = root / "src"
                cwd.mkdir()
                self.ops.agent["cwd"] = str(cwd)
                worker = self.adopt()
                # The containing checkout, so cleanup can recognise a linked tree.
                self.assertEqual(worker["worktree_path"], str(root))
                self.update_worker(state="cleaned")

    def test_refusals_change_no_workers_or_events(self):
        cases = (
            ({"agent": "codex"}, {}, "claude"),
            ({"agent_session": None}, {}, "session id"),
            ({"cwd": str(self.root / "repo-lookalike")}, {}, "outside"),
            ({}, {"caller_pane_id": "w2:p1"}, "own pane"),
        )
        original = copy.deepcopy(self.ops.agent)
        for changes, kwargs, message in cases:
            with self.subTest(message=message):
                self.ops.agent = {**copy.deepcopy(original), **changes}
                before = registry.load()
                events = registry.read_events(0, lane=None)
                with self.assertRaisesRegex(start.StartError, message):
                    self.adopt(**kwargs)
                self.assertEqual(registry.load(), before)
                self.assertEqual(registry.read_events(0, lane=None), events)
                self.assertFalse(self.ops.sends)

    def test_refuses_every_lanes_bound_controller(self):
        for controller in ({"pane_id": "w2:p1", "controller": {"value": "other"}},
                           {"pane_id": "different-pane", "controller": {"value": "session-1"}}):
            with self.subTest(controller=controller):
                registry.update(lambda doc: doc["tab_bindings"].update({
                    "w2:t1": {"lane": "main", **controller}}))
                before = registry.load()
                with self.assertRaisesRegex(start.StartError, "controller pane"):
                    self.adopt()
                self.assertEqual(registry.load(), before)
                self.assertFalse(registry.read_events(0, lane=None))

    def test_refuses_duplicate_name_pane_or_session_in_any_lane(self):
        for field, value in (("agent_name", "research"), ("pane_id", "w2:p1"), ("session_id", "session-1")):
            with self.subTest(field=field):
                registry.update(lambda doc: doc["workers"].update({"existing": {
                    "worker_id": "existing", "issue": 42, "state": "done", "lane": "main", field: value}}))
                before = registry.load()
                with self.assertRaisesRegex(start.StartError, "already tracks"):
                    self.adopt()
                self.assertEqual(registry.load(), before)
                self.assertFalse(registry.read_events(0, lane=None))

    def test_adopts_before_first_prompt_and_finds_the_transcript_later(self):
        # Live 2026-11-18: a fresh session has a herdr session id but no transcript until its first prompt.
        self.ops.agent["agent_session"] = {"kind": "id", "value": "session-new"}
        worker = self.adopt()
        self.assertEqual((worker["transcript_path"], worker["transcript_offset"], worker["adopted_offset"]),
                         (None, 0, 0))
        self.assertEqual(worker["state"], "awaiting_merge")
        self.assertFalse(self.poll(100))  # still no file: nothing to read, nothing reported
        self.ops.write("session-new", [PROMPT, END])
        self.poll(200)
        self.assertEqual(self.worker()["transcript_path"], str(self.ops.path("session-new")))
        self.assertGreater(self.worker()["transcript_offset"], 0)
        self.assertFalse(self.ops.sends)

    def resume_in_new_pane(self, *, name=None):
        """The tracked session resumed by hand (`claude --resume`) in another pane."""
        self.ops.agent = {**self.ops.agent, "name": name, "pane_id": "w3:p1", "workspace_id": "w3",
                          "tab_id": "w3:t1"}

    def test_adopting_a_resumed_session_repoints_the_worker(self):
        # Live 2026-11-18: resumed from w18:p1 into w19:p1, the registry kept the closed pane.
        original = self.adopt()
        self.resume_in_new_pane()
        repointed = self.adopt(name="w3:p1")
        self.assertEqual(len(registry.load()["workers"]), 1)
        worker = self.worker()
        self.assertEqual((worker["worker_id"], worker["agent_name"], worker["pane_id"], worker["workspace_id"],
                          worker["tab_id"], worker["session_id"]),
                         (original["worker_id"], "research", "w3:p1", "w3", "w3:t1", "session-1"))
        self.assertEqual(repointed["repointed_from"]["pane_id"], "w2:p1")
        self.assertEqual(self.ops.agent["name"], "research")  # the new agent took the recorded name
        self.assertIn(("agent", "rename", "w3:p1", "research"), [args for args, _ in self.ops.calls])
        (event,) = [event for event in registry.read_events(0, lane="research-lane")
                    if event["kind"] == "worker_repointed"]
        self.assertFalse(registry.event_actionable(event))
        self.assertEqual(event["payload"]["previous"]["pane_id"], "w2:p1")
        self.assertFalse(self.ops.sends)
        self.assertFalse(self.poll(300))  # the watcher now finds the worker by its name
        self.assertEqual(self.worker()["pane_id"], "w3:p1")

    def test_repointing_restores_a_worker_the_watcher_marked_lost(self):
        self.adopt()
        self.update_worker(state="lost", agent_get_failures=3)
        self.ops.agent["agent_status"] = "working"
        self.resume_in_new_pane(name="research-2")
        worker = self.adopt(name="research-2")
        self.assertEqual((worker["state"], worker["agent_name"], worker["pane_id"]), ("running", "research", "w3:p1"))
        self.assertNotIn("agent_get_failures", worker)

    def test_repoint_refuses_while_the_recorded_agent_is_still_live_or_another_lane_owns_it(self):
        self.adopt()
        self.ops.others = [copy.deepcopy(self.ops.agent)]  # the recorded agent still runs at w2:p1
        self.resume_in_new_pane()
        before = registry.load()
        with self.assertRaisesRegex(start.StartError, "still live at pane w2:p1"):
            self.adopt(name="w3:p1")
        self.assertEqual(registry.load(), before)
        self.ops.others = []
        registry.create_lane("other-lane")
        with self.assertRaisesRegex(start.StartError, "lane research-lane already tracks"):
            start.adopt(self.ops.repo, "w3:p1", lane="other-lane", ops=self.ops)
        self.assertEqual(registry.load()["workers"], before["workers"])

    def test_repoint_refuses_a_coordinator_or_tracked_pane_before_renaming_it(self):
        # Codex review 2026-11-18: the re-point skipped adopt's ownership checks and renamed the pane.
        self.adopt()
        self.resume_in_new_pane()
        for name, seed in (("controller", lambda doc: doc["tab_bindings"].update(
                               {"w3:t1": {"lane": "other", "pane_id": "w3:p1", "controller": {"value": "x"}}})),
                           ("worker", lambda doc: doc["workers"].update({"other": {
                               "worker_id": "other", "adhoc": True, "issue": None, "state": "awaiting_merge",
                               "lane": "research-lane", "pane_id": "w3:p1"}}))):
            with self.subTest(name=name):
                registry.update(seed)
                before = registry.load()
                with self.assertRaisesRegex(start.StartError, "controller pane|already tracks"):
                    self.adopt(name="w3:p1")
                self.assertEqual(registry.load(), before)
                self.assertNotIn("rename", [args[1] for args, _ in self.ops.calls])
                registry.update(lambda doc: (doc["tab_bindings"].pop("w3:t1", None), doc["workers"].pop("other", None)))

    def test_repoint_refuses_during_cleanup_and_outside_the_workers_tree(self):
        self.adopt()
        self.resume_in_new_pane()
        self.update_worker(state="cleaning")
        with self.assertRaisesRegex(start.StartError, "cleanup is closing"):
            self.adopt(name="w3:p1")
        self.update_worker(state="awaiting_merge")
        self.ops.agent["cwd"] = str(self.ops.repo)  # resumed from the primary checkout, not its tree
        with self.assertRaisesRegex(start.StartError, "outside the worker's worktree"):
            self.adopt(name="w3:p1")
        self.assertEqual(self.worker()["pane_id"], "w2:p1")
        self.assertNotIn("rename", [args[1] for args, _ in self.ops.calls])

    def test_repoint_refuses_a_separate_worktree_nested_in_the_workers_tree(self):
        # Codex delta review 2026-11-18: is_relative_to accepted a registered tree inside the recorded one.
        self.adopt()
        nested = self.ops.tree / "nested-tree"
        nested.mkdir()
        self.ops.listed.append(nested)
        self.resume_in_new_pane()
        self.ops.agent["cwd"] = str(nested / "src")
        with self.assertRaisesRegex(start.StartError, "outside the worker's worktree"):
            self.adopt(name="w3:p1")
        self.ops.agent["cwd"] = str(self.ops.tree / "src")  # a plain subfolder of the recorded tree
        self.assertEqual(self.adopt(name="w3:p1")["pane_id"], "w3:p1")

    def test_repoint_never_renames_a_pane_another_worker_adopted_meanwhile(self):
        # Codex delta review 2026-11-18: the rename ran before the locked ownership check.
        original = self.adopt()
        self.resume_in_new_pane()
        real_herdr = self.ops.herdr

        def adopt_meanwhile(*args, **kwargs):
            if args[:3] == ("agent", "get", "research"):  # the old-agent check, between the two checks
                registry.update(lambda doc: doc["workers"].update({"other": {
                    "worker_id": "other", "adhoc": True, "issue": None, "state": "awaiting_merge",
                    "lane": "research-lane", "pane_id": "w3:p1"}}))
            return real_herdr(*args, **kwargs)

        self.ops.herdr = adopt_meanwhile
        with self.assertRaisesRegex(start.StartError, "already tracks"):
            self.adopt(name="w3:p1")
        self.assertNotIn("rename", [args[1] for args, _ in self.ops.calls])
        self.assertEqual(registry.load()["workers"][original["worker_id"]]["pane_id"], "w2:p1")

    def test_repoint_rotates_the_token_so_stale_claims_and_polls_do_not_apply(self):
        # Codex review 2026-11-18: an unchanged state kept its token, so a cleanup claim or a watcher
        # lookup read from the old pane could still act on the moved worker.
        self.adopt()
        stale = self.worker()
        self.resume_in_new_pane()
        self.adopt(name="w3:p1")
        self.assertNotEqual(self.worker()["state_token"], stale["state_token"])
        self.assertIsNone(herdr_coord._claim_for_cleanup(stale, lane="research-lane", abandon=True))
        self.ops.agent_missing = True
        stale_running = {**stale, "state": "running"}
        self.update_worker(state="running")
        watch._poll_worker(stale_running, self.ops, 400)
        self.assertEqual(self.worker()["state"], "running")
        self.assertNotIn("agent_get_failures", self.worker())

    def track_in_other_registry(self, repo):
        """Register session-1 in `repo`'s own registry, as that repository's coordinator would."""
        here = os.environ["HERDR_COORD_HOME"]
        os.environ["HERDR_COORD_HOME"] = str(repo_root.state_root(repo))
        try:
            registry.create_lane("research-lane")
            registry.update(lambda doc: doc["workers"].update({f"{repo}@research": {
                "worker_id": f"{repo}@research", "adhoc": True, "issue": None, "repo_path": str(repo),
                "agent_name": "research", "pane_id": "w2:p1", "session_id": "session-1",
                "state": "running", "lane": "research-lane"}}))
        finally:
            os.environ["HERDR_COORD_HOME"] = here

    def test_adopt_refuses_a_session_another_repositorys_registry_tracks(self):
        # Live 2026-11-18: `adopt w1G:p1 --cross-repo` from example-repo registered a session the dotfiles
        # registry already tracked, so two watchers followed one session.
        other = self.root / "dotfiles"
        other.mkdir()
        self.track_in_other_registry(other)
        home = os.environ["HERDR_COORD_HOME"]
        before = registry.load()
        self.resume_in_new_pane(name="research")
        with self.assertRaisesRegex(start.StartError, "another registry") as refused:
            self.adopt(name="w3:p1", cross_repo=True)
        message = str(refused.exception)
        self.assertIn(f"`adopt w3:p1 --repo {shlex.quote(str(other))}` from lane research-lane", message)
        self.assertIn(f"`forget research --repo {shlex.quote(str(other))}` from lane research-lane", message)
        self.assertEqual(registry.load(), before)
        self.assertEqual(os.environ["HERDR_COORD_HOME"], home)  # this command's own registry again
        self.assertNotIn("rename", [args[1] for args, _ in self.ops.calls])

    def test_adopt_refuses_a_resumed_session_this_registry_tracks_too(self):
        self.adopt()
        other = self.root / "dotfiles"
        other.mkdir()
        self.track_in_other_registry(other)
        self.resume_in_new_pane(name="research")
        before = registry.load()
        with self.assertRaisesRegex(start.StartError, "another registry") as refused:
            self.adopt(name="w3:p1")
        self.assertIn("This registry tracks it too, as research", str(refused.exception))
        self.assertIn("`forget research` here from lane research-lane", str(refused.exception))
        self.assertNotIn("adopt w3:p1", str(refused.exception))  # it would be refused there as well
        self.assertEqual(registry.load(), before)

    def test_the_refusal_names_only_what_works_for_the_entry(self):
        agent = {"pane_id": "w3:p1"}
        adhoc = {"agent_name": "research", "lane": "l", "adhoc": True}
        issue = start._elsewhere_refusal(agent, None, "/state", {**adhoc, "adhoc": False}, "/repo")
        self.assertIn("issue worker there", issue)
        self.assertNotIn("forget", issue)
        spaced = start._elsewhere_refusal(agent, None, "/state", adhoc, "/my repo")
        self.assertIn("`forget research --repo '/my repo'`", spaced)
        unknown = start._elsewhere_refusal(agent, None, "/state", adhoc, None)
        self.assertNotIn("--repo", unknown)
        self.assertIn("HERDR_COORD_HOME set to /state", unknown)

    def test_forget_refuses_while_a_send_is_in_progress(self):
        self.adopt()
        worker = self.worker()
        action = {"id": "a1", "worker_id": worker["worker_id"], "kind": "relay", "text": "hi", "status": "delivery_unknown"}
        registry.update(lambda doc: (doc["actions"].update({"a1": dict(action)}),
                                     doc["workers"][worker["worker_id"]].update(pending_action_id="a1")))
        before = registry.load()
        with self.assertRaisesRegex(actions.ActionError, "still in progress"):
            actions.forget("research", lane="research-lane")
        self.assertEqual(registry.load(), before)
        # A send that ended unconfirmed no longer runs, so it does not hold the worker.
        registry.update(lambda doc: doc["actions"]["a1"].update(reason="Send returned"))
        self.assertEqual(actions.forget("research", lane="research-lane")["state"], "forgotten")

    def test_a_send_that_returns_after_forget_does_not_track_the_worker_again(self):
        # Every order in which forget can land around the send's last step and its confirmation.
        for confirmed_first in (True, False):
            with self.subTest(confirmed_first=confirmed_first):
                self.adopt()
                worker_id = self.worker()["worker_id"]
                real, landed = actions._step, []

                def step(action_id, ops, *args):
                    result = real(action_id, ops, *args)
                    if not landed:
                        landed.append(True)
                        if confirmed_first:  # the watcher's reconcile ran before the sender returned
                            registry.update(lambda doc: (doc["actions"][action_id].update(status="delivered"),
                                                         doc["workers"][worker_id].pop("pending_action_id", None)))
                            actions.forget("research", lane="research-lane")
                        else:
                            with self.assertRaisesRegex(actions.ActionError, "still in progress"):
                                actions.forget("research", lane="research-lane")
                    return result

                with mock.patch.object(actions, "_step", step):
                    actions._send(self.worker(), "relay", "hello", ops=self.ops, lane="research-lane")
                self.assertTrue(landed)
                worker = registry.load()["workers"][worker_id]
                self.assertEqual(worker["state"], "cleaned" if confirmed_first else "running")
                if confirmed_first:
                    kinds = [event["kind"] for event in registry.read_events(0, lane="research-lane")]
                    self.assertEqual(kinds[-1], "worker_forgotten")

    def test_forget_untracks_without_touching_the_session(self):
        self.adopt()
        self.ops.calls.clear()
        result = actions.forget("research", lane="research-lane")
        self.assertEqual(result["state"], "forgotten")
        worker = self.worker()
        self.assertEqual((worker["state"], worker["forgotten"]), ("cleaned", True))
        self.assertFalse(self.ops.calls)  # no herdr, git, or sweep call: nothing closed or marked
        (event,) = [event for event in registry.read_events(0, lane="research-lane")
                    if event["kind"] == "worker_forgotten"]
        self.assertFalse(registry.event_actionable(event))
        self.assertEqual(self.adopt()["state"], "awaiting_merge")  # the session can be adopted again

    def test_forget_refuses_other_lanes_issue_workers_cleaning_and_cleaned(self):
        self.adopt()
        registry.create_lane("other-lane")
        with self.assertRaisesRegex(actions.ActionError, "owned by lane research-lane"):
            actions.forget("research", lane="other-lane")
        self.update_worker(state="cleaning")
        with self.assertRaisesRegex(actions.ActionError, "cleanup is closing"):
            actions.forget("research", lane="research-lane")
        self.update_worker(state="cleaned")
        with self.assertRaisesRegex(actions.ActionError, "already cleaned"):
            actions.forget("research", lane="research-lane")
        registry.update(lambda doc: doc["workers"].update({"issue": {
            "worker_id": "issue", "issue": 7, "agent_name": "issue-7", "state": "running", "lane": "research-lane"}}))
        with self.assertRaisesRegex(actions.ActionError, "adopted sessions"):
            actions.forget("issue-7", lane="research-lane")

    def test_cli_forget(self):
        self.adopt()
        with mock.patch.object(lanes, "resolve_context", return_value=self.context), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(herdr_coord.main(["forget", "research", "--repo", str(self.ops.repo)]), 0)
        self.assertEqual(json.loads(output.getvalue())["state"], "forgotten")

    def test_unnamed_untracked_agent_is_refused_with_the_rename_hint(self):
        self.resume_in_new_pane()
        with self.assertRaisesRegex(start.StartError, "herdr agent rename w3:p1"):
            self.adopt(name="w3:p1")
        self.assertFalse(registry.load()["workers"])

    def test_cross_repo_session_needs_the_flag_and_records_its_own_repository(self):
        other = self.root / "dotfiles"
        other_tree = self.root / "dotfiles-wt-fixes"
        for path in (other, other_tree):
            path.mkdir()
        self.ops.worktrees[str(other)] = [other, other_tree]
        self.ops.agent["cwd"] = str(other_tree)
        with self.assertRaisesRegex(start.StartError, "--cross-repo"):
            self.adopt()
        self.assertFalse(registry.load()["workers"])
        with mock.patch.object(start.repo_root, "resolve_repo", return_value=other) as resolve:
            worker = self.adopt(cross_repo=True)
        resolve.assert_called_once_with(str(other_tree))
        self.assertEqual((worker["repo_path"], worker["worktree_path"], worker["lane"]),
                         (str(other), str(other_tree), "research-lane"))
        self.assertTrue(worker["worker_id"].startswith(os.path.normcase(str(other)) + "@"))

    def test_cli_passes_cross_repo(self):
        with mock.patch.object(start, "adopt", return_value={"state": "awaiting_merge"}) as adopt, \
                mock.patch("sys.stdout", new_callable=io.StringIO):
            herdr_coord.main(["adopt", "w3:p1", "--cross-repo", "--repo", str(self.ops.repo)])
        self.assertTrue(adopt.call_args.kwargs["cross_repo"])

    def start_adhoc(self, label="Cleanup audit", **kwargs):
        return start.start_adhoc(self.ops.repo, label, lane="research-lane", tag="C2 - workflow",
                                 caller_pane_id="w17:p1", ops=self.ops, **kwargs)

    def test_start_adhoc_nests_a_tab_in_the_coordinators_workspace_and_adopts_it(self):
        # Live 2026-11-18: worktree workspaces group by repository, never under the coordinator's
        # workspace; a tab in that workspace is how a coordinator keeps only its own sessions there.
        worker = self.start_adhoc()
        tree = Path(f"{self.ops.repo}-wt-c2-cleanup-audit")
        calls = [args for args, _ in self.ops.calls]
        self.assertIn(("worktree", "add", "-b", "c2/cleanup-audit", str(tree)), calls)
        self.assertIn(("tab", "create", "--workspace", "w17", "--cwd", str(tree), "--label", "C2-A Cleanup audit",
                       "--no-focus"), calls)
        self.assertFalse([args for args in calls if args[:2] in {("worktree", "create"), ("worktree", "open")}])
        (agent_start,) = [args for args in calls if args[:2] == ("agent", "start")]
        self.assertEqual(agent_start[2:7], ("c2-cleanup-audit", "--kind", "claude", "--pane", "w17:p2"))
        self.assertIn("--append-system-prompt", agent_start)
        expected = {"agent_name": "c2-cleanup-audit", "pane_id": "w17:p2", "workspace_id": "w17", "tab_id": "w17:t2",
                    "lane": "research-lane", "label_tag": "C2",
                    "title": "Cleanup audit", "worktree_path": str(tree), "transcript_path": None,
                    "state": "awaiting_merge", "adhoc": True}
        self.assertEqual({key: worker[key] for key in expected}, expected)
        self.assertFalse(self.ops.sends)

    def test_start_adhoc_waits_for_a_busy_pane_and_reuses_its_worktree_on_retry(self):
        self.ops.start_failures = ["agent_pane_busy", "agent_start_failed"]
        with self.assertRaisesRegex(start.StartError, "worktree .* kept, tab closed"):
            self.start_adhoc()
        self.assertIn(("tab", "close", "w17:t2"), [args for args, _ in self.ops.calls])
        self.assertFalse(registry.load()["workers"])
        worker = self.start_adhoc()  # the tree from the failed try is registered: no second add
        self.assertEqual(len([args for args, _ in self.ops.calls if args[:2] == ("worktree", "add")]), 1)
        self.assertEqual(worker["pane_id"], "w17:p2")

    def test_start_adhoc_on_the_trust_dialog_reads_the_screen_then_closes_the_tab(self):
        # Live 2026-12-01 (understood repo): the tab closed on agent_not_ready, hiding the dialog.
        self.ops.start_failures = ["agent_not_ready"]
        self.ops.pane_screen = TRUST_DIALOG_SCREEN
        with self.assertRaisesRegex(start.StartError, r'agent start failed \(agent_not_ready: .*choose '
                                    r'"Yes, I trust this folder".*\); worktree .* kept, tab closed') as caught:
            self.start_adhoc()
        self.assertIn(f"open Claude once in {Path(self.ops.repo).resolve()} ", str(caught.exception))
        calls = [args[:2] for args, _ in self.ops.calls]
        self.assertLess(calls.index(("pane", "read")), calls.index(("tab", "close")))
        self.assertNotIn(("pane", "send-keys"), calls)

    def test_start_adhoc_other_not_ready_keeps_the_generic_reason_with_the_screen_tail(self):
        self.ops.start_failures = ["agent_not_ready"]
        self.ops.pane_screen = "Loading\nStill loading\n"
        with self.assertRaisesRegex(start.StartError, r"\(agent_not_ready: agent_not_ready; "
                                    r"screen: Loading \| Still loading\); worktree .* kept, tab closed"):
            self.start_adhoc()

    def test_start_adhoc_refuses_an_unregistered_path_and_runs_only_in_herdr(self):
        Path(f"{self.ops.repo}-wt-c2-cleanup-audit").mkdir()
        with self.assertRaisesRegex(start.StartError, "is not a worktree"):
            self.start_adhoc()
        with self.assertRaisesRegex(start.StartError, "inside a herdr pane"):
            start.start_adhoc(self.ops.repo, "x", lane="research-lane", ops=self.ops)
        self.assertFalse([args for args, _ in self.ops.calls if args[:2] in {("worktree", "add"), ("tab", "create")}])

    def test_start_adhoc_refuses_a_lane_tag_or_long_label_before_creating_anything(self):
        # Live 2026-12-05: C9's label put a second tag and a sentence in the tab ("C9-D C9-G website ...").
        refused = (("C9-G website acquisition reliability (#3483 follow-up): retry the 22 rate-limited pages, "
                    "then /ce-brainstorm reliable website fetching", "starts with a lane tag"),
                   ("C9-G reliable fetch", "starts with a lane tag"),
                   ("c12- fetch", "starts with a lane tag"),
                   ("x" * 41, "41 characters, over 40"))
        for label, reason in refused:
            with self.subTest(label=label), self.assertRaisesRegex(start.StartError, f"{reason}.*2-4 word title"):
                self.start_adhoc(label)
        self.assertFalse(self.ops.calls)
        self.assertFalse(registry.load()["workers"])
        self.assertEqual(self.start_adhoc("website fetch reliability")["title"], "website fetch reliability")
        for label in ("x" * 40, "c3po integration"):  # the limit itself, and a word that only starts like a tag
            with self.subTest(label=label):
                start._check_adhoc_label(label)

    def test_cli_start_adhoc_refusal_exits_1(self):
        with mock.patch.object(lanes, "resolve_context", return_value=self.context), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(herdr_coord.main(["start-adhoc", "C9-G reliable fetch", "--repo", str(self.ops.repo)]), 1)
        result = json.loads(output.getvalue())
        self.assertEqual(result["state"], "refused")
        self.assertIn("starts with a lane tag", result["detail"])

    def test_cleanup_of_a_nested_worker_closes_only_its_pane(self):
        # w17 is the coordinator's workspace (the fake knows no worktree for it): never close it or a tab.
        self.start_adhoc()
        result = herdr_coord._cleanup("c2-cleanup-audit", lane="research-lane", ops=self.ops)
        self.assertTrue(result["results"][0]["cleaned"])
        calls = [args for args, _ in self.ops.calls]
        self.assertIn(("pane", "close", "w17:p2"), calls)
        self.assertFalse([args for args in calls if args[:2] in {("workspace", "close"), ("tab", "close")}])

    def test_cleanup_closes_a_workspace_only_when_herdr_says_it_is_the_workers_own_tree(self):
        # Decided at cleanup time from herdr, not recorded at adoption (two reviews, 2026-11-18).
        cases = (({"w2": self.ops.tree}, ("workspace", "close", "w2")),   # its own linked worktree
                 ({"w2": self.ops.repo}, ("pane", "close", "w2:p1")),      # a primary checkout workspace
                 ({}, ("pane", "close", "w2:p1")))                         # a workspace with no worktree
        for workspaces, expected in cases:
            with self.subTest(expected=expected):
                registry.update(lambda doc: doc["workers"].clear())
                self.ops.agent["name"] = "research"
                self.ops.workspaces = workspaces
                self.adopt()
                self.ops.calls.clear()
                result = herdr_coord._cleanup("research", lane="research-lane", ops=self.ops)
                self.assertTrue(result["results"][0]["cleaned"])
                closes = [args for args, _ in self.ops.calls if args[1:2] == ("close",)]
                self.assertEqual(closes, [expected])

    def test_start_adhoc_names_agent_branch_and_tree_from_one_shortened_slug(self):
        worker = self.start_adhoc("Investigate the scheduler retry path")  # longer than the slug room
        slug = worker["agent_name"].removeprefix("c2-")
        self.assertLessEqual(len(worker["agent_name"]), 32)
        self.assertEqual(worker["worktree_path"], f"{self.ops.repo}-wt-c2-{slug}")
        self.assertIn(("worktree", "add", "-b", f"c2/{slug}", worker["worktree_path"]),
                      [args for args, _ in self.ops.calls])

    def test_adhoc_name_decision_table(self):
        # Codex delta review 2026-11-18: truncation let two labels share one tree, and a long lane
        # tag pushed the agent name past herdr's 32 characters.
        long_a = "investigate the scheduler retry path in depth alpha"
        long_b = "investigate the scheduler retry path in depth beta"
        rows = (
            # (tag, label) -> expected name, or None to check only the invariants
            (("C2", "Cleanup audit"), "c2-cleanup-audit"),
            (("product-architecture-investigation", "a"), "product-arch-a"),
            (("C2", long_a), None),
            (("product-architecture-investigation", long_b), None),
        )
        for (tag, label), expected in rows:
            with self.subTest(tag=tag, label=label):
                name, slug, prefix = start._adhoc_name(tag, label)
                self.assertLessEqual(len(name), start.AGENT_NAME_MAX)
                self.assertEqual(name, f"{prefix}-{slug}")
                self.assertEqual(start._adhoc_name(tag, label), (name, slug, prefix))  # retries reuse
                if expected is not None:
                    self.assertEqual(name, expected)
        self.assertNotEqual(start._adhoc_name("C2", long_a)[1], start._adhoc_name("C2", long_b)[1])

    def test_cli_start_adhoc_passes_lane_tag_and_contact(self):
        registry.update(lambda doc: doc["tab_bindings"]["w1:t1"].update(contact="c2-workflow"))
        context = {**self.context, "tab_label": "C2 - workflow"}
        with mock.patch.object(lanes, "resolve_context", return_value=context), \
                mock.patch.object(start, "start_adhoc", return_value={"state": "awaiting_merge"}) as started, \
                mock.patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(herdr_coord.main(["start-adhoc", "Cleanup audit", "--base", "main",
                                               "--repo", str(self.ops.repo)]), 0)
        self.assertEqual(started.call_args.args[1], "Cleanup audit")
        self.assertEqual({key: started.call_args.kwargs[key] for key in ("lane", "tag", "contact", "base", "branch")},
                         {"lane": "research-lane", "tag": "C2 - workflow", "contact": "c2-workflow",
                          "base": "main", "branch": None})

    def test_cli_resolves_repo_lane_and_label(self):
        context = {"lane": "research-lane", "tab_label": "C3 - coordinator", "pane_id": "controller"}
        with mock.patch.object(lanes, "resolve_context", return_value=context) as resolve, \
                mock.patch("sys.stdout", new_callable=io.StringIO) as output:
            result = herdr_coord.main(["adopt", "research", "--label", "Research", "--repo", str(self.ops.repo)])
        self.assertEqual(result, 0)
        resolve.assert_called_once_with(str(self.ops.repo), legacy=False)
        worker = json.loads(output.getvalue())
        self.assertEqual((worker["title"], worker["lane"], worker["label_tag"]), ("Research", "research-lane", "C3"))

    def test_cli_reports_watcher_failure_after_successful_adoption(self):
        with mock.patch.object(herdr_coord, "_ensure_watcher", side_effect=TimeoutError("not ready")), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as output:
            result = herdr_coord.main(["adopt", "research", "--repo", str(self.ops.repo)])
        self.assertEqual(result, 1)
        self.assertTrue(self.worker()["adhoc"])
        self.assertEqual(json.loads(output.getvalue())["watcher"]["state"], "launch_failed")

    def test_old_turns_are_not_replayed_even_after_watcher_restart(self):
        self.adopt()
        for now in (100, 101):
            self.assertFalse(self.poll(now))
            watch._TRANSCRIPTS.clear()
        self.assertEqual(self.worker()["state"], "awaiting_merge")
        self.assertEqual(actions.records_for(self.worker(), self.ops), [])
        self.assertFalse(self.ops.sends)

    def test_typed_question_routes_to_owner_with_typed_turn_and_follow_wakes(self):
        self.adopt()
        self.ops.write("session-1", [PROMPT, TOOL], append=True)
        self.poll()
        self.assertEqual(self.worker()["state"], "running")
        self.assertTrue(self.worker()["typed_turn"])
        self.ops.agent["agent_status"] = "blocked"
        self.ops.write("session-1", [RESULT], append=True)
        events = self.poll(101)
        (event,) = [event for event in events if event["kind"] == "worker_state"]
        self.assertEqual(event["payload"]["state"], "question")
        self.assertTrue(event["payload"]["typed_turn"])
        self.assertEqual(event["lanes"], ["research-lane"])
        self.assertEqual(registry.read_events(0, lane="main"), [])
        with mock.patch.object(watch, "watcher_alive", return_value=True), \
                mock.patch.object(watch, "watcher_slow", return_value=False), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(watch.follow(wake=True, lane="research-lane", context=self.context), 0)
        lines = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual([line["kind"] for line in lines], ["worker_state"])
        self.assertEqual(lines[0]["payload"]["state"], "question")
        self.assertFalse(self.ops.sends)

    def test_adoption_alone_never_wakes_follow(self):
        self.adopt()
        with mock.patch.object(watch, "watcher_alive", return_value=True), \
                mock.patch.object(watch, "watcher_slow", return_value=False), \
                mock.patch.object(watch.time, "sleep", side_effect=KeyboardInterrupt), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(watch.follow(wake=True, lane="research-lane", context=self.context), 0)
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(registry.load()["lanes"]["research-lane"]["ack_seq"], 1)

    def test_done_is_ended_without_proof_and_later_typed_turn_is_marked_again(self):
        self.adopt()
        self.ops.verdict["state"] = "done"
        self.ops.write("session-1", [PROMPT, END], append=True)
        self.poll()
        events = self.poll(101)
        (event,) = [event for event in events if event["kind"] == "worker_state"]
        self.assertEqual(event["payload"]["state"], "ended_without_proof")
        self.assertTrue(event["payload"]["typed_turn"])
        self.assertFalse(self.ops.verify_calls)
        watch._TRANSCRIPTS.clear()
        self.assertFalse(self.poll(102))
        self.ops.write("session-1", [PROMPT, TOOL], append=True)
        self.poll(103)
        self.assertEqual(self.worker()["state"], "running")
        self.assertTrue(self.worker()["typed_turn"])

    def test_verify_done_and_named_pr_do_not_use_external_proof_for_adhoc(self):
        worker = self.adopt()
        worker["entry_command"] = "ce-work"
        result = finish.verify_done(worker, ops=object(), config={}, now=100, records=[END])
        self.assertEqual(result["state"], "ended_without_proof")
        self.assertIn("--abandon", finish.named_pr_merged(worker, 42, object())[1])

    def test_stalls_and_quota_resets_never_send_automatic_prompts(self):
        self.ops.agent["agent_status"] = "working"
        self.adopt()
        self.ops.agent["agent_status"] = "idle"
        self.ops.write("session-1", [PROMPT], append=True)
        self.poll(100)
        self.update_worker(last_growth_at=0)
        with mock.patch.object(actions, "nudge") as nudge, mock.patch.object(actions, "resume") as resume:
            self.poll(1300)
            self.assertEqual(self.worker()["state"], "stalled")
            self.poll(1301)
            quota = copy.deepcopy(QUOTA)
            quota["quotaLimits"]["resetsAt"] = 1
            self.ops.write("session-1", [PROMPT, quota], append=True)
            self.poll(1400)
            self.assertEqual(self.worker()["state"], "quota_wait")
            self.poll(1401)
        nudge.assert_not_called()
        resume.assert_not_called()
        self.assertFalse(self.ops.sends)

    def test_background_work_keeps_existing_waiting_classification(self):
        self.adopt()
        self.ops.write("session-1", [PROMPT, TOOL], append=True)
        self.poll()
        self.ops.write("session-1", [RESULT, *background_pair("Bash"), END], append=True)
        self.poll(101)
        self.assertEqual(self.worker()["state"], "waiting_background")
        self.assertFalse(self.ops.sends)

    def test_explicit_relay_works_even_when_issue_capacity_is_full(self):
        self.adopt()
        registry.update(lambda doc: doc["config"].update(cap=0))
        result = actions.relay("research", "Continue the research", state_token=self.worker()["state_token"],
                               ops=self.ops, lane="research-lane")
        self.assertEqual(result["status"], "delivered")
        self.assertEqual(self.worker()["state"], "running")
        self.assertEqual(self.ops.sends, [("agent", "prompt", "research", "Continue the research")])

    def test_slots_count_active_adhoc_while_restart_admission_and_queue_remain_issue_only(self):
        worker = self.adopt()
        # Settled/idle ad-hoc workers hold no slot; active ones count toward the shared cap.
        self.assertEqual(start._slots(registry.load()), 0)
        for state in (*start.SLOT_STATES, "cleaning"):
            with self.subTest(state=state):
                self.update_worker(state=state, cleanup_from={"state": "running"})
                self.assertEqual(start._slots(registry.load()), 1)
        self.update_worker(state="ended_without_proof")
        self.assertEqual(start._slots(registry.load()), 0)
        self.update_worker(state="start_interrupted")
        before = registry.load()
        with self.assertRaisesRegex(ValueError, "found 0"):
            start.restart("research", lane="research-lane", ops=self.ops)
        self.assertEqual(registry.load(), before)
        with self.assertRaisesRegex(start.StartError, "issue worker"):
            start._admit(worker)
        registry.update(lambda doc: doc["queue"].append({**worker, "state": "queued"}))
        self.assertIsNone(start.start_next_queued(ops=self.ops))
        issue = {"worker_id": "issue-1", "issue": 1, "state": "queued", "lane": "main"}
        registry.update(lambda doc: doc["queue"].append(issue))
        with mock.patch.object(start, "_run_worker", return_value=issue) as run:
            self.assertEqual(start.start_next_queued(ops=self.ops), issue)
        self.assertEqual(run.call_args.args[0]["worker_id"], "issue-1")
        self.assertEqual(len(registry.load()["queue"]), 1)
        self.assertFalse(self.ops.sends)

    def test_status_prints_name_adhoc_title_state_and_lane(self):
        self.adopt()
        with mock.patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(herdr_coord.main(["status"]), 0)
        line = next(line for line in output.getvalue().splitlines() if line.startswith("adhoc\t"))
        for value in ("research", "Automation ideation brief", "idle", "lane=research-lane"):
            self.assertIn(value, line)
        self.assertNotIn("#None", line)

    def test_abandon_finishes_idle_worker_and_retains_linked_tree(self):
        self.adopt()
        result = herdr_coord._cleanup("research", lane="research-lane", ops=self.ops)
        self.assertTrue(result["results"][0]["cleaned"])
        self.assertEqual(self.worker()["state"], "cleaned")
        self.assertTrue(self.worker()["abandoned"])
        calls = [args for args, _ in self.ops.calls]
        self.assertIn(("workspace", "close", "w2"), calls)
        self.assertNotIn(("worktree", "remove", str(self.ops.tree)), calls)
        self.assertNotIn(("worktree", "remove", "--workspace", "w2"), calls)

    def test_adopt_and_cleanup_ignore_cleaned_issue_worker_with_same_agent_name(self):
        registry.update(lambda doc: doc["workers"].update({"old-issue": {
            "worker_id": "old-issue", "issue": 42, "agent_name": "research", "pane_id": "w2:p1",
            "session_id": "session-1", "state": "cleaned", "lane": "main"}}))
        worker = self.adopt()
        relay = actions.relay("research", "Continue research", state_token=worker["state_token"],
                              lane="research-lane", ops=self.ops)
        self.assertEqual(relay["status"], "delivered")
        result = herdr_coord._cleanup("research", lane="research-lane", ops=self.ops)
        self.assertTrue(result["results"][0]["cleaned"])
        self.assertEqual(registry.load()["workers"]["old-issue"]["state"], "cleaned")
        self.assertEqual(self.worker()["session_id"], "session-1")
        self.assertEqual(registry.load()["workers"][worker["worker_id"]]["state"], "cleaned")

    def test_unreadable_linked_registration_retains_worktree(self):
        self.adopt()
        original = self.ops.git

        def git(*args, **kwargs):
            if args == ("worktree", "list", "--porcelain"):
                return failure("cannot list worktrees")
            return original(*args, **kwargs)

        with mock.patch.object(self.ops, "git", side_effect=git):
            result = herdr_coord._cleanup("research", lane="research-lane", ops=self.ops)
        self.assertTrue(result["results"][0]["cleaned"])
        self.assertIn("worktree left for the nightly sweep", result["results"][0]["reason"])
        self.assertFalse(any(args[:2] == ("worktree", "remove") for args, _ in self.ops.calls))

    def test_abandon_leaves_primary_subdirectories_and_unregistered_tree(self):
        for path in (self.ops.repo, self.ops.tree / "src", self.root / "unregistered"):
            with self.subTest(path=path):
                self.ops.agent["cwd"] = str(self.ops.repo)
                self.adopt()
                self.update_worker(worktree_path=str(path))
                self.ops.calls.clear()
                result = herdr_coord._cleanup("research", lane="research-lane", ops=self.ops)
                self.assertTrue(result["results"][0]["cleaned"])
                self.assertIn("worktree left for the nightly sweep", result["results"][0]["reason"])
                self.assertEqual(self.worker()["state"], "cleaned")
                self.assertFalse(any(args[:2] == ("worktree", "remove") for args, _ in self.ops.calls))

    def test_cleanup_refuses_busy_worker_but_finishes_dirty_idle_worker(self):
        self.adopt()
        self.ops.agent["agent_status"] = "working"
        result = herdr_coord._cleanup("research", lane="research-lane", ops=self.ops)
        self.assertFalse(result["results"][0]["cleaned"])
        self.ops.agent["agent_status"] = "idle"
        self.ops.status_output = " M research.md\n"
        result = herdr_coord._cleanup("research", lane="research-lane", ops=self.ops)
        self.assertTrue(result["results"][0]["cleaned"])
        self.assertTrue(any(args[:2] == ("workspace", "close") for args, _ in self.ops.calls))

    def test_abandon_retains_dirty_tree_after_agent_exits(self):
        self.adopt()
        self.ops.agent_missing = True
        self.ops.status_output = " M research.md\n"
        result = herdr_coord._cleanup("research", lane="research-lane", ops=self.ops)
        self.assertTrue(result["results"][0]["cleaned"])
        self.assertFalse(any(args[:2] == ("worktree", "remove") for args, _ in self.ops.calls))

    def test_cleanup_lane_merged_pr_and_bare_sweep_guards(self):
        self.adopt()
        before = registry.load()
        self.ops.calls.clear()
        with self.assertRaisesRegex(ValueError, "lane research-lane"):
            herdr_coord._cleanup("research", lane="main", ops=self.ops)
        with self.assertRaisesRegex(ValueError, "--abandon"):
            herdr_coord._cleanup(merged_pr=("research", "42"), lane="research-lane", ops=self.ops)
        with self.assertRaisesRegex(ValueError, "no worker"):
            herdr_coord._cleanup("None", lane="research-lane", ops=self.ops)
        self.update_worker(abandoned=True)
        self.assertEqual(herdr_coord._cleanup(lane="research-lane", ops=self.ops)["results"], [])
        self.update_worker(abandoned=False)
        self.assertFalse(self.ops.calls)
        # Only our explicit test marks changed, and no cleanup claim was acquired.
        self.assertEqual(registry.load()["workers"], {key: {**value, "abandoned": False}
                                                     for key, value in before["workers"].items()})

    def test_handoff_uses_adhoc_label_and_keeps_issue_none(self):
        self.adopt(tag="C1")
        registry.create_lane("other")
        self.ops.workspace_labels["w2"] = "C1 adhoc Automation ideation brief"
        result = actions.handoff("research", "other", lane="research-lane", ops=self.ops)
        self.assertEqual(result["state"], "handed_off")
        self.assertEqual(result["workspace_label"], "other-A adhoc Automation ideation brief")
        self.assertEqual(self.worker()["lane"], "other")
        self.assertIsNone(self.worker()["issue"])


if __name__ == "__main__":
    unittest.main()
