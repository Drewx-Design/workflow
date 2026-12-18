import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import importlib
import json
import os
import subprocess
import tempfile
import unittest
from unittest import mock

import repo_root


class InsightPanelTests(unittest.TestCase):
    def setUp(self):
        self.panel = importlib.import_module("insight_panel")
        self.temp = tempfile.TemporaryDirectory(dir=os.path.realpath(tempfile.gettempdir()))
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.now = 10000

    def worker(self, name="worker", state="running", **fields):
        return {"worker_id": name, "agent_name": name, "title": name, "lane": "voice",
                "state": state, "state_token": name + "-state", "last_change": self.now - 60,
                **fields}

    def build(self, *workers, activity=None):
        doc = {"workers": {worker["worker_id"]: worker for worker in workers}}
        return self.panel.build(doc, "voice", self.now,
                                activity or (lambda worker: worker["last_change"]))

    def decision(self, name="worker", **fields):
        return {"state_token": name + "-state", "since": self.now - 120,
                "recommendation": "Choose the first option because it names the next step.",
                **fields}

    def state(self, repo="example-repo", bindings=None):
        root = repo_root.state_root(self.base / repo, self.base)
        root.mkdir(parents=True)
        (root / "registry.json").write_text(
            json.dumps({"tab_bindings": bindings or {}}), encoding="utf-8")
        return root

    def test_only_workers_in_the_lane_appear(self):
        needs, flight = self.build(
            self.worker(), self.worker("other", lane="other"),
            self.worker("other-question", state="question", lane="other"),
            self.worker("cleaned", state="cleaned"), self.worker("lost", state="lost"))
        self.assertEqual(needs, [])
        self.assertEqual([item[1] for item in flight], ["worker"])

    def test_awaiting_checks_shows_as_checks_not_working(self):
        needs, flight = self.build(self.worker(state="awaiting_checks", pr="3000"),
                                   activity=lambda worker: self.now - 3 * 3600)
        self.assertEqual(needs, [])
        self.assertEqual(flight[0][3].split("\n")[1].split(" · 1")[0], "◷ checks · PR #3000")
        self.assertNotIn("quiet", flight[0][3])
        self.assertEqual(flight[0][2], "dim")
        late, = self.build(self.worker(state="awaiting_checks", last_change=self.now - 2 * 3600))[1]
        self.assertEqual(late[2], "late")

    def test_rows_lead_with_herdrs_status_symbol_name_and_issue(self):
        expected = {"blocked": "×", "working": "◐", "done": "✓", "idle": "○", None: "·"}
        for status, symbol in expected.items():
            with self.subTest(status=status):
                worker = self.worker(state="done", pr="PR #7", issue=2502, pane_id="w1:p2")
                statuses = {"w1:p2": status} if status else {}
                needs, flight = self.panel.build({"workers": {"worker": worker}}, "voice", self.now,
                                                 lambda w: w["last_change"], statuses)
                if status == "blocked":  # herdr shows it asking, so it needs Drew
                    self.assertEqual(needs[0][3], "× #2502 worker\n? asking, not yet seen · 1m")
                else:
                    self.assertEqual(flight[0][3], f"{symbol} #2502 worker\ndone · PR #7")

    def test_status_symbol_carries_herdrs_colour_and_the_name_stays_plain(self):
        cases = {"× #1 a": "late", "◐ #1 a": "work", "✓ #1 a": "ok", "○ #1 a": "dim", "· a": "dim"}
        for line, tone in cases.items():
            with self.subTest(line=line):
                self.assertEqual(self.panel.name_segments(line), [(line[0], tone), (line[1:], None)])
        self.assertEqual(self.panel.name_segments("plain"), [("plain", None)])

    def test_idle_adhoc_session_still_appears(self):
        needs, flight = self.build(self.worker(state="awaiting_merge", adhoc=True))
        self.assertEqual(needs, [])
        self.assertEqual(len(flight), 1)
        self.assertTrue(flight[0][3].startswith("· worker\nidle · "))

    def test_blocked_pane_the_registry_missed_needs_drew(self):
        doc = {"workers": {"worker": self.worker(state="awaiting_merge", adhoc=True, pane_id="w1:p2")}}
        needs, flight = self.panel.build(doc, "voice", self.now, lambda w: w["last_change"],
                                         {"w1:p2": "blocked"})
        self.assertEqual(flight, [])
        self.assertEqual(len(needs), 1)
        self.assertIn("asking, not yet seen", needs[0][3])

    def test_recorded_question_is_not_doubled_by_blocked_status(self):
        doc = {"workers": {"worker": self.worker(state="question", pane_id="w1:p2")}}
        needs, _ = self.panel.build(doc, "voice", self.now, lambda w: w["last_change"], {"w1:p2": "blocked"})
        self.assertEqual(len(needs), 1)
        self.assertIn("not triaged", needs[0][3])

    def test_current_decisions_use_each_kind_label(self):
        labels = {"product": "Product decision", "merge": "Approve merge",
                  "credentials": "Blocked: credentials", "facts": "Your facts needed",
                  "plan": "Approve plan"}
        for kind, label in labels.items():
            with self.subTest(kind=kind):
                needs, flight = self.build(self.worker(drew_decision=self.decision(kind=kind)))
                self.assertEqual(len(needs), 1)
                self.assertEqual(needs[0][3], f"· worker\n⚑ {label} · 2m")
                self.assertEqual(needs[0][0], "needs")
                self.assertEqual(flight, [])

    def test_missing_decision_kind_means_product(self):
        needs, _ = self.build(self.worker(drew_decision=self.decision()))
        self.assertIn("Product decision", needs[0][3])

    def test_stale_decision_does_not_need_you(self):
        needs, flight = self.build(
            self.worker(drew_decision=self.decision(state_token="old-state")))
        self.assertEqual(needs, [])
        self.assertEqual(len(flight), 1)

    def test_question_without_decision_is_not_triaged(self):
        needs, flight = self.build(self.worker(state="question", question_text="Which wording?"))
        self.assertEqual(len(needs), 1)
        self.assertIn("not triaged", needs[0][3])
        self.assertEqual(needs[0][4],
                         ["Which wording?", "The coordinator has not looked at this yet."])
        self.assertEqual(flight, [])

    def test_background_wait_that_asked_needs_you_and_a_status_note_stays_working(self):
        asked = self.worker("asked", state="waiting_background",
                            final_message="The build is still running. Should I open the PR now?")
        note = self.worker("note", state="waiting_background",
                           final_message="The review's report step is running; `a?.b` is fixed.")
        needs, flight = self.build(asked, note)
        self.assertEqual([item[1] for item in needs], ["asked"])
        self.assertEqual(needs[0][2], "late")
        self.assertIn("not triaged", needs[0][3])
        self.assertEqual(needs[0][4][0], "The build is still running. Should I open the PR now?")
        self.assertEqual([(item[1], item[2]) for item in flight], [("note", "work")])
        # Once the coordinator records a decision for that turn, the decision row replaces it.
        needs, _ = self.build(dict(asked, drew_decision=self.decision("asked")))
        self.assertIn("⚑", needs[0][3])
        self.assertNotIn("not triaged", needs[0][3])

    def test_needs_you_is_oldest_first(self):
        needs, _ = self.build(
            self.worker("new", drew_decision=self.decision("new", since=self.now - 30)),
            self.worker("old", drew_decision=self.decision("old", since=self.now - 7200)),
            self.worker("question", state="question", last_change=self.now - 1000))
        self.assertEqual([item[1] for item in needs], ["old", "question", "new"])
        self.assertEqual(needs[0][2], "late")

    def test_recent_activity_keeps_all_working_states_from_being_quiet(self):
        # awaiting_checks has its own row (test_awaiting_checks_shows_as_checks_not_working).
        for state in ("starting", "running", "in_tool", "waiting_background", "relay_pending"):
            with self.subTest(state=state):
                _, flight = self.build(self.worker(state=state, last_change=self.now - 4000),
                                       activity=lambda worker: self.now - 60)
                self.assertEqual(flight[0][2], "work")
                self.assertEqual(flight[0][3], "· worker\nworking · 1m")

    def test_forty_minutes_without_activity_is_quiet(self):
        _, flight = self.build(self.worker(last_change=self.now - 4000),
                               activity=lambda worker: self.now - 2400)
        self.assertEqual(flight[0][2], "late")
        self.assertEqual(flight[0][3], "· worker\nquiet 40m")

    def test_ended_without_proof_is_a_report_in_flight(self):
        needs, flight = self.build(self.worker(state="ended_without_proof", final_message="Ready."))
        self.assertEqual(needs, [])
        self.assertTrue(flight[0][3].split("\n")[1].startswith("✉ report"))
        self.assertEqual(flight[0][4], ["Ready."])

    def test_done_shows_its_pr(self):
        needs, flight = self.build(self.worker(state="done", pr="PR #123"))
        self.assertEqual(needs, [])
        self.assertEqual(flight[0][3], "· worker\ndone · PR #123")

    def test_closeout_done_followup_shows_first_reason_and_lists_every_reason(self):
        reasons = ["PR does not close #7", "issue #7 is still open"]
        needs, flight = self.build(self.worker(
            state="done", pr=7, followup={"reasons": reasons, "checked_at": 1000, "pr": 7, "token": "worker-state"}))
        self.assertEqual(needs, [])
        self.assertEqual(flight[0][2], "warn")
        self.assertEqual(flight[0][3], "· worker\ndone · PR #7 · follow-up: PR does not close #7")
        self.assertEqual(flight[0][4], reasons)

    def test_a_followup_note_from_an_earlier_state_is_not_shown(self):
        # Written while the worker had ended without proof; the worker has since moved on.
        for note in ({"reasons": ["worker's final message mentions follow-up"], "token": "ended-token"},
                     {"reasons": ["issue #7 is still open"]}):
            with self.subTest(note=note):
                _, flight = self.build(self.worker(state="done", pr=7, followup=note))
                self.assertEqual(flight[0][2], "ok")
                self.assertEqual(flight[0][3], "· worker\ndone · PR #7")
                self.assertEqual(flight[0][4], [])

    def test_question_text_supplies_options_without_a_second_options_list(self):
        question = "Which wording?\n1. Start here\n2. Add a funder"
        needs, _ = self.build(self.worker(
            state="question", question_text=question, options=["Do not show this"],
            drew_decision=self.decision()))
        self.assertEqual(needs[0][4], ["Which wording? 1. Start here 2. Add a funder",
                                      "coordinator: " + self.decision()["recommendation"]])

    def test_display_text_uses_shared_control_cleaning(self):
        with mock.patch.object(self.panel, "strip_control", wraps=self.panel.strip_control) as strip:
            needs, _ = self.build(self.worker(
                title="A\u202e title\x00", question_text="Question\u2066?",
                drew_decision=self.decision(recommendation="Use\x00 A")))
            _, flight = self.build(self.worker(state="done", pr="PR\u202e #123"))
        self.assertTrue(strip.called)
        self.assertTrue(needs[0][3].split("\n")[0].endswith("A title"))
        self.assertEqual(needs[0][4], ["Question?", "coordinator: Use A"])
        self.assertTrue(flight[0][3].endswith("PR #123"))

    def test_find_lane_from_tab_bindings(self):
        self.state("other-repo", {"another-tab": {"lane": "other"}})
        root = self.state(bindings={"tab-1": {"lane": "voice"}})
        with mock.patch.dict(os.environ, {"HERDR_TAB_ID": "tab-1"}):
            self.assertEqual(self.panel.find_lane([], base=self.base),
                             (root, "example-repo", "voice"))

    def test_find_lane_from_explicit_args(self):
        root = self.state(bindings={"tab-1": {"lane": "other"}})
        self.assertEqual(self.panel.find_lane(["example-repo", "voice"],
                                             base=self.base, tab="tab-1"),
                         (root, "example-repo", "voice"))

    def test_find_lane_uses_configured_base_root(self):
        root = self.state(bindings={"tab-1": {"lane": "voice"}})
        with mock.patch.dict(os.environ, {"HERDR_COORD_BASE": str(self.base)}):
            self.assertEqual(self.panel.find_lane([], tab="tab-1"),
                             (root, "example-repo", "voice"))

    def test_find_lane_returns_none_when_nothing_matches(self):
        with mock.patch.dict(os.environ, {"HERDR_TAB_ID": "missing"}):
            self.assertIsNone(self.panel.find_lane([], base=self.base))
            self.state()
            self.assertIsNone(self.panel.find_lane(["absent", "voice"], base=self.base))

    def lane_state(self, repo, bindings, *workers):
        root = self.state(repo, bindings)
        (root / "registry.json").write_text(json.dumps(
            {"tab_bindings": bindings, "workers": {w["worker_id"]: w for w in workers}}),
            encoding="utf-8")
        return root

    def lane_rows(self, home, tab="tab-1"):
        doc = self.panel.lane_doc(home, "voice", tab=tab, base=self.base)
        needs, flight = self.panel.build(doc, "voice", self.now, lambda w: w["last_change"])
        return [(row[1], row[3]) for row in needs + flight]

    def test_lane_reads_other_repos_where_the_same_tab_and_session_own_it(self):
        session = {"agent": "claude", "kind": "session", "value": "s-1"}
        own = {"tab-1": {"lane": "voice", "controller": session}}
        home = self.lane_state("example-repo", own, self.worker("home", state="done", pr="1"))
        self.lane_state("dotfiles", own, self.worker("away", state="done", pr="2"))
        self.lane_state("other-lane", {"tab-1": {"lane": "other", "controller": session}},
                        self.worker("x1"))
        self.lane_state("other-session", {"tab-1": {"lane": "voice",
                                                    "controller": {**session, "value": "s-2"}}},
                        self.worker("x2"))
        self.lane_state("other-tab", {"tab-2": {"lane": "voice", "controller": session}},
                        self.worker("x3"))
        rows = self.lane_rows(home)
        self.assertEqual([row[1] for row in rows], ["· home\ndone · PR #1",
                                                    "· away · dotfiles\ndone · PR #2"])
        with mock.patch.dict(os.environ, {"HERDR_TAB_ID": "tab-1"}):
            self.assertEqual(len(self.panel.lane_doc(home, "voice", base=self.base)["workers"]), 2)
        legacy = self.lane_state("legacy", {"tab-1": {"lane": "voice"}}, self.worker("only"))
        self.assertEqual([row[0] for row in self.lane_rows(legacy)], ["only"])

    def test_same_named_repos_and_workers_keep_separate_labelled_rows(self):
        session = {"agent": "claude", "kind": "session", "value": "s-1"}
        own = {"tab-1": {"lane": "voice", "controller": session}}
        home = self.lane_state("example-repo", own, self.worker("same", state="done", pr="1"))
        first = self.lane_state("a/tools", own, self.worker(
            "same", state="question", last_change=self.now - 600))
        second = self.lane_state("b/tools", own, self.worker("same", state="done", pr="3"))
        unnamed = self.lane_state("工具", own, self.worker("named", state="done", pr="4"))
        rows = self.lane_rows(home)
        self.assertEqual(rows[0], (f"{first.name}/same", "· same · tools\n? not triaged · 10m"))
        self.assertEqual(set(rows[1:]), {
            ("same", "· same\ndone · PR #1"),
            (f"{second.name}/same", "· same · tools\ndone · PR #3"),
            (f"{unnamed.name}/named", f"· named · {unnamed.name}\ndone · PR #4")})

    def test_watcher_health_requires_a_recent_heartbeat(self):
        self.assertTrue(self.panel.watcher_ok(self.now - 119, self.now))
        self.assertFalse(self.panel.watcher_ok(self.now - 120, self.now))
        self.assertFalse(self.panel.watcher_ok(self.now - 121, self.now))
        self.assertFalse(self.panel.watcher_ok(None, self.now))

    def test_activity_takes_latest_state_commit_or_file_timestamp(self):
        worktree = self.base / "worktree"
        worktree.mkdir()
        # Windows refuses a newline in a file name.
        changed = worktree / ("changed file.py" if os.name == "nt" else "changed file\nwith newline.py")
        changed.write_text("changed", encoding="utf-8")
        for state_time, commit_time, file_time, expected in (
                (9000, 8000, 7000, 9000), (7000, 9000, 8000, 9000),
                (7000, 8000, 9500, 9500)):
            with self.subTest(latest=expected, state=state_time, commit=commit_time):
                os.utime(changed, (file_time, file_time))
                responses = [subprocess.CompletedProcess([], 0, str(commit_time) + "\n", ""),
                             subprocess.CompletedProcess([], 0, changed.name + "\0missing\0", "")]
                with mock.patch.object(self.panel.subprocess, "run", side_effect=responses) as run:
                    activity = self.panel.Activity()
                    self.assertEqual(activity(self.worker(
                        worktree_path=str(worktree), last_change=state_time)), expected)
                self.assertEqual(run.call_args_list[0].args[0],
                                 ["git", "-C", str(worktree), "log", "-1", "--format=%ct"])
                self.assertEqual(run.call_args_list[1].args[0],
                                 ["git", "-C", str(worktree), "ls-files", "-m", "-o",
                                  "--exclude-standard", "-z"])

    def test_activity_is_cached_per_worker_for_thirty_seconds(self):
        worker = self.worker(worktree_path=str(self.base), last_change=7000)
        responses = [subprocess.CompletedProcess([], 0, "9000\n", ""),
                     subprocess.CompletedProcess([], 0, "", "")] * 3
        with mock.patch.object(self.panel.subprocess, "run", side_effect=responses) as run, \
                mock.patch.object(self.panel.time, "monotonic", side_effect=[0, 29, 29, 30]):
            activity = self.panel.Activity()
            self.assertEqual(activity(worker), 9000)
            worker["last_change"] = 9500
            self.assertEqual(activity(worker), 9500)
            self.assertEqual(run.call_count, 2)
            self.assertEqual(activity(self.worker("other", worktree_path=str(self.base))), 9940)
            self.assertEqual(run.call_count, 4)
            self.assertEqual(activity(worker), 9500)
            self.assertEqual(run.call_count, 6)

    def test_git_errors_fall_back_to_last_change(self):
        failure = subprocess.CalledProcessError(1, ["git"])
        for responses in ([failure],
                          [subprocess.CompletedProcess([], 0, "9999\n", ""), failure],
                          [FileNotFoundError("git")],
                          [subprocess.TimeoutExpired(["git"], 5)]):
            with self.subTest(responses=responses), \
                    mock.patch.object(self.panel.subprocess, "run", side_effect=responses):
                self.assertEqual(self.panel.Activity()(self.worker(worktree_path=str(self.base))),
                                 self.now - 60)

    def test_activity_without_a_worktree_uses_last_change(self):
        with mock.patch.object(self.panel.subprocess, "run") as run:
            self.assertEqual(self.panel.Activity()(self.worker()), self.now - 60)
        run.assert_not_called()


class InsightPanelStartupTests(unittest.TestCase):
    def test_missing_curses_exits_cleanly(self):
        scripts = Path(__file__).resolve().parents[1] / "scripts"
        code = '''import runpy
import sys

sys.modules["curses"] = None
sys.path.insert(0, sys.argv[1])
sys.argv = ["insight_panel.py", "example-repo", "voice"]
runpy.run_module("insight_panel", run_name="__main__")
'''
        with tempfile.TemporaryDirectory(dir=os.path.realpath(tempfile.gettempdir())) as directory:
            repo_root.state_root(Path(directory) / "example-repo", directory).mkdir(parents=True)
            result = subprocess.run(
                [sys.executable, "-c", code, str(scripts)],
                env={**os.environ, "HERDR_COORD_BASE": directory},
                capture_output=True, text=True, timeout=30)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((result.stdout + result.stderr).splitlines(),
                         ["Insight panel needs curses."])


class DecisionQueueAndExecutivePanelTests(unittest.TestCase):
    def setUp(self):
        self.panel = importlib.import_module("insight_panel")
        self.actions = importlib.import_module("actions")
        self.registry = importlib.import_module("registry")
        self.cli = importlib.import_module("herdr_coord")
        self.temp = tempfile.TemporaryDirectory(dir=os.path.realpath(tempfile.gettempdir()))
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name) / "state"
        self.home.mkdir()
        self.now = 20000

    def worker(self, name="worker", lane="c22-journey", state="running", **fields):
        return {"worker_id": name, "agent_name": name, "title": name, "lane": lane,
                "state": state, "state_token": name + "-state", "last_change": self.now - 60,
                **fields}

    def test_queued_decisions_render_in_needs_you_sorted_oldest_first_with_flag_tone(self):
        self.assertEqual(self.panel.name_segments("⚑ Merge #3972"),
                         [("⚑", "warn"), (" Merge #3972", None)])
        doc = {
            "workers": {
                "w1": self.worker("w1", lane="c0-dispatch", drew_decision={
                    "state_token": "w1-state", "since": self.now - 300,
                    "kind": "product", "recommendation": "Pick A",
                }),
            },
            "decision_queue": {
                "merge-3972": {
                    "id": "merge-3972", "lane": "c0-dispatch", "kind": "merge",
                    "title": "Merge #3972 (C24 bundle)",
                    "recommendation": "Approve merge; 9/10 journeys pass.",
                    "detail": "tip 66c3ab459f", "source": "c24-strategy",
                    "since": self.now - 7200, "agent": "c24-worker",
                },
                "outreach-1": {
                    "id": "outreach-1", "lane": "c0-dispatch", "kind": "outreach",
                    "title": "Unpause TeammateA tester emails",
                    "recommendation": "Wait until head-to-head finishes.",
                    "source": "teammate-a", "since": self.now - 60,
                },
                "other-lane": {
                    "id": "other-lane", "lane": "c5-planning", "kind": "plan",
                    "title": "Hidden from single lane", "recommendation": "Ignore.",
                    "since": self.now - 9000,
                },
            },
        }
        needs, flight = self.panel.build(doc, "c0-dispatch", self.now, lambda w: w["last_change"])
        self.assertEqual(flight, [])
        self.assertEqual([row[1] for row in needs], ["queue:merge-3972", "w1", "queue:outreach-1"])
        self.assertEqual(needs[0][2], "late")
        self.assertEqual(needs[0][3], "⚑ Merge #3972 (C24 bundle)\nApprove merge · c24-strategy · 2h")
        self.assertEqual(needs[0][4], ["tip 66c3ab459f", "rec: Approve merge; 9/10 journeys pass.", "id: merge-3972"])
        self.assertEqual(needs[0][5], "c24-worker")
        self.assertEqual(needs[2][3], "⚑ Unpause TeammateA tester emails\nApprove outreach · teammate-a · 1m")

    def test_executive_mode_auto_activates_on_wyrd_lane_and_aggregates_all_lanes(self):
        doc = {
            "config": {"wyrd_lane": "c0-dispatch"},
            "decision_queue": {
                "q1": {
                    "id": "q1", "lane": "c24-strategy", "kind": "merge",
                    "title": "Merge #3972", "recommendation": "Go.",
                    "since": self.now - 120,
                },
            },
            "workers": {
                "w-ask": self.worker("w-ask", lane="c5-planning", state="question",
                                     question_text="Pick wording?", issue=3983),
                "w-run": self.worker("w-run", lane="c22-journey", state="running"),
                "w-clean": self.worker("w-clean", lane="c7-intake", state="cleaned"),
            },
        }
        # Ordinary lane stays scoped to itself.
        c5_needs, c5_flight = self.panel.build(doc, "c5-planning", self.now, lambda w: w["last_change"])
        self.assertEqual([row[1] for row in c5_needs], ["w-ask"])
        self.assertEqual(c5_flight, [])
        self.assertNotIn("[c5-planning]", c5_needs[0][3])

        # Executive lane (wyrd_lane) aggregates queue + all live workers with [lane] tags.
        exec_needs, exec_flight = self.panel.build(doc, "c0-dispatch", self.now, lambda w: w["last_change"])
        self.assertEqual([row[1] for row in exec_needs], ["queue:q1", "w-ask"])
        self.assertIn("c24-strategy", exec_needs[0][3])
        self.assertTrue(exec_needs[1][3].startswith("· [c5-planning] #3983 w-ask\n"))
        self.assertEqual([row[1] for row in exec_flight], ["w-run"])
        self.assertTrue(exec_flight[0][3].startswith("· [c22-journey] w-run\n"))

    def test_queue_actions_add_update_list_resolve_and_lane_permissions(self):
        with mock.patch.dict(os.environ, {"HERDR_COORD_HOME": str(self.home)}):
            self.registry.update(lambda doc: doc["config"].update({"wyrd_lane": "c0-dispatch"}))
            added = self.actions.queue_add(
                "Merge #3972", "Approve merge", kind="merge", detail="tip 66c3ab",
                source="c24-strategy", item_id="merge-3972", lane="c24-strategy", now=1000.0,
            )
            self.assertEqual(added["state"], "queued")
            self.assertEqual(added["item"]["id"], "merge-3972")
            self.assertEqual(added["item"]["since"], 1000.0)

            # Updating same explicit id preserves original `since`.
            updated = self.actions.queue_add(
                "Merge #3972 (updated)", "Approve now", kind="merge",
                item_id="merge-3972", lane="c24-strategy", now=2000.0,
            )
            self.assertEqual(updated["state"], "updated")
            self.assertEqual(updated["item"]["since"], 1000.0)
            self.assertEqual(updated["item"]["updated_at"], 2000.0)

            # Auto-slugged item with colliding title gets a unique suffix.
            auto1 = self.actions.queue_add("Close idle tabs", "Close 5 tabs", lane="c0-dispatch", now=1500.0)
            auto2 = self.actions.queue_add("Close idle tabs", "Close 6 tabs", lane="c0-dispatch", now=1600.0)
            self.assertEqual(auto1["item"]["id"], "close-idle-tabs")
            self.assertNotEqual(auto2["item"]["id"], auto1["item"]["id"])
            self.assertTrue(auto2["item"]["id"].startswith("close-idle-tabs-"))

            # Non-executive lane sees only its own items and cannot resolve another lane's item.
            self.assertEqual([i["id"] for i in self.actions.queue_list(lane="c24-strategy")["items"]],
                             ["merge-3972"])
            with self.assertRaises(self.actions.ActionError):
                self.actions.queue_resolve("close-idle-tabs", lane="c24-strategy")

            # Executive lane (wyrd_lane) sees all items sorted oldest-first and can resolve any lane's item.
            all_ids = [i["id"] for i in self.actions.queue_list(lane="c0-dispatch")["items"]]
            self.assertEqual(all_ids, ["merge-3972", "close-idle-tabs", auto2["item"]["id"]])
            resolved = self.actions.queue_resolve("merge-3972", lane="c0-dispatch")
            self.assertEqual(resolved["state"], "resolved")
            self.assertEqual(resolved["item"]["id"], "merge-3972")
            with self.assertRaises(self.actions.ActionError):
                self.actions.queue_resolve("merge-3972", lane="c0-dispatch")

    def test_queue_actions_validate_inputs(self):
        with mock.patch.dict(os.environ, {"HERDR_COORD_HOME": str(self.home)}):
            with self.assertRaises(self.actions.ActionError):
                self.actions.queue_add("", "Rec")
            with self.assertRaises(self.actions.ActionError):
                self.actions.queue_add("Title", "   ")
            with self.assertRaises(self.actions.ActionError):
                self.actions.queue_add("Title", "Rec", kind="bogus")

    def test_cli_queue_commands_and_status_integration(self):
        import io
        from contextlib import redirect_stdout

        ctx = {"lane": "c0-dispatch", "tab_id": "w20:t1", "pane_id": "w20:p1", "source": "explicit",
               "controller": {"agent": "agy", "kind": "terminal_id", "value": "agy:t1"}}
        with mock.patch.dict(os.environ, {"HERDR_COORD_HOME": str(self.home)}), \
                mock.patch.object(self.cli.lanes, "resolve_context", return_value=ctx), \
                mock.patch.object(self.cli.lanes, "read_snapshot", return_value=None):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = self.cli.main(["queue-add", "Merge #3972", "Approve merge",
                                    "--kind", "merge", "--source", "c24-strategy", "--id", "merge-3972"])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(buf.getvalue())["state"], "queued")

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = self.cli.main(["status"])
            self.assertEqual(rc, 0)
            self.assertIn("waiting on Drew:\tApprove merge\t[queue:merge-3972]\tMerge #3972", buf.getvalue())

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = self.cli.main(["queue-list"])
            self.assertEqual(rc, 0)
            self.assertEqual(len(json.loads(buf.getvalue())["items"]), 1)

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = self.cli.main(["queue-resolve", "merge-3972"])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(buf.getvalue())["state"], "resolved")


if __name__ == "__main__":
    unittest.main()
