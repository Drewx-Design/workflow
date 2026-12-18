import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import io
import json
import os
import tempfile
import unittest
from unittest import mock

import actions
import adapters
import herdr_coord
import lanes
import registry
import watch
from test_start import herdr_identity


class DecisionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.path.realpath(tempfile.gettempdir()))
        self.addCleanup(self.temp.cleanup)
        environment = dict(os.environ, HERDR_COORD_HOME=str(Path(self.temp.name) / "home"))
        for key in ("HERDR_WORKSPACE_ID", "HERDR_TAB_ID", "HERDR_PANE_ID"):
            environment.pop(key, None)
        env = mock.patch.dict(os.environ, environment, clear=True)
        env.start()
        self.addCleanup(env.stop)
        identity = mock.patch.object(adapters, "herdr", side_effect=herdr_identity)
        identity.start()
        self.addCleanup(identity.stop)
        self.add_worker()

    def add_worker(self, name="worker", state="question", lane="main", issue=1, **fields):
        worker = {"worker_id": name, "agent_name": name, "issue": issue, "state": state,
                  "state_token": f"{name}-state", "lane": lane,
                  "repo_path": "/repo", "label_tag": "C2", "title": "", **fields}
        registry.update(lambda doc: doc["workers"].update({name: worker}))
        return worker

    def seed_decision(self, name="worker", recommendation="Use option A", since=600):
        def change(doc):
            worker = doc["workers"][name]
            worker["drew_decision"] = {"recommendation": recommendation, "since": since,
                                       "state_token": worker["state_token"]}
        registry.update(change)

    def status_lines(self, now=900):
        with mock.patch.object(lanes, "read_snapshot", return_value=None), \
                mock.patch.object(lanes, "claude_session_names", return_value={}), \
                mock.patch.object(watch, "follower_alive", return_value=False), \
                mock.patch.object(watch, "watcher_health", return_value="stopped"), \
                mock.patch.object(herdr_coord.time, "time", return_value=now), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(herdr_coord.main(["status"]), 0)
        return output.getvalue().splitlines()

    def waiting_lines(self, now=900):
        return [line for line in self.status_lines(now) if line.startswith("waiting on Drew:")]

    def test_question_decision_is_stored_without_event_and_listed_with_age(self):
        registry.update(lambda doc: doc["workers"]["worker"].update(lane="seo", title="decisions"))
        before_events = registry.read_events(0, lane=None)
        context = {"lane": "seo", "controller": None, "source": "explicit"}
        with mock.patch.object(actions.time, "time", return_value=600), \
                mock.patch.object(lanes, "resolve_context", return_value=context), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(herdr_coord.main(["decision", "worker", "Use option A"]), 0)
        self.assertEqual(json.loads(output.getvalue()),
                         {"state": "recorded", "worker": "worker", "since": 600, "kind": "product"})
        worker = registry.load()["workers"]["worker"]
        self.assertEqual(worker["drew_decision"],
                         {"recommendation": "Use option A", "since": 600,
                          "state_token": "worker-state", "kind": "product"})
        self.assertEqual(registry.read_events(0, lane=None), before_events)
        lines = self.status_lines()
        waiting = "waiting on Drew:\tProduct decision\t#1\tworker\tage=5m\tlane=seo\tworkspace=C2 #1 decisions\tUse option A"
        self.assertEqual([line for line in lines if line.startswith("waiting on Drew:")], [waiting])
        worker_index = next(i for i, line in enumerate(lines) if line.startswith("#1\t"))
        lane_index = next(i for i, line in enumerate(lines) if line.startswith("lane:"))
        self.assertLess(worker_index, lines.index(waiting))
        self.assertLess(lines.index(waiting), lane_index)

    def test_running_worker_is_refused_with_its_state(self):
        registry.update(lambda doc: doc["workers"]["worker"].update(state="running"))
        before = registry.load()
        with self.assertRaisesRegex(actions.ActionError, "Worker worker is running, not waiting on a decision"):
            actions.record_decision("worker", "Use option A", lane="main", now=600)
        self.assertEqual(registry.load(), before)

    def test_other_lane_is_refused_by_cli_without_mutation(self):
        registry.update(lambda doc: doc["workers"]["worker"].update(lane="seo"))
        before = registry.load()
        with mock.patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(herdr_coord.main(["decision", "worker", "Use option A"]), 1)
        result = json.loads(output.getvalue())
        self.assertEqual(result["state"], "refused")
        self.assertIn("lane seo", result["detail"])
        self.assertEqual(registry.load(), before)

    def test_empty_and_whitespace_recommendations_are_refused(self):
        before = registry.load()
        for recommendation in ("", " \n\t"):
            with self.subTest(recommendation=recommendation), \
                    self.assertRaisesRegex(actions.ActionError, "^Decision recommendation must not be empty$"):
                actions.record_decision("worker", recommendation, lane="main", now=600)
        self.assertEqual(registry.load(), before)

    def test_change_worker_to_running_clears_decision_and_status_line(self):
        self.seed_decision()
        worker = actions.change_worker("worker", "running", now=900)
        self.assertNotIn("drew_decision", worker)
        self.assertNotEqual(worker["state_token"], "worker-state")
        self.assertEqual(self.waiting_lines(), [])

    def test_question_to_ended_without_proof_clears_the_decision(self):
        self.seed_decision()
        worker = actions.change_worker("worker", "ended_without_proof", now=900)
        self.assertNotIn("drew_decision", worker)
        self.assertNotIn("drew_decision", registry.load()["workers"]["worker"])

    def test_stale_state_token_is_not_shown(self):
        self.seed_decision()
        self.assertEqual(len(self.waiting_lines()), 1)
        registry.update(lambda doc: doc["workers"]["worker"].update(state_token="new-question"))
        self.assertEqual(self.waiting_lines(), [])

    def test_waiting_workers_across_lanes_are_oldest_first(self):
        self.add_worker("older", state="ended_without_proof", lane="seo", issue=None,
                        adhoc=True, title="Choose a layout")
        self.seed_decision(since=720, recommendation="Use option B")
        self.seed_decision("older", since=300)
        self.assertEqual(self.waiting_lines(), [
            "waiting on Drew:\tProduct decision\tChoose a layout\tolder\tage=10m\tlane=seo\tworkspace=C2 adhoc Choose a layout\tUse option A",
            "waiting on Drew:\tProduct decision\t#1\tworker\tage=3m\tlane=main\tworkspace=C2 #1\tUse option B",
        ])

    def test_recommendation_is_cleaned_to_one_line_and_capped(self):
        self.seed_decision(recommendation="First\nsecond\r\nthird\tfourth\x00\x1b\u200b\u2028\u2029é" + "x" * 310)
        lines = self.waiting_lines()
        self.assertEqual(len(lines), 1)
        fields = lines[0].split("\t")
        self.assertEqual(len(fields), 8)
        self.assertEqual(fields[-1], ("First second thirdfourthé" + "x" * 310)[:300])

    def test_ended_without_proof_accepts_a_decision(self):
        registry.update(lambda doc: doc["workers"]["worker"].update(state="ended_without_proof"))
        result = actions.record_decision("worker", "Use option A", lane="main", now=600)
        self.assertEqual(result, {"state": "recorded", "worker": "worker", "since": 600, "kind": "product"})
        self.assertEqual(registry.load()["workers"]["worker"]["drew_decision"]["state_token"], "worker-state")

    def test_state_is_rechecked_under_the_write_lock(self):
        update = registry.update_with_events

        def move_before_write(fn, **kwargs):
            update(lambda doc, events: doc["workers"]["worker"].update(state="running"))
            return update(fn, **kwargs)

        with mock.patch.object(registry, "update_with_events", side_effect=move_before_write):
            with self.assertRaisesRegex(actions.ActionError, "Worker worker is running, not waiting on a decision"):
                actions.record_decision("worker", "Use option A", lane="main", now=600)
        self.assertNotIn("drew_decision", registry.load()["workers"]["worker"])


    def test_kind_is_stored_and_status_shows_its_label(self):
        context = {"lane": "main", "controller": None, "source": "explicit"}
        with mock.patch.object(actions.time, "time", return_value=600), \
                mock.patch.object(lanes, "resolve_context", return_value=context), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(herdr_coord.main(["decision", "worker", "Merge it", "--kind", "merge"]), 0)
        self.assertEqual(json.loads(output.getvalue())["kind"], "merge")
        self.assertEqual(registry.load()["workers"]["worker"]["drew_decision"]["kind"], "merge")
        self.assertTrue(self.waiting_lines()[0].startswith("waiting on Drew:\tApprove merge\t"))

    def test_unknown_kind_is_refused_without_mutation(self):
        before = registry.load()
        with mock.patch("sys.stderr", new_callable=io.StringIO), self.assertRaises(SystemExit):
            herdr_coord.main(["decision", "worker", "Use option A", "--kind", "style"])
        with self.assertRaisesRegex(actions.ActionError, "Unknown decision kind: style"):
            actions.record_decision("worker", "Use option A", kind="style", lane="main", now=600)
        self.assertEqual(registry.load(), before)

    def test_parser_kinds_match_the_labelled_kinds(self):
        self.assertEqual(set(herdr_coord.DECISION_KINDS), set(actions.DECISION_KINDS))

if __name__ == "__main__":
    unittest.main()
