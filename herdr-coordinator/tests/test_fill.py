from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import io
import json
import os
import tempfile
import unittest
from unittest import mock

import adapters
import fill
import herdr_coord
import lanes
import registry
import start
import watch
from tests import test_start


FIXER_NOTE = "You were started by the fixer lane; follow `docs/runbooks/fixer-lane.md`."
FILL_COMMAND = ["npm", "run", "--silent", "roadmap:start-command", "--", "--ready",
                "--limit={limit}", "--exclude={exclude}"]


class FillTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.path.realpath(tempfile.gettempdir()))
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "primary checkout"
        self.repo.mkdir()
        self.projects = self.root / "projects"
        environment = dict(os.environ, HERDR_COORD_HOME=str(self.root / "state"),
                           HERDR_COORD_REPO=str(self.repo))
        for key in ("HERDR_WORKSPACE_ID", "HERDR_TAB_ID", "HERDR_PANE_ID"):
            environment.pop(key, None)
        self.patch(mock.patch.dict(os.environ, environment, clear=True))
        self.patch(mock.patch.object(start, "PROJECTS_ROOT", self.projects))
        self.ops = test_start.FakeOps(self.projects)
        self.context = {"lane": "fixer", "tab_id": "tab-fixer", "tab_label": "Fixer",
                        "controller": {"agent": "claude", "kind": "id", "value": "session-fixer"}}
        self.ready = []
        self.selection_skips = []
        self.unavailable = None
        self.prs = []
        self.pr_result = None
        self.command_result = None
        self.on_select = None
        self.command_calls = []
        self.pr_calls = []
        self.alive = True
        self.comes_up = True
        self.launches = []
        self.patch(mock.patch.object(lanes, "resolve_context", return_value=self.context))
        self.patch(mock.patch.object(herdr_coord.repo_root, "resolve_repo", return_value=self.repo))
        self.patch(mock.patch.object(fill.shutil, "which", return_value="resolved-npm"))
        self.patch(mock.patch.object(adapters, "gh", side_effect=self.gh))
        self.patch(mock.patch.object(adapters, "run", side_effect=self.run_command))
        self.patch(mock.patch.object(adapters, "git", side_effect=self.ops.git))
        self.patch(mock.patch.object(adapters, "herdr", side_effect=self.ops.herdr))
        self.patch(mock.patch.object(watch, "watcher_alive", side_effect=lambda **kw: self.alive))
        self.patch(mock.patch.object(watch, "launch", side_effect=self.launch))
        registry.update(lambda doc: doc["config"].update(fill_command=FILL_COMMAND))

    def patch(self, patcher):
        result = patcher.start()
        self.addCleanup(patcher.stop)
        return result

    def gh(self, *args, **kwargs):
        if args[:2] == ("pr", "list"):
            self.pr_calls.append((args, kwargs))
            return self.pr_result or test_start.success(self.prs)
        return self.ops.gh(*args, **kwargs)

    def run_command(self, argv, **kwargs):
        self.command_calls.append((argv, kwargs))
        if self.on_select:
            self.on_select()
        data = {"snapshot": None, "ready": self.ready, "skipped": self.selection_skips, "checks": 1}
        if self.unavailable:
            data["readyUnavailableReason"] = self.unavailable
        return self.command_result or adapters.CommandResult(True, 0, json.dumps(data), "", data)

    def launch(self):
        self.launches.append("watcher")
        self.alive = self.comes_up
        return {"state": "launched", "pid": 4242}

    def candidate(self, number, entry="ce-debug", labels=None, body=""):
        self.ops.issue(number, [] if labels is None else labels, body)
        item = {"issue": number, "startCommand": entry, "horizon": "Now", "sortKey": number,
                "shape": {"acceptanceCriteria": number % 2 == 0, "verifyLine": True}}
        self.ready.append(item)
        return item

    def seed(self, number, lane="fixer", state="running", queued=False, **extra):
        worker_id = f"{os.path.normcase(str(self.repo))}#{number}"
        worker = {"worker_id": worker_id, "issue": number, "lane": lane,
                  "repo_path": str(self.repo), "state": state, **extra}
        def change(doc):
            if queued:
                doc["queue"].append(worker)
            else:
                doc["workers"][worker_id] = worker
        registry.update(change)
        return worker

    def cli(self, *args):
        with mock.patch("sys.stdout", new_callable=io.StringIO) as output:
            code = herdr_coord.main(["fill", *args])
        lines = output.getvalue().splitlines()
        self.assertEqual(len(lines), 1, output.getvalue())
        return code, json.loads(lines[0])

    def test_first_fill_starts_top_three_with_shape_flags_and_no_queue(self):
        for number in range(1, 6):
            self.candidate(number)
        code, receipt = self.cli()
        self.assertEqual((code, receipt["state"]), (0, "filled"))
        self.assertEqual(receipt["started"], [
            {"issue": item["issue"], "entry": item["startCommand"], "horizon": item["horizon"],
             "shape": item["shape"], "state": "running"} for item in self.ready[:3]])
        self.assertEqual(registry.load()["queue"], [])
        argv, options = self.command_calls[0]
        self.assertEqual(argv, ["resolved-npm", *FILL_COMMAND[1:-2], "--limit=3", "--exclude="])
        self.assertEqual(options, {"cwd": str(self.repo), "timeout": 900})

    def test_other_lanes_reduce_repository_capacity(self):
        registry.update(lambda doc: doc["config"].update(cap=4, fill_lane_cap=3))
        self.seed(10, lane="other")
        self.seed(11, lane="main")
        for number in range(1, 4):
            self.candidate(number)
        _, receipt = self.cli()
        self.assertIn("--limit=2", self.command_calls[0][0])
        self.assertIn("--exclude=10,11", self.command_calls[0][0])
        self.assertEqual([item["issue"] for item in receipt["started"]], [1, 2])

    def test_two_running_fixers_are_excluded_and_only_one_starts(self):
        self.seed(10)
        self.seed(11)
        self.candidate(12)
        _, receipt = self.cli()
        self.assertIn("--exclude=10,11", self.command_calls[0][0])
        self.assertIn("--limit=1", self.command_calls[0][0])
        self.assertEqual([item["issue"] for item in receipt["started"]], [12])

    def test_four_open_fixer_prs_brake_including_unseen_computer(self):
        self.seed(1, state="done")
        self.prs = [{"number": n, "headRefName": f"issue/{n}-fixer"} for n in range(1, 5)]
        code, receipt = self.cli()
        self.assertEqual((code, receipt), (0, {"state": "braked", "waiting": self.prs}))
        self.assertEqual(self.command_calls, [])
        self.assertEqual(self.ops.worktrees, [])
        self.assertEqual(self.pr_calls, [(("pr", "list", "--state", "open", "--json",
                                          "number,headRefName", "--limit", "200"),
                                         {"cwd": str(self.repo), "timeout": start.COMMAND_TIMEOUT})])

    def test_three_open_and_one_merged_done_worker_do_not_brake(self):
        self.seed(90, state="done", pr=99)
        self.prs = [{"number": n, "headRefName": f"issue/{n}-fixer"} for n in range(1, 4)]
        self.candidate(12)
        self.assertEqual(self.cli()[1]["state"], "filled")

    def test_other_branch_names_do_not_count_toward_brake(self):
        self.prs = [{"number": n, "headRefName": branch} for n, branch in enumerate(
            ("issue/1", "issue/2", "other", "issue/3-fixer-extra", "prefix/issue/4-fixer"), 1)]
        self.candidate(12)
        self.assertEqual(self.cli()[1]["state"], "filled")

    def test_pr_failure_truncation_and_bad_data_fail_closed(self):
        cases = [test_start.failure("denied"),
                 test_start.success([{"number": n, "headRefName": "other"} for n in range(200)]),
                 test_start.success({"unexpected": []}), test_start.success([{}])]
        for result in cases:
            with self.subTest(result=result):
                self.pr_result = result
                code, receipt = self.cli()
                self.assertEqual((code, receipt["state"]), (0, "braked"))
                self.assertTrue(receipt["detail"])
                self.assertEqual(self.command_calls, [])
                self.assertEqual(self.ops.worktrees, [])

    def test_fill_branch_and_note_differ_from_ordinary_start(self):
        self.candidate(12)
        self.cli()
        self.ops.issue(13)
        ordinary = start.start_issues(self.repo, [13], ops=self.ops)[0]
        worker = next(w for w in registry.load()["workers"].values() if w["issue"] == 12)
        self.assertEqual(worker["branch"], "issue/12-fixer")
        self.assertTrue(worker["fill"])
        self.assertEqual(ordinary["branch"], "issue/13")
        branches = [args[3] for kind, args, _ in self.ops.calls
                    if kind == "git" and args[:2] == ("worktree", "add")]
        self.assertEqual(branches, ["issue/12-fixer", "issue/13"])
        notes = [args[-1] for kind, args, _ in self.ops.calls
                 if kind == "herdr" and args[:2] == ("agent", "start")]
        self.assertIn(FIXER_NOTE, notes[0])
        # herdr refuses an agent argument with a newline, so every launch note is one line.
        self.assertTrue(all("\n" not in note for note in notes))
        self.assertNotIn(FIXER_NOTE, notes[1])

    def test_restart_retains_fill_marker_branch_and_note(self):
        self.candidate(12)
        self.ops.worktree_error = "open_failed"
        self.cli()
        self.ops.worktree_error = None
        worker = start.restart("12", lane="fixer", ops=self.ops)
        self.assertEqual((worker["state"], worker["branch"], worker["fill"]),
                         ("running", "issue/12-fixer", True))
        notes = [args[-1] for kind, args, _ in self.ops.calls
                 if kind == "herdr" and args[:2] == ("agent", "start")]
        self.assertIn(FIXER_NOTE, notes[-1])

    def test_noncleaned_workers_and_queue_in_any_lane_are_excluded_and_skipped(self):
        registry.update(lambda doc: doc["config"].update(cap=10, fill_lane_cap=10))
        for number, lane, state, queued in ((10, "other", "done", False),
                                            (11, "fixer", "start_failed", False),
                                            (12, "main", "queued", True)):
            self.seed(number, lane, state, queued)
            self.candidate(number)
        self.seed(13, state="cleaned")
        self.candidate(13)
        _, receipt = self.cli()
        self.assertIn("--exclude=10,11,12", self.command_calls[0][0])
        self.assertEqual([item["issue"] for item in receipt["started"]], [13])
        self.assertEqual({item["issue"] for item in receipt["skipped"]}, {10, 11, 12})
        self.assertEqual(len(self.ops.worktrees), 1)
        self.assertEqual(len(registry.load()["queue"]), 1)

    def test_open_hold_does_nothing_and_names_hold(self):
        registry.update(lambda doc: doc["holds"].update(manual={"ts": 1}))
        code, receipt = self.cli()
        self.assertEqual((code, receipt["state"]), (0, "held"))
        self.assertIn("manual", receipt["holds"])
        self.assertEqual((self.pr_calls, self.command_calls, self.launches), ([], [], []))

    def test_command_errors_bad_json_and_bad_ready_items_start_nothing(self):
        self.candidate(1)
        cases = [adapters.CommandResult(False, 1, "", "credential refusal"),
                 adapters.CommandResult(True, 0, "notice\n{}", ""),
                 adapters.CommandResult(True, 0, "{}\n{}", ""),
                 adapters.CommandResult(True, 0, "null", ""),
                 adapters.CommandResult(True, 0, json.dumps({"ready": [self.ready[0], {}], "skipped": []}), "")]
        for result in cases:
            with self.subTest(result=result):
                self.command_result = result
                code, receipt = self.cli()
                self.assertEqual((code, receipt["state"]), (1, "failed"))
                self.assertTrue(receipt["detail"])
                self.assertEqual((self.ops.worktrees, self.launches), ([], []))
        self.assertIn("credential refusal", self._command_error(cases[0]))

    def _command_error(self, result):
        self.command_result = result
        return self.cli()[1]["detail"]

    def test_empty_and_unavailable_ready_lists_preserve_skips(self):
        self.selection_skips = [{"issue": 10, "reason": "Later"}]
        for reason in (None, "compile unavailable"):
            with self.subTest(reason=reason):
                self.unavailable = reason
                code, receipt = self.cli()
                self.assertEqual((code, receipt["state"]), (0, "empty"))
                self.assertEqual(receipt["skipped"], self.selection_skips)
                if reason:
                    self.assertEqual(receipt["readyUnavailableReason"], reason)
        self.assertEqual(self.launches, [])

    def test_zero_slots_is_full_without_running_selection(self):
        self.seed(1)
        self.seed(2)
        self.seed(3)
        code, receipt = self.cli()
        self.assertEqual((code, receipt["state"]), (0, "full"))
        self.assertEqual(self.command_calls, [])

    def test_queue_and_special_slot_states_reduce_free_slots(self):
        registry.update(lambda doc: doc["config"].update(cap=6, fill_lane_cap=5))
        self.seed(10, state="storage_pending", agent_name="a")
        self.seed(11, state="cleaning", cleanup_from={"state": "running"})
        self.seed(12, state="queued", queued=True)
        self.seed(13, lane="other", state="queued", queued=True)
        self.seed(14, state="running", adhoc=True)  # active ad-hoc counts toward cap
        self.seed(15, state="ended_without_proof", adhoc=True)  # settled ad-hoc frees its slot
        self.candidate(20)
        self.cli()
        self.assertIn("--limit=1", self.command_calls[0][0])

    def test_unbound_lane_refuses_without_external_calls(self):
        self.context["controller"] = None
        code, receipt = self.cli()
        self.assertEqual((code, receipt["state"]), (1, "refused"))
        self.assertIn("bound lane", receipt["detail"])
        self.assertEqual((self.pr_calls, self.command_calls), ([], []))

    def test_config_validation(self):
        for key in ("fill_pr_brake", "fill_lane_cap"):
            for invalid in ("0", "-1", "1.5", "true"):
                with self.subTest(key=key, invalid=invalid), \
                        mock.patch("sys.stdout", new_callable=io.StringIO) as output:
                    self.assertEqual(herdr_coord.main(["config", "set", key, invalid]), 1)
                    self.assertEqual(json.loads(output.getvalue())["state"], "refused")
            self.assertEqual(herdr_coord._config_value(key, "2"), 2)
        self.assertEqual(herdr_coord._config_value("fill_command", json.dumps(FILL_COMMAND)), FILL_COMMAND)
        for invalid in ([], ["npm", "{limit}"], ["npm", "{exclude}"],
                        ["npm", "", "{limit}", "{exclude}"], [1, "{limit}", "{exclude}"], "npm"):
            with self.subTest(command=invalid), self.assertRaises(ValueError):
                herdr_coord._config_value("fill_command", json.dumps(invalid))

    def test_configured_pr_brake_and_lane_cap_are_used(self):
        registry.update(lambda doc: doc["config"].update(fill_pr_brake=2, fill_lane_cap=1))
        self.candidate(1)
        self.candidate(2)
        self.assertEqual(len(self.cli()[1]["started"]), 1)
        self.prs = [{"number": n, "headRefName": f"issue/{n}-fixer"} for n in (10, 11)]
        self.assertEqual(self.cli()[1]["state"], "braked")

    def test_repository_capacity_race_skips_without_queue_or_later_drain(self):
        registry.update(lambda doc: doc["config"].update(cap=1))
        self.candidate(1)
        def take_last_slot():
            worker, admitted = start._admit({
                "worker_id": f"{os.path.normcase(str(self.repo))}#10", "issue": 10,
                "repo_path": str(self.repo), "lane": "other"})
            self.assertTrue(admitted)
            self.assertEqual(worker["state"], "starting")
        self.on_select = take_last_slot
        _, receipt = self.cli()
        self.assertEqual(receipt["started"], [])
        self.assertEqual(receipt["skipped"], [{"issue": 1, "reason": "repository_full"}])
        self.assertEqual(registry.load()["queue"], [])
        registry.update(lambda doc: doc["workers"].clear())
        self.assertIsNone(start.start_next_queued(ops=self.ops))
        self.assertEqual(self.ops.worktrees, [])

    def test_lane_capacity_race_skips_without_queue(self):
        registry.update(lambda doc: doc["config"].update(cap=5, fill_lane_cap=1))
        self.candidate(1)
        self.on_select = lambda: self.seed(10)
        _, receipt = self.cli()
        self.assertEqual(receipt["skipped"], [{"issue": 1, "reason": "lane_full"}])
        self.assertEqual((receipt["started"], registry.load()["queue"], self.ops.worktrees), ([], [], []))

    def test_hold_opened_during_selection_skips_candidate(self):
        self.candidate(1)
        self.on_select = lambda: registry.update(lambda doc: doc["holds"].update(manual={"ts": 1}))
        _, receipt = self.cli()
        self.assertEqual(receipt["started"], [])
        self.assertIn("manual", receipt["skipped"][0]["reason"])
        self.assertEqual((registry.load()["queue"], self.ops.worktrees), ([], []))

    def test_hand_entry_conflict_is_skipped_before_worktree_creation(self):
        self.selection_skips = [{"issue": 90, "reason": "not ready"}]
        self.candidate(1, labels=["ce:plan"])
        self.candidate(2, body="CE entry: /ce-work #2")
        self.candidate(3, labels=["ce:debug"], body="CE entry: /ce-debug #3 details")
        _, receipt = self.cli()
        self.assertEqual(receipt["skipped"], [*self.selection_skips,
                         {"issue": 1, "reason": "entry_conflict"}, {"issue": 2, "reason": "entry_conflict"}])
        self.assertEqual([item["issue"] for item in receipt["started"]], [3])
        self.assertEqual(len(self.ops.worktrees), 1)
        self.assertEqual(self.ops.prompts[0][3], "/ce-debug #3 details")

    def test_fill_refuses_conflicting_hand_annotations_even_when_body_matches(self):
        self.candidate(1, labels=["ce:plan"], body="CE entry: /ce-debug #1")
        self.candidate(2, labels=["ce:debug", "ce:work"])
        self.candidate(3, body="CE entry: /ce-debug #3\nCE entry: /ce-plan #3")
        _, receipt = self.cli()
        self.assertEqual(receipt["started"], [])
        self.assertEqual(receipt["skipped"], [{"issue": n, "reason": "entry_conflict"} for n in (1, 2, 3)])
        self.assertEqual(self.ops.worktrees, [])

    def test_ready_fields_of_wrong_json_types_fail_before_any_start(self):
        item = self.candidate(1)
        for field, value in (("startCommand", []), ("horizon", {}), ("issue", True), ("shape", [])):
            with self.subTest(field=field):
                data = {"ready": [{**item, field: value}], "skipped": []}
                self.command_result = adapters.CommandResult(True, 0, json.dumps(data), "")
                code, receipt = self.cli()
                self.assertEqual((code, receipt["state"]), (1, "failed"))
                self.assertEqual(self.ops.worktrees, [])

    def test_missing_watcher_launches_before_worker(self):
        self.alive = False
        self.candidate(1)
        real_admit = start._admit
        def admit(candidate):
            self.assertEqual(self.launches, ["watcher"])
            self.assertTrue(self.alive)
            return real_admit(candidate)
        with mock.patch.object(start, "_admit", side_effect=admit):
            self.assertEqual(self.cli()[1]["state"], "filled")

    def test_watcher_launch_failure_or_readiness_failure_starts_nothing(self):
        self.alive = False
        self.candidate(1)
        with mock.patch.object(watch, "launch", return_value={"state": "launch_failed", "detail": "nope"}):
            code, receipt = self.cli()
        self.assertEqual((code, receipt["state"]), (1, "failed"))
        self.assertIn("nope", receipt["detail"])
        self.comes_up = False
        with mock.patch.object(herdr_coord, "WATCHER_READY_SECONDS", 0):
            code, receipt = self.cli()
        self.assertEqual((code, receipt["state"]), (1, "failed"))
        self.assertIn("did not come up", receipt["detail"])
        self.assertEqual(self.ops.worktrees, [])

    def test_watcher_gap_with_live_worker_opens_hold_and_skips(self):
        self.seed(10)
        self.candidate(1)
        self.alive = False
        _, receipt = self.cli()
        self.assertEqual(receipt["started"], [])
        self.assertIn("watcher_lost", receipt["skipped"][0]["reason"])
        self.assertEqual((self.ops.worktrees, registry.load()["queue"]), ([], []))

    def test_missing_command_or_executable_fails_without_starting(self):
        registry.update(lambda doc: doc["config"].pop("fill_command"))
        self.assertEqual(self.cli()[1]["state"], "failed")
        registry.update(lambda doc: doc["config"].update(fill_command=FILL_COMMAND))
        with mock.patch.object(fill.shutil, "which", return_value=None):
            self.assertEqual(self.cli()[1]["state"], "failed")
        self.assertEqual((self.command_calls, self.ops.worktrees), ([], []))


if __name__ == "__main__":
    unittest.main()
