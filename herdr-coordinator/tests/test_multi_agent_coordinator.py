from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
# A suite run inside herdr must not resolve a real lane.
for name in ("HERDR_WORKSPACE_ID", "HERDR_TAB_ID", "HERDR_PANE_ID"):
    __import__("os").environ.pop(name, None)

from contextlib import redirect_stdout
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


class MultiAgentOps:
    """In-memory herdr adapter supporting mixed Claude and non-Claude panes."""

    def __init__(self):
        self.tabs = {}
        self.panes = {}
        self.workspaces = {}
        self.calls = []
        self.list_error = None

    def add_pane(
        self,
        workspace_id,
        *,
        tab_id=None,
        pane_id=None,
        tab_label="1",
        workspace_label="example-repo",
        agent="claude",
        session=None,
        terminal_id=None,
        include_agent_session=True,
    ):
        tab_id = tab_id or f"{workspace_id}:t1"
        pane_id = pane_id or f"{workspace_id}:p1"
        terminal_id = terminal_id or f"term_{workspace_id}a1b2c3d4e5"
        self.workspaces[workspace_id] = {"workspace_id": workspace_id, "label": workspace_label}
        self.tabs[tab_id] = {"tab_id": tab_id, "workspace_id": workspace_id, "label": tab_label}
        pane = {
            "pane_id": pane_id,
            "tab_id": tab_id,
            "workspace_id": workspace_id,
            "terminal_id": terminal_id,
        }
        if agent is not None:
            pane["agent"] = agent
            pane["agent_status"] = "working"
        if include_agent_session and session is not None:
            pane["agent_session"] = session
        self.panes[pane_id] = pane
        return pane

    def set_caller(self, pane_id):
        pane = self.panes[pane_id]
        os.environ.update(
            HERDR_WORKSPACE_ID=pane["workspace_id"],
            HERDR_TAB_ID=pane["tab_id"],
            HERDR_PANE_ID=pane["pane_id"],
        )

    def herdr(self, *args, timeout=None):
        self.calls.append(args)
        if self.list_error is not None and args in (("tab", "list"), ("pane", "list")):
            return self.list_error
        if args[:2] == ("tab", "get"):
            tab = self.tabs.get(args[2])
            if tab is None:
                return adapters.CommandResult(False, 1, "", "missing tab", None, "not_found", "missing tab")
            data = {"result": {"tab": dict(tab)}}
        elif args[:2] == ("pane", "get"):
            pane = self.panes.get(args[2])
            if pane is None:
                return adapters.CommandResult(False, 1, "", "missing pane", None, "not_found", "missing pane")
            data = {"result": {"pane": dict(pane)}}
        elif args[:2] == ("workspace", "get"):
            ws = self.workspaces.get(args[2])
            if ws is None:
                return adapters.CommandResult(False, 1, "", "missing ws", None, "not_found", "missing ws")
            data = {"result": {"workspace": dict(ws)}}
        elif args == ("tab", "list"):
            data = {"result": {"tabs": [dict(t) for t in self.tabs.values()]}}
        elif args == ("pane", "list"):
            data = {"result": {"panes": [dict(p) for p in self.panes.values()]}}
        else:
            raise AssertionError(f"unexpected herdr call: {args}")
        return adapters.CommandResult(True, 0, json.dumps(data), "", data)


class MultiAgentIdentityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=os.path.realpath(tempfile.gettempdir()))
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name) / "state"
        self.sessions = Path(temp.name) / ".claude" / "sessions"
        env = dict(os.environ)
        for key in ("HERDR_WORKSPACE_ID", "HERDR_TAB_ID", "HERDR_PANE_ID"):
            env.pop(key, None)
        env.update(
            HERDR_COORD_HOME=str(self.home),
            HERDR_COORD_REPO=str(Path(temp.name) / "example-repo"),
            CLAUDE_CONFIG_DIR=str(self.sessions.parent),
        )
        patch = mock.patch.dict(os.environ, env, clear=True)
        patch.start()
        self.addCleanup(patch.stop)
        self.ops = MultiAgentOps()

    def cli(self, *argv):
        with mock.patch.object(adapters, "herdr", side_effect=self.ops.herdr), \
                mock.patch.object(watch, "watcher_alive", return_value=False), \
                redirect_stdout(io.StringIO()) as output:
            code = herdr_coord.main(list(argv))
        return code, output.getvalue()

    def test_agy_pane_without_agent_session_uses_terminal_id_in_context_and_snapshot(self):
        self.ops.add_pane(
            "w20",
            tab_label="C26 - Gemini",
            agent="agy",
            terminal_id="term_662b294f8067c183",
            include_agent_session=False,
        )
        self.ops.set_caller("w20:p1")

        ctx = lanes.read_caller_context(ops=self.ops)
        self.assertEqual(
            ctx["controller"],
            {"agent": "agy", "kind": "terminal_id", "value": "agy:term_662b294f8067c183"},
        )
        self.assertEqual(lanes.short_controller(ctx["controller"]), "agy:662b294f")

        snap = lanes.read_snapshot(caller_pane_id="w20:p1", ops=self.ops)
        self.assertIsNotNone(snap)
        self.assertEqual(snap["controller_counts"], {"agy:term_662b294f8067c183": 1})

    def test_agy_pane_prefers_native_agent_session_when_herdr_provides_one(self):
        self.ops.add_pane(
            "w20",
            tab_label="C26 - Gemini",
            agent="agy",
            terminal_id="term_662b294f8067c183",
            session={"agent": "agy", "kind": "id", "value": "8fc2d644-8cd0-47aa-acf7-692e70246e0e"},
        )
        self.ops.set_caller("w20:p1")

        ctx = lanes.read_caller_context(ops=self.ops)
        self.assertEqual(
            ctx["controller"],
            {"agent": "agy", "kind": "id", "value": "8fc2d644-8cd0-47aa-acf7-692e70246e0e"},
        )
        self.assertEqual(lanes.short_controller(ctx["controller"]), "8fc2d644")

    def test_claude_without_agent_session_and_bare_shell_remain_rejected(self):
        self.ops.add_pane("w1", agent="claude", terminal_id="term_111", include_agent_session=False)
        self.ops.add_pane("w2", agent=None, terminal_id="term_222", include_agent_session=False)

        for pane_id in ("w1:p1", "w2:p1"):
            self.ops.set_caller(pane_id)
            with self.assertRaisesRegex(ValueError, "agent_session"):
                lanes.read_caller_context(ops=self.ops)

        snap = lanes.read_snapshot(ops=self.ops)
        self.assertEqual(snap["controller_counts"], {})

    def test_claude_and_agy_coexist_in_parallel_lanes_and_show_in_status(self):
        self.ops.add_pane(
            "w1",
            tab_label="C2 - workflow",
            agent="claude",
            session={"agent": "claude", "kind": "id", "value": "61902de8-0db2-4d2c-b2c8-8a397ceb9cf6"},
        )
        self.ops.add_pane(
            "w20",
            tab_label="C26 - Gemini",
            agent="agy",
            terminal_id="term_662b294f8067c183",
            include_agent_session=False,
        )

        self.ops.set_caller("w1:p1")
        code, claude_status = self.cli("status")
        self.assertEqual(code, 0, claude_status)
        self.assertIn("this lane: c2-workflow (tab w1:t1, session 61902de8", claude_status)

        self.ops.set_caller("w20:p1")
        code, agy_status = self.cli("status")
        self.assertEqual(code, 0, agy_status)
        self.assertIn("this lane: c26-gemini (tab w20:t1, session agy:662b294f", agy_status)
        self.assertIn("lane: c2-workflow\tfollow=absent\tunhandled=0\towner=w1:t1", agy_status)
        self.assertIn("lane: c26-gemini\tfollow=absent\tunhandled=0\towner=w20:t1\tagent=agy", agy_status)

    def test_switching_between_agy_and_claude_in_the_same_tab_recovers_the_lane(self):
        self.ops.add_pane(
            "w20",
            tab_label="C26 - Gemini",
            agent="agy",
            terminal_id="term_662b294f8067c183",
            include_agent_session=False,
        )
        self.ops.set_caller("w20:p1")
        self.assertEqual(lanes.resolve_context("example-repo", ops=self.ops)["lane"], "c26-gemini")

        # User exits agy and launches Claude in the same tab.
        self.ops.add_pane(
            "w20",
            tab_label="C26 - Gemini",
            agent="claude",
            terminal_id="term_662b294f8067c183",
            session={"agent": "claude", "kind": "id", "value": "aaaaaaaa-1111-2222-3333-444444444444"},
        )
        ctx = lanes.resolve_context("example-repo", ops=self.ops)
        self.assertEqual(ctx["lane"], "c26-gemini")
        self.assertEqual(ctx["source"], "recovered by tab")
        self.assertEqual(ctx["controller"]["agent"], "claude")

        # User later exits Claude and launches agy back in the same tab.
        self.ops.add_pane(
            "w20",
            tab_label="C26 - Gemini",
            agent="agy",
            terminal_id="term_662b294f8067c183",
            include_agent_session=False,
        )
        ctx = lanes.resolve_context("example-repo", ops=self.ops)
        self.assertEqual(ctx["lane"], "c26-gemini")
        self.assertEqual(ctx["source"], "recovered by tab")
        self.assertEqual(ctx["controller"]["agent"], "agy")

        # Exiting agy to a bare shell marks the lane owner absent.
        self.ops.add_pane(
            "w20",
            tab_label="C26 - Gemini",
            agent=None,
            terminal_id="term_662b294f8067c183",
            include_agent_session=False,
        )
        snap = lanes.read_snapshot(ops=self.ops)
        binding = registry.load()["tab_bindings"]["w20:t1"]
        self.assertFalse(lanes.owner_live(binding["controller"], snap))


class CrossCoordinatorMessageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=os.path.realpath(tempfile.gettempdir()))
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name) / "state"
        self.sessions = Path(temp.name) / ".claude" / "sessions"
        env = dict(os.environ)
        for key in ("HERDR_WORKSPACE_ID", "HERDR_TAB_ID", "HERDR_PANE_ID"):
            env.pop(key, None)
        env.update(
            HERDR_COORD_HOME=str(self.home),
            HERDR_COORD_REPO=str(Path(temp.name) / "example-repo"),
            CLAUDE_CONFIG_DIR=str(self.sessions.parent),
        )
        patch = mock.patch.dict(os.environ, env, clear=True)
        patch.start()
        self.addCleanup(patch.stop)
        self.ops = MultiAgentOps()
        self.ops.add_pane(
            "w1",
            tab_label="C2 - workflow",
            agent="claude",
            session={"agent": "claude", "kind": "id", "value": "61902de8-0db2-4d2c-b2c8-8a397ceb9cf6"},
        )
        self.ops.add_pane(
            "w20",
            tab_label="C26 - Gemini",
            agent="agy",
            terminal_id="term_662b294f8067c183",
            include_agent_session=False,
        )
        # Bind both lanes.
        self.ops.set_caller("w1:p1")
        lanes.resolve_context("example-repo", ops=self.ops)
        self.ops.set_caller("w20:p1")
        lanes.resolve_context("example-repo", ops=self.ops)

    def cli(self, *argv):
        with mock.patch.object(adapters, "herdr", side_effect=self.ops.herdr), \
                mock.patch.object(watch, "watcher_alive", return_value=True), \
                mock.patch.object(watch, "watcher_slow", return_value=False), \
                redirect_stdout(io.StringIO()) as output:
            code = herdr_coord.main(list(argv))
        return code, output.getvalue()

    def test_agy_and_claude_exchange_messages_through_follow_wake(self):
        # agy -> claude
        self.ops.set_caller("w20:p1")
        code, out = self.cli("message", "c2-workflow", "Bundle #3996 merged; please check C3.")
        self.assertEqual(code, 0, out)
        receipt = json.loads(out)
        self.assertEqual(receipt["state"], "sent")
        self.assertEqual(receipt["from_lane"], "c26-gemini")
        self.assertEqual(receipt["to_lane"], "c2-workflow")
        self.assertTrue(receipt["recipient_live"])
        self.assertFalse(receipt["recipient_follow"])
        self.assertIn("no live follow", receipt["warning"])
        seq = receipt["seq"]

        # Sender's own lane does NOT see its outgoing message.
        self.assertEqual(registry.read_events(0, lane="c26-gemini"), [])

        # Claude wakes on follow --wake --compact and reads the full message.
        self.ops.set_caller("w1:p1")
        code, wake_out = self.cli("follow", "--wake", "--compact", "--interval", "0.01")
        self.assertEqual(code, 0, wake_out)
        compact = json.loads(wake_out.strip())
        self.assertEqual(
            compact,
            {
                "seq": seq,
                "kind": "lane_message",
                "lane": "c2-workflow",
                "from_lane": "c26-gemini",
                "to_lane": "c2-workflow",
                "detail": True,
            },
        )
        code, ev_out = self.cli("event", str(seq))
        self.assertEqual(code, 0, ev_out)
        event = json.loads(ev_out)
        self.assertEqual(event["payload"]["text"], "Bundle #3996 merged; please check C3.")
        self.assertEqual(event["payload"]["from_agent"], "agy")
        self.assertIsNone(watch._notification(event))

        self.assertEqual(self.cli("ack", str(seq))[0], 0)

        # Claude -> agy reply
        code, reply_out = self.cli("message", "c26-gemini", "Got it, C3 notified.")
        self.assertEqual(code, 0, reply_out)
        reply_seq = json.loads(reply_out)["seq"]

        # agy wakes on Claude's reply and reads it.
        self.ops.set_caller("w20:p1")
        code, agy_wake = self.cli("follow", "--wake", "--compact", "--interval", "0.01")
        self.assertEqual(code, 0, agy_wake)
        self.assertEqual(json.loads(agy_wake.strip())["seq"], reply_seq)
        code, agy_ev = self.cli("event", str(reply_seq))
        self.assertEqual(code, 0, agy_ev)
        self.assertEqual(json.loads(agy_ev)["payload"]["from_agent"], "claude")
        self.assertEqual(json.loads(agy_ev)["payload"]["text"], "Got it, C3 notified.")
        self.assertEqual(self.cli("ack", str(reply_seq))[0], 0)

    def test_message_refuses_unknown_self_empty_legacy_and_offline_lanes(self):
        self.ops.set_caller("w20:p1")
        for args, expected in (
            (("message", "no-such-lane", "hello"), "Unknown lane"),
            (("message", "c26-gemini", "hello"), "own lane"),
            (("message", "c2-workflow", "   "), "must not be empty"),
            (("message", "c2-workflow", "hello", "--legacy"), "cannot run with --legacy"),
        ):
            with self.subTest(args=args):
                code, out = self.cli(*args)
                self.assertEqual(code, 1, out)
                self.assertEqual(json.loads(out)["state"], "refused")
                self.assertIn(expected, json.loads(out)["detail"])

        # Closing c2-workflow's pane causes message to refuse instead of wedging a dead lane.
        del self.ops.panes["w1:p1"]
        del self.ops.tabs["w1:t1"]
        code, out = self.cli("message", "c2-workflow", "hello?")
        self.assertEqual(code, 1, out)
        self.assertEqual(json.loads(out)["state"], "refused")
        self.assertIn("no live coordinator", json.loads(out)["detail"])

    def test_message_succeeds_with_warning_when_snapshot_unavailable(self):
        self.ops.set_caller("w20:p1")
        with mock.patch.object(lanes, "read_snapshot", return_value=None):
            result = actions.message("c2-workflow", "ping", lane="c26-gemini", ops=self.ops)
        self.assertEqual(result["state"], "sent")
        self.assertNotIn("recipient_live", result)
        self.assertIn("snapshot unavailable", result["warning"])


class StructuralFixesTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=os.path.realpath(tempfile.gettempdir()))
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / "example-repo"
        self.repo.mkdir()
        self.home = self.root / "state"
        env = dict(os.environ)
        for key in ("HERDR_WORKSPACE_ID", "HERDR_TAB_ID", "HERDR_PANE_ID"):
            env.pop(key, None)
        env.update(HERDR_COORD_HOME=str(self.home), HERDR_COORD_REPO=str(self.repo))
        patch = mock.patch.dict(os.environ, env, clear=True)
        patch.start()
        self.addCleanup(patch.stop)

    def test_start_adhoc_enforces_shared_worker_cap(self):
        import start

        registry.update(lambda doc: (
            doc["config"].update(cap=2),
            doc["workers"].update({
                "w1": {"worker_id": "w1", "adhoc": True, "state": "running", "lane": "c2"},
                "w2": {"worker_id": "w2", "issue": 10, "state": "in_tool", "lane": "c2"},
            }),
        ))
        with self.assertRaisesRegex(start.StartError, r"worker cap reached \(2/2 active\)"):
            start.start_adhoc(str(self.repo), "extra task", lane="c2", caller_pane_id="w1:p1")

        # Settling one ad-hoc worker frees its slot.
        registry.update(lambda doc: doc["workers"]["w1"].update(state="ended_without_proof"))
        self.assertEqual(start._slots(registry.load()), 1)
        self.assertTrue(start._has_slot(registry.load()))

    def test_default_base_fetches_origin_main_and_honors_explicit_base(self):
        import start

        calls = []

        class GitOps:
            def __init__(self, has_origin_main=True):
                self.has_origin_main = has_origin_main

            def git(self, *args, **kwargs):
                calls.append(args)
                if args == ("fetch", "origin", "main"):
                    return adapters.CommandResult(True, 0, "", "")
                if args == ("rev-parse", "--verify", "--quiet", "refs/remotes/origin/main"):
                    return adapters.CommandResult(self.has_origin_main, 0 if self.has_origin_main else 1, "", "")
                raise AssertionError(f"unexpected git: {args}")

        self.assertEqual(start._default_base(str(self.repo), GitOps(True)), ["origin/main"])
        self.assertEqual(calls, [
            ("fetch", "origin", "main"),
            ("rev-parse", "--verify", "--quiet", "refs/remotes/origin/main"),
        ])

        calls.clear()
        self.assertEqual(start._default_base(str(self.repo), GitOps(False)), [])


if __name__ == "__main__":
    unittest.main()
