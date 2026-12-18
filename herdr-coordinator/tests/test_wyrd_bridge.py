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

import adapters
import herdr_coord
import lanes
import registry
import watch
import wyrd_bridge


class FakeWyrdOps:
    """In-memory Wyrd + Herdr adapter for deterministic bridge tests."""

    def __init__(self):
        self.items = []
        self.cards = []
        self.pull_error = None
        self.send_error = None
        self.calls = []
        self.tabs = {}
        self.panes = {}
        self.workspaces = {}

    def add_lane_pane(self, workspace_id, *, tab_label, agent="agy", session=None):
        tab_id = f"{workspace_id}:t1"
        pane_id = f"{workspace_id}:p1"
        self.workspaces[workspace_id] = {"workspace_id": workspace_id, "label": "example-repo"}
        self.tabs[tab_id] = {"tab_id": tab_id, "workspace_id": workspace_id, "label": tab_label}
        pane = {
            "pane_id": pane_id,
            "tab_id": tab_id,
            "workspace_id": workspace_id,
            "terminal_id": f"term_{workspace_id}11223344",
            "agent": agent,
            "agent_status": "working",
        }
        if session is not None:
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
        if args[:2] == ("tab", "get"):
            data = {"result": {"tab": dict(self.tabs[args[2]])}}
        elif args[:2] == ("pane", "get"):
            data = {"result": {"pane": dict(self.panes[args[2]])}}
        elif args[:2] == ("workspace", "get"):
            data = {"result": {"workspace": dict(self.workspaces[args[2]])}}
        elif args == ("tab", "list"):
            data = {"result": {"tabs": [dict(t) for t in self.tabs.values()]}}
        elif args == ("pane", "list"):
            data = {"result": {"panes": [dict(p) for p in self.panes.values()]}}
        else:
            raise AssertionError(f"unexpected herdr call: {args}")
        return adapters.CommandResult(True, 0, json.dumps(data), "", data)

    def wyrd(self, *args, timeout=None):
        self.calls.append(args)
        if args[0] == "pull":
            if self.pull_error is not None:
                if isinstance(self.pull_error, Exception):
                    raise self.pull_error
                return self.pull_error
            data = {"ok": True, "items": list(self.items)}
            return adapters.CommandResult(True, 0, json.dumps(data), "", data)
        if args[0] == "cards":
            data = {"ok": True, "cards": list(self.cards)}
            return adapters.CommandResult(True, 0, json.dumps(data), "", data)
        if args[0] == "send":
            if self.send_error is not None:
                if isinstance(self.send_error, Exception):
                    raise self.send_error
                return self.send_error
            data = {"ok": True, "id": f"msg_{len(self.calls)}"}
            return adapters.CommandResult(True, 0, json.dumps(data), "", data)
        raise AssertionError(f"unexpected wyrd call: {args}")


class WyrdBridgeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=os.path.realpath(tempfile.gettempdir()))
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.home = self.root / "state"
        env = dict(os.environ)
        for key in ("HERDR_WORKSPACE_ID", "HERDR_TAB_ID", "HERDR_PANE_ID"):
            env.pop(key, None)
        env.update(HERDR_COORD_HOME=str(self.home), HERDR_COORD_REPO=str(self.root / "example-repo"))
        patch = mock.patch.dict(os.environ, env, clear=True)
        patch.start()
        self.addCleanup(patch.stop)
        self.ops = FakeWyrdOps()
        self.ops.add_lane_pane("w20", tab_label="C26 - Gemini", agent="agy")
        self.ops.add_lane_pane(
            "w22",
            tab_label="C22 - Journey",
            agent="claude",
            session={"agent": "claude", "kind": "id", "value": "c22-uuid-1111"},
        )
        self.ops.set_caller("w20:p1")
        lanes.resolve_context("example-repo", ops=self.ops)
        self.ops.set_caller("w22:p1")
        lanes.resolve_context("example-repo", ops=self.ops)

    def cli(self, *argv):
        with mock.patch.object(adapters, "herdr", side_effect=self.ops.herdr), \
                mock.patch.object(adapters, "wyrd", side_effect=self.ops.wyrd), \
                mock.patch.object(watch, "watcher_alive", return_value=True), \
                mock.patch.object(watch, "watcher_slow", return_value=False), \
                redirect_stdout(io.StringIO()) as output:
            code = herdr_coord.main(list(argv))
        return code, output.getvalue()

    def configure(self, lane="c26-gemini", employees="teammate-a,teammate-b", poll_seconds="60"):
        self.ops.set_caller("w20:p1")
        self.assertEqual(self.cli("config", "set", "wyrd_lane", lane)[0], 0)
        self.assertEqual(self.cli("config", "set", "wyrd_employees", employees)[0], 0)
        self.assertEqual(self.cli("config", "set", "wyrd_poll_seconds", poll_seconds)[0], 0)

    def test_config_validation_for_wyrd_keys(self):
        self.assertEqual(wyrd_bridge.config_value("wyrd_lane", "C26-Gemini"), "c26-gemini")
        self.assertEqual(wyrd_bridge.config_value("wyrd_lane", ""), "")
        self.assertEqual(wyrd_bridge.config_value("wyrd_employees", "Teammate-A, teammate-b; teammate-a"), ["teammate-a", "teammate-b"])
        self.assertEqual(wyrd_bridge.config_value("wyrd_employees", '["teammate-a", "teammate-b"]'), ["teammate-a", "teammate-b"])
        self.assertEqual(wyrd_bridge.config_value("wyrd_employees", ""), [])
        self.assertEqual(wyrd_bridge.config_value("wyrd_poll_seconds", "30"), 30.0)
        for key, bad in (
            ("wyrd_lane", "bad lane!"),
            ("wyrd_employees", "bad employee!"),
            ("wyrd_employees", "[not json"),
            ("wyrd_poll_seconds", "5"),
            ("wyrd_poll_seconds", "nan"),
        ):
            with self.subTest(key=key, bad=bad), self.assertRaises(ValueError):
                wyrd_bridge.config_value(key, bad)

    def test_disabled_when_unconfigured_makes_no_wyrd_calls(self):
        self.assertEqual(wyrd_bridge.poll(ops=self.ops, now=1000.0), {"state": "disabled"})
        self.assertEqual(self.ops.calls, [])

    def test_bootstrap_bookmarks_tip_without_replaying_old_messages_or_cards(self):
        self.configure()
        self.ops.items = [
            {
                "id": "ev_old",
                "cursor": "1797370000000|emp-teammate-a:teammate-a|ev_old|old",
                "employee": "teammate-a",
                "employee_name": "TeammateA",
                "kind": "reply",
                "at": "2026-12-15T20:00:00.000Z",
                "subject": "Old report",
                "text": "Historical email.",
            }
        ]
        self.ops.cards = [{"id": "card_old", "employee": "teammate-a", "kind": "email", "title": "Old draft"}]

        res = wyrd_bridge.poll(ops=self.ops, now=1000.0)
        self.assertEqual(res, {"state": "bootstrapped", "messages": 0, "cards": 0})
        self.assertEqual(registry.read_events(0, lane="c26-gemini"), [])
        # Respects poll cadence before next poll.
        self.assertEqual(wyrd_bridge.poll(ops=self.ops, now=1030.0), {"state": "skipped"})

        # Next poll uses --since <cursor> and --no-save-cursor; old item is deduped, new item emits.
        self.ops.items.insert(0, {
            "id": "ev_new",
            "cursor": "1797370600000|emp-teammate-b:teammate-b|ev_new|new",
            "employee": "teammate-b",
            "employee_name": "TeammateB",
            "kind": "reply",
            "at": "2026-12-15T21:10:00.000Z",
            "subject": "Broken sitemap on example-app.co",
            "text": "sitemap.xml returns 500.",
        })
        self.ops.items.insert(0, {
            "id": "ev_other_emp",
            "cursor": "1797370700000|emp-other:bob|ev_other|other",
            "employee": "bob",
            "kind": "reply",
            "at": "2026-12-15T21:11:00.000Z",
            "subject": "Ignored employee",
            "text": "Not in allowlist.",
        })
        self.ops.cards.append({"id": "card_new", "employee": "teammate-a", "kind": "email", "title": "Send tester invite"})

        res = wyrd_bridge.poll(ops=self.ops, now=1060.0)
        self.assertEqual(res, {"state": "polled", "messages": 1, "cards": 1})
        pull_calls = [call for call in self.ops.calls if call[0] == "pull"]
        self.assertIn("--no-save-cursor", pull_calls[-1])
        self.assertIn("--since", pull_calls[-1])
        self.assertIn("1797370000000|emp-teammate-a:teammate-a|ev_old|old", pull_calls[-1])

        # c26-gemini wakes via follow --wake --compact on both wyrd_message and wyrd_card.
        self.ops.set_caller("w20:p1")
        code, wake_out = self.cli("follow", "--wake", "--compact", "--interval", "0.01")
        self.assertEqual(code, 0, wake_out)
        lines = [json.loads(line) for line in wake_out.splitlines()]
        self.assertEqual([line["kind"] for line in lines], ["wyrd_message", "wyrd_card"])
        self.assertEqual(lines[0]["employee"], "teammate-b")
        self.assertTrue(lines[0]["detail"])
        self.assertEqual(lines[1]["card_id"], "card_new")

        # Full event carries untrusted-data boundary metadata.
        code, ev_out = self.cli("event", str(lines[0]["seq"]))
        self.assertEqual(code, 0, ev_out)
        event = json.loads(ev_out)
        self.assertEqual(event["payload"]["trust"], "external_employee")
        self.assertIn("merge", event["payload"]["never_authorizes"])
        self.assertEqual(event["payload"]["routed_via"], "default")
        self.assertEqual(event["payload"]["text"], "sitemap.xml returns 500.")

        # Re-polling the same items emits nothing (idempotent dedupe).
        res = wyrd_bridge.poll(ops=self.ops, now=1120.0)
        self.assertEqual(res, {"state": "polled", "messages": 0, "cards": 0})

    def test_thread_reply_routes_back_to_live_asking_lane_and_falls_back_when_closed(self):
        self.configure()
        wyrd_bridge.poll(ops=self.ops, now=1000.0)  # bootstrap

        # c22-journey asks TeammateA about a portal bug.
        attachment = self.root / "repro.txt"
        attachment.write_text("steps", encoding="utf-8")
        self.ops.set_caller("w22:p1")
        code, send_out = self.cli(
            "wyrd-send", "teammate-a", "Can you share the exact URL?",
            "--subject", "Carolyn portal bug",
            "--file", str(attachment),
            "--wake", "now",
        )
        self.assertEqual(code, 0, send_out)
        receipt = json.loads(send_out)
        self.assertEqual((receipt["state"], receipt["from_lane"], receipt["wake"]), ("sent", "c22-journey", "now"))
        send_call = next(call for call in self.ops.calls if call[0] == "send")
        self.assertIn("--from", send_call)
        self.assertIn("c22-journey", send_call)
        self.assertIn("--wake", send_call)
        self.assertIn("now", send_call)
        self.assertNotIn("--allow-redacted", send_call)

        # TeammateA replies to that subject -> routed directly to live c22-journey (not c26-gemini).
        self.ops.items = [{
            "id": "ev_reply_1",
            "cursor": "1797371000000|emp-teammate-a:teammate-a|ev_reply_1|r1",
            "employee": "teammate-a",
            "employee_name": "TeammateA",
            "kind": "reply",
            "at": "2026-12-15T21:20:00.000Z",
            "subject": "Re: Re: Carolyn portal bug",
            "text": "Here is the URL.",
        }]
        res = wyrd_bridge.poll(ops=self.ops, now=1060.0)
        self.assertEqual(res["messages"], 1)
        c22_events = [e for e in registry.read_events(0, lane="c22-journey") if e["kind"] == "wyrd_message"]
        c26_events = [e for e in registry.read_events(0, lane="c26-gemini") if e["kind"] == "wyrd_message"]
        self.assertEqual(len(c22_events), 1)
        self.assertEqual(c22_events[0]["payload"]["routed_via"], "thread")
        self.assertEqual(c26_events, [])

        # Now close c22-journey's pane -> a later reply falls back to default wyrd_lane (c26-gemini).
        del self.ops.panes["w22:p1"]
        del self.ops.tabs["w22:t1"]
        self.ops.items.insert(0, {
            "id": "ev_reply_2",
            "cursor": "1797371100000|emp-teammate-a:teammate-a|ev_reply_2|r2",
            "employee": "teammate-a",
            "employee_name": "TeammateA",
            "kind": "reply",
            "at": "2026-12-15T21:25:00.000Z",
            "subject": "Re: Carolyn portal bug",
            "text": "Follow-up screenshot.",
        })
        res = wyrd_bridge.poll(ops=self.ops, now=1120.0)
        self.assertEqual(res["messages"], 1)
        c26_events = [e for e in registry.read_events(0, lane="c26-gemini") if e["kind"] == "wyrd_message"]
        self.assertEqual(len(c26_events), 1)
        self.assertEqual(c26_events[0]["payload"]["id"], "ev_reply_2")
        self.assertEqual(c26_events[0]["payload"]["routed_via"], "default")

    def test_wyrd_send_refuses_unconfigured_non_allowlisted_empty_missing_file_and_legacy(self):
        self.ops.set_caller("w20:p1")
        # Unconfigured allowlist
        code, out = self.cli("wyrd-send", "teammate-a", "hi")
        self.assertEqual(code, 1)
        self.assertIn("wyrd_employees is not configured", json.loads(out)["detail"])

        self.configure()
        for args, expected in (
            (("wyrd-send", "stranger", "hi"), "not in wyrd_employees"),
            (("wyrd-send", "teammate-a", "   "), "must not be empty"),
            (("wyrd-send", "teammate-a", "hi", "--file", "/nonexistent/nope.txt"), "Attachment file not found"),
            (("wyrd-send", "teammate-a", "hi", "--legacy"), "cannot run with --legacy"),
        ):
            with self.subTest(args=args):
                code, out = self.cli(*args)
                self.assertEqual(code, 1, out)
                self.assertEqual(json.loads(out)["state"], "refused")
                self.assertIn(expected, json.loads(out)["detail"])

    def test_poll_failure_backs_off_exponentially_and_never_breaks_watcher(self):
        self.configure(poll_seconds="60")
        self.ops.pull_error = adapters.CommandResult(False, 1, "", "network unreachable", None, "command_failed", "network unreachable")

        r1 = wyrd_bridge.poll(ops=self.ops, now=1000.0)
        self.assertEqual((r1["state"], r1["failures"]), ("failed", 1))
        self.assertEqual(registry.load()["wyrd"]["next_poll_at"], 1060.0)  # 60 * 2^0

        r2 = wyrd_bridge.poll(ops=self.ops, now=1060.0)
        self.assertEqual((r2["state"], r2["failures"]), ("failed", 2))
        self.assertEqual(registry.load()["wyrd"]["next_poll_at"], 1180.0)  # + 60 * 2^1

        r3 = wyrd_bridge.poll(ops=self.ops, now=1180.0)
        self.assertEqual((r3["state"], r3["failures"]), ("failed", 3))
        self.assertEqual(registry.load()["wyrd"]["next_poll_at"], 1420.0)  # + 60 * 2^2

        r4 = wyrd_bridge.poll(ops=self.ops, now=1420.0)
        self.assertEqual((r4["state"], r4["failures"]), ("failed", 4))
        self.assertEqual(registry.load()["wyrd"]["next_poll_at"], 1720.0)  # capped at 300s

        # Recovery resets failure count and restores normal cadence.
        self.ops.pull_error = None
        ok = wyrd_bridge.poll(ops=self.ops, now=1720.0)
        self.assertEqual(ok["state"], "bootstrapped")
        self.assertEqual(registry.load()["wyrd"]["consecutive_failures"], 0)
        self.assertEqual(registry.load()["wyrd"]["next_poll_at"], 1780.0)


if __name__ == "__main__":
    unittest.main()
