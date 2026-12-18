import sys
sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[1] / "scripts"))
for key in ("HERDR_WORKSPACE_ID", "HERDR_TAB_ID", "HERDR_PANE_ID"):
    __import__("os").environ.pop(key, None)  # a suite run inside herdr must not resolve a real lane

import copy
from contextlib import contextmanager
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest import mock

import actions
import adapters
import herdr_coord
import lanes
import registry
import start
import transcript
from test_start import herdr_identity


FIXTURES = Path(__file__).parent / "fixtures"
RECORDS = [json.loads(line) for line in (FIXTURES / "session-probe-full.jsonl").read_text(encoding="utf-8").splitlines()]
PROMPT = next(r for r in RECORDS if r.get("type") == "user" and isinstance(r.get("message", {}).get("content"), str))
END = next(r for r in RECORDS if r.get("type") == "assistant" and r.get("message", {}).get("stop_reason") == "end_turn")
# A queue time with a fraction finer than the transcript's millisecond: a prompt typed in the same
# millisecond is stamped earlier than the queue's own clock reading.
PINNED_QUEUED_AT = 1764700000.1234567
TOOL = next(r for r in RECORDS if r.get("message", {}).get("stop_reason") == "tool_use" and any(
    b.get("type") == "tool_use" for b in r["message"]["content"]))
TOOL_ID = next(b["id"] for b in TOOL["message"]["content"] if b.get("type") == "tool_use")
RESULT = next(r for r in RECORDS if isinstance(r.get("message", {}).get("content"), list) and any(
    b.get("tool_use_id") == TOOL_ID for b in r["message"]["content"]))
ASK = next(r for r in RECORDS if isinstance(r.get("message", {}).get("content"), list) and any(
    b.get("name") == "AskUserQuestion" for b in r["message"]["content"]))
ASK_ID = next(b["id"] for b in ASK["message"]["content"] if b.get("name") == "AskUserQuestion")
ANSWER = next(r for r in RECORDS if isinstance(r.get("message", {}).get("content"), list) and any(
    b.get("tool_use_id") == ASK_ID for b in r["message"]["content"]))
QUOTA = next(json.loads(line) for line in (FIXTURES / "api-error-429-sequence.jsonl").read_text(encoding="utf-8").splitlines()
             if json.loads(line).get("apiErrorStatus") == 429)
AGENTS = {
    state: json.loads((FIXTURES / f"herdr-agent-get-{name}.json").read_bytes())["result"]["agent"]
    for state, name in (("idle", "idle"), ("done", "after-prompt-done"), ("blocked", "blocked-question"),
                        ("working", "working"), ("done_form", "done-form-open"))
}


def success(data=None):
    return adapters.CommandResult(True, 0, "", "", data)


class FakeOps:
    """Real producer shapes, with all external effects kept in a temp directory."""

    def __init__(self, projects):
        self.projects_root = projects
        (projects / "project").mkdir(parents=True)
        self.reachable = True
        self.calls = []
        self.sessions = {}
        self.statuses = {}
        # Hand-written form: no pending AskUserQuestion screen was captured.
        self.visible = "Probe question: pick A or B?\n1. A\n2. B\n3. Type something."
        self.confirm = True
        self.error = None
        self.send_results = {}
        self.form_text = "1"
        self.sends = []
        self.start_calls = []
        self.fresh_panes = None
        self.fresh_session_ids = True
        self.notifications = []
        self.verify_calls = []
        self.workspace_labels = {}
        self.workspace_worktrees = {}
        self.tab_labels = {}
        self.renames = []
        self.rename_results = {}
        self.verdict = {"state": "ended_without_proof", "pr": None, "url": None,
                        "no_ci": False, "overdue": False, "detail": "no proof", "final_message": "Please advise"}

    def path(self, session):
        return self.projects_root / "project" / f"{session}.jsonl"

    def write(self, session, records, *, append=False):
        with self.path(session).open("a" if append else "w", encoding="utf-8") as handle:
            for record in records:
                handle.write(json.dumps(copy.deepcopy(record)) + "\n")

    def herdr_reachable(self):
        return self.reachable

    def herdr(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if self.fresh_panes is not None and args[:2] == ("pane", "split"):
            assert args[2] in self.fresh_panes.values()
            pane = f"pane-{sum(call[:2] == ('pane', 'split') for call, _ in self.calls) + 1}"
            return success({"result": {"pane": {"pane_id": pane}}})
        if self.fresh_panes is not None and args[:2] == ("pane", "close"):
            name = next((name for name, pane in self.fresh_panes.items() if pane == args[2]), None)
            if name is not None:  # a pane whose agent never started holds no session
                del self.fresh_panes[name]
                del self.sessions[name]
            return success()
        if args[:2] == ("tab", "rename"):
            self.renames.append(args)
            result = self.rename_results.get(args[3], success())
            if result.ok:
                self.tab_labels[args[2]] = args[3]
            return result
        if args[:2] == ("tab", "get") and args[2] in self.tab_labels:
            data = json.loads((FIXTURES / "herdr-tab-get.json").read_text(encoding="utf-8"))
            data["result"]["tab"].update(tab_id=args[2], label=self.tab_labels[args[2]])
            return success(data)
        if args[:2] in {("tab", "get"), ("pane", "get"), ("tab", "list"), ("pane", "list")}:
            return herdr_identity(*args, **kwargs)
        if args[:2] == ("pane", "process-info"):
            return success({"result": {"process_info": {"pane_id": args[2], "foreground_processes": [{"name": "claude.exe", "pid": os.getpid()}]}}})
        if args[:2] in {("workspace", "get"), ("workspace", "rename")}:
            assert 0 < kwargs["timeout"] <= start.COMMAND_TIMEOUT
            if args[1] == "get":
                data = json.loads((FIXTURES / "herdr-workspace-get-main.json").read_text(encoding="utf-8"))
                data["result"]["workspace"]["label"] = self.workspace_labels[args[2]]
                if args[2] in self.workspace_worktrees:
                    data["result"]["workspace"]["worktree"] = self.workspace_worktrees[args[2]]
                return success(data)
            self.renames.append(args)
            result = self.rename_results.get(args[3], success())
            if result.ok:
                self.workspace_labels[args[2]] = args[3]
            return result
        if args[:2] == ("notification", "show"):
            self.notifications.append(args)
            return success()
        name = args[2]
        session = self.sessions.get(name)
        if args[:2] == ("agent", "get"):
            if self.fresh_panes is not None and name not in self.fresh_panes:
                return adapters.CommandResult(False, 1, "", "", error_code="agent_not_found")
            state = self.statuses.get(name, "idle")
            agent = copy.deepcopy(AGENTS[state])
            agent["name"] = name
            if self.fresh_panes is not None:
                agent.update(pane_id=self.fresh_panes[name], workspace_id="workspace-1")
            registered = next((worker for worker in registry.load()["workers"].values() if worker.get("agent_name") == name), {})
            agent["cwd"] = registered.get("worktree_path")
            if session:
                agent["agent_session"] = {"value": session}
            else:
                agent.pop("agent_session", None)
            return success({"result": {"agent": agent}})
        if args[:2] == ("agent", "read"):
            return adapters.CommandResult(True, 0, self.visible, "")
        if args[:2] == ("agent", "start"):
            self.start_calls.append(args)
            if self.error:
                return adapters.CommandResult(False, None, "", "", error_code=self.error, error_message=self.error)
            if self.fresh_panes is not None:
                self.fresh_panes[name] = args[args.index("--pane") + 1]
                self.sessions[name] = f"session-{len(self.start_calls) + 1}" if self.fresh_session_ids else None
            return success()
        if args[:2] in {("agent", "prompt"), ("agent", "send-keys"), ("pane", "send-text")}:
            self.sends.append(args)
            # Assert the ordering at the actual send boundary, not after the fact.
            assert any(a.get("last_send") == list(args) and a["status"] == "delivery_unknown"
                       for a in registry.load()["actions"].values())
            if args[:2] in self.send_results:
                result = self.send_results[args[:2]]
                if isinstance(result, Exception):
                    raise result
                return result
            if self.error:
                return adapters.CommandResult(False, None, "", "", error_code=self.error, error_message=self.error)
            if self.confirm and args[1] == "prompt":
                record = copy.deepcopy(PROMPT)
                record["message"]["content"] = args[3]
                self.write(session, [record], append=True)
                self.statuses[name] = "idle"
            if self.confirm and args[1] == "send-keys" and args[3] == "enter":
                answer = copy.deepcopy(ANSWER)
                value = "A" if self.form_text == "1" else self.form_text
                title = ASK["message"]["content"][0]["input"]["questions"][0]["question"]
                answer["toolUseResult"]["answers"] = {title: value}
                self.write(session, [ASK, answer], append=True)
                self.statuses[name] = "idle"
            return success()
        raise AssertionError(f"Unexpected external operation: {args!r}")

    def verify_done(self, worker, **kwargs):
        self.verify_calls.append((worker, kwargs))
        return dict(self.verdict)


class ActionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.path.realpath(tempfile.gettempdir()))
        self.addCleanup(self.temp.cleanup)
        self.sessions = Path(self.temp.name) / ".claude" / "sessions"
        environment = dict(os.environ, HERDR_COORD_HOME=str(Path(self.temp.name) / "home"),
                           CLAUDE_CONFIG_DIR=str(self.sessions.parent))
        for key in ("HERDR_WORKSPACE_ID", "HERDR_TAB_ID", "HERDR_PANE_ID"):
            environment.pop(key, None)
        self.env = mock.patch.dict(os.environ, environment, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        # Never spawn a real detached watcher from a test (test_watcher_guard covers this path).
        no_watcher = mock.patch.object(herdr_coord, "_ensure_watcher", return_value=None)
        no_watcher.start()
        self.addCleanup(no_watcher.stop)
        self.ops = FakeOps(Path(self.temp.name) / "projects")
        self.agent_inventory = success({"result": {"agents": []}})

        def herdr(*args, **kwargs):
            if args == ("agent", "list"):
                return self.agent_inventory
            return herdr_identity(*args, **kwargs)

        identity = mock.patch.object(adapters, "herdr", side_effect=herdr)
        self.herdr = identity.start()
        self.addCleanup(identity.stop)
        self.worker = self.add_worker()

    def add_worker(self, name="worker", state="running", session="session-1", issue=1):
        worker = {"worker_id": name, "agent_name": name, "issue": issue, "state": state,
                  "state_token": f"{name}-state",
                  "session_id": session, "pane_id": "pane-1", "workspace_id": "workspace-1",
                  "worktree_path": self.temp.name, "repo_path": self.temp.name, "branch": "issue/1",
                  "entry_command": "ce-work", "entry_args": "#1", "phase": "mode_checked",
                  "last_growth_at": 100, "transcript_offset": 0}
        registry.update(lambda doc: doc["workers"].update({name: worker}))
        self.ops.sessions[name] = session
        if session:
            self.ops.write(session, [PROMPT])
        return worker

    def set_state(self, state, **fields):
        registry.update(lambda doc: doc["workers"]["worker"].update(state=state, **fields))

    def _fresh_fixture(self, session="session-1", *, pending=True, contents=None, closing=None, prior=None):
        root = Path(self.temp.name) / "handoffs"
        os.environ["HERDR_COORD_HANDOFFS"] = str(root)
        state_path = root / ".state" / f"{session}.json"
        state_path.parent.mkdir(parents=True, exist_ok=True)
        note = root / f"{session}.md"
        if contents == "missing":
            note.unlink(missing_ok=True)
        else:
            note.write_text(contents or "\n".join(f"## {heading}" for heading in (
                "Decisions", "Drew’s answers", "Tried and failed", "Open questions",
                "Verification state", "Pending stage", "Next check")), encoding="utf-8")
        state = dict(prior or {})
        if pending:
            state["pending"] = {"skill": "ce-work", "note_path": str(note), "refused_at": "2026-12-10T12:00:00Z"}
        state_path.write_text(json.dumps(state), encoding="utf-8")
        final = copy.deepcopy(END)
        final["message"]["content"] = [{"type": "text", "text": closing or f"Handoff saved.\n\n```\n/ce-handoff resume {note}\n```"}]
        self.ops.write(session, [PROMPT, final])
        if self.ops.fresh_panes is None:
            self.ops.fresh_panes = {"worker": "pane-1"}
        self.set_state("ended_without_proof")
        return note

    @contextmanager
    def _fresh_worktree(self, *, dirty=False, ahead=False, upstream=True, pr_state="OPEN"):
        def command(worker, *args):
            self.assertEqual(worker["worktree_path"], self.temp.name)
            if args == ("git", "--no-optional-locks", "status", "--porcelain",
                        "--untracked-files=normal", "--ignore-submodules=none"):
                return subprocess.CompletedProcess(args, 0, "?? untracked\n" if dirty else "", "")
            if args == ("git", "rev-list", "--count", "@{upstream}..HEAD"):
                return subprocess.CompletedProcess(args, 0 if upstream else 128, "1\n" if ahead else "0\n", "")
            self.assertEqual(args, ("gh", "pr", "view", "--json", "number,headRefOid,state"))
            if pr_state is None:
                return subprocess.CompletedProcess(args, 1, "", 'no pull requests found for branch "issue/1"')
            return subprocess.CompletedProcess(args, 0, json.dumps({"number": 9, "headRefOid": "pr-head", "state": pr_state}), "")

        with mock.patch.object(actions, "_fresh_command", side_effect=command, create=True) as run, \
                mock.patch.object(start, "_start_owner", return_value={"pid": os.getpid(), "started_at": "test"}):
            yield run

    def test_fresh_refuses_before_split_or_send(self):
        unrelated = Path(self.temp.name) / "unbound.md"
        for case, fixture, worktree, worker, options, expected in (
            ("missing note", {"contents": "missing"}, {}, {}, {}, "missing or lacks"),
            ("incomplete note", {"contents": "## Decisions\n## Tried and failed\n## Verification state\n## Next check"},
             {}, {}, {}, "these headings: Pending stage"),
            ("unbound note", {"pending": False}, {}, {}, {}, "fresh --prepare"),
            ("wrong path", {}, {}, {}, {}, "bound handoff note"),
            ("dirty", {}, {"dirty": True}, {}, {}, "clean worktree"),
            ("mid-turn", {}, {}, {"state": "running"}, {}, "running"),
            ("stale token", {}, {}, {}, {"state_token": "stale"}, "Stale"),
            ("other lane", {}, {}, {"lane": "seo"}, {}, "lane seo"),
        ):
            with self.subTest(case=case):
                note = self._fresh_fixture(**fixture)
                if case == "wrong path":
                    unrelated.write_text(note.read_text(encoding="utf-8"), encoding="utf-8")
                    final = copy.deepcopy(END)
                    final["message"]["content"] = [{"type": "text", "text": f"/ce-handoff resume {unrelated}"}]
                    self.ops.write("session-1", [PROMPT, final], append=True)
                self.set_state(worker.get("state", "ended_without_proof"), lane=worker.get("lane", "main"))
                with self._fresh_worktree(**worktree), self.assertRaisesRegex(actions.ActionError, expected):
                    actions.fresh("worker", lane="main", ops=self.ops, **options)
                self.assertFalse(self.ops.start_calls)
                self.assertFalse(self.ops.sends)
                self.assertFalse(any(args[:2] == ("pane", "split") for args, _ in self.ops.calls))
                self.assertFalse(registry.load()["actions"])

    def test_fresh_accepts_a_note_without_optional_headings(self):
        # C4, 12-13: ce-handoff's own sections, with only the two fresh needs.
        self._fresh_fixture(contents="## Root cause\n## Fix\n## Tests\n## Verification state\n## Pending stages\n"
                                     "## Machine-local evidence")
        with self._fresh_worktree():
            self.assertEqual(actions.fresh("worker", ops=self.ops)["state"], "delivered")

    def test_fresh_records_unpushed_commits_and_preserves_the_pr_head(self):
        self._fresh_fixture()
        with self._fresh_worktree(ahead=True):
            result = actions.fresh("worker", ops=self.ops)
        self.assertEqual(result["state"], "delivered")
        action = registry.load()["actions"][result["id"]]
        self.assertEqual(action["unpushed_commits"], 1)
        self.assertEqual(action["fresh_from_pr"], {"number": 9, "head_sha": "pr-head"})

    def test_fresh_without_an_upstream_records_a_null_unpushed_count(self):
        self._fresh_fixture()
        with self._fresh_worktree(upstream=False, pr_state=None):
            result = actions.fresh("worker", ops=self.ops)
        self.assertEqual(result["state"], "delivered")
        self.assertIsNone(registry.load()["actions"][result["id"]]["unpushed_commits"])

    def test_fresh_confirms_delivery_and_predecessor_before_closing_only_old_pane(self):
        note = self._fresh_fixture()
        original_herdr = self.ops.herdr

        def herdr(*args, **kwargs):
            if args[:2] == ("pane", "close"):
                self.assertEqual(args, ("pane", "close", "pane-1"))
                state = json.loads((note.parent / ".state" / "session-2.json").read_text())
                self.assertEqual(state["predecessor"], {"session_id": "session-1",
                                                        "transcript_path": str(self.ops.path("session-1"))})
                self.assertIn(f"/ce-handoff resume {note}", self.ops.path("session-2").read_text())
                self.assertEqual(registry.load()["workers"]["worker"]["session_id"], "session-1")
            return original_herdr(*args, **kwargs)

        with self._fresh_worktree(), mock.patch.object(self.ops, "herdr", side_effect=herdr):
            result = actions.fresh("1", ops=self.ops, lane="main", state_token="worker-state", reason="stage change")
        self.assertEqual(result["state"], "delivered")
        self.assertEqual(result["rotation_reason"], "stage change")
        worker = registry.load()["workers"]["worker"]
        self.assertEqual(worker["session_id"], "session-2")
        self.assertEqual(worker["session_history"], ["session-1", "session-2"])
        self.assertEqual(worker["pane_id"], "pane-2")
        self.assertEqual(worker["workspace_id"], self.worker["workspace_id"])
        self.assertEqual(worker["worktree_path"], self.worker["worktree_path"])
        self.assertEqual(worker["entry_command"], self.worker["entry_command"])
        self.assertEqual(worker["entry_args"], self.worker["entry_args"])
        self.assertEqual(worker["fresh_from_pr"], {"number": 9, "head_sha": "pr-head"})
        self.assertEqual(self.ops.fresh_panes, {worker["agent_name"]: "pane-2"})
        self.assertEqual(self.ops.sends, [("agent", "prompt", worker["agent_name"], f"/ce-handoff resume {note}")])
        normal_note = start.launch_note(self.worker, self.worker.get("coordinator_contact"))
        start_args = self.ops.start_calls[0]
        fresh_note = start_args[start_args.index("--append-system-prompt") + 1]
        continuation = ("You are continuing a rotated worker, so after /ce-handoff resume reads the note, "
                        "continue the task without asking for confirmation because your coordinator has confirmed.")
        self.assertNotIn(continuation, normal_note)
        self.assertEqual(fresh_note, f"{normal_note} {continuation}")
        self.assertNotIn("\n", fresh_note)
        self.assertEqual(result["unpushed_commits"], 0)
        calls = [args for args, _ in self.ops.calls]
        self.assertIn(("pane", "split", "pane-1", "--direction", "right", "--cwd", self.temp.name), calls)
        self.assertLess(calls.index(self.ops.start_calls[0]), calls.index(("agent", "get", worker["agent_name"])))
        self.assertLess(calls.index(("agent", "get", worker["agent_name"])), calls.index(self.ops.sends[0]))
        self.assertEqual(calls[-2:], [("pane", "close", "pane-1"), ("agent", "get", "worker")])

    def test_fresh_records_start_and_session_confirmation_failures_with_old_pane_open(self):
        for error in ("invalid_agent_argument", None):
            with self.subTest(error=error):
                self._fresh_fixture()
                self.ops.error = error
                self.ops.fresh_session_ids = False
                with self._fresh_worktree(), mock.patch.object(start, "SESSION_TIMEOUT", 0):
                    result = actions.fresh("worker", ops=self.ops)
                self.assertEqual(result["state"], "failed")
                self.assertIn(error or "session id could not be confirmed", result["reason"])
                doc = registry.load()
                self.assertEqual(doc["actions"][result["id"]]["status"], "failed")
                self.assertEqual(doc["workers"]["worker"]["session_id"], "session-1")
                self.assertIn("worker", self.ops.fresh_panes)
                self.assertFalse(self.ops.sends)
                self.assertFalse(any(args[:2] == ("pane", "close") for args, _ in self.ops.calls))
                registry.update(lambda doc: doc["workers"]["worker"].pop("fresh_action_id"))

    def test_a_failed_fresh_can_run_again_after_closing_its_unprompted_pane(self):
        # GLM review of U2: a failed rotation kept fresh_action_id, so every later fresh returned it.
        self._fresh_fixture()
        self.ops.error = "invalid_agent_argument"
        with self._fresh_worktree():
            failed = actions.fresh("worker", ops=self.ops)
        self.assertEqual(failed["state"], "failed")
        orphan = failed["new_agent"]["pane_id"]
        self.ops.error = None
        with self._fresh_worktree(pr_state="MERGED"):
            result = actions.fresh("worker", ops=self.ops)
        self.assertEqual(result["state"], "delivered")
        calls = [args for args, _ in self.ops.calls]
        self.assertIn(("pane", "close", orphan), calls)
        self.assertLess(calls.index(("pane", "close", orphan)), calls.index(self.ops.sends[0]))
        self.assertEqual(len(self.ops.sends), 1)
        worker = registry.load()["workers"]["worker"]
        self.assertEqual(worker["session_history"], ["session-1", worker["session_id"]])
        # A merged PR is recorded too, so it cannot prove the new session done.
        self.assertEqual(worker["fresh_from_pr"], {"number": 9, "head_sha": "pr-head"})

    def test_a_failed_fresh_whose_resume_landed_is_not_cleared(self):
        # Codex delta review: a step after delivery can fail; clearing then would resend the resume.
        note = self._fresh_fixture()
        with self._fresh_worktree():
            delivered = actions.fresh("worker", ops=self.ops)
        action_id = delivered["id"]
        record = copy.deepcopy(PROMPT)
        record["message"]["content"] = f"/ce-handoff resume {note}"
        registry.update(lambda doc: (doc["actions"][action_id].update(status="failed"),
                                     doc["workers"]["worker"].update(
                                         fresh_action_id=action_id, session_id="session-1",
                                         pane_id="pane-1", agent_name="worker")))
        sends = len(self.ops.sends)
        with self._fresh_worktree(), self.assertRaisesRegex(actions.ActionError, "already received the resume"):
            actions.fresh("worker", ops=self.ops)
        self.assertEqual(len(self.ops.sends), sends)

    def test_fresh_reconciles_only_the_new_transcript_without_another_split_or_send(self):
        note = self._fresh_fixture()
        final = copy.deepcopy(END)
        final["message"]["content"] = [{"type": "text", "text": "I added the requested headings."}]
        self.ops.write("session-1", [PROMPT, final], append=True)
        self.ops.confirm = False
        with self._fresh_worktree(pr_state=None) as worktree, mock.patch.object(start, "DELIVERY_TIMEOUT", 0):
            result = actions.fresh("worker", ops=self.ops)
            self.assertEqual(result["state"], "delivery_unknown")
            self.assertEqual(registry.load()["actions"][result["id"]]["status"], "delivery_unknown")
            self.assertEqual(registry.load()["workers"]["worker"]["session_id"], "session-1")
            self.assertIn("worker", self.ops.fresh_panes)
            record = copy.deepcopy(PROMPT)
            record["message"]["content"] = f"/ce-handoff resume {note}"
            self.ops.write("session-1", [record], append=True)
            self.assertEqual(actions.fresh("worker", ops=self.ops)["state"], "delivery_unknown")
            self.ops.write("session-2", [record], append=True)
            self.assertEqual(actions.fresh("worker", ops=self.ops)["state"], "delivered")
        self.assertEqual(worktree.call_count, 3)
        self.assertEqual(len(self.ops.start_calls), 1)
        self.assertEqual(len(self.ops.sends), 1)
        self.assertEqual(sum(args[:2] == ("pane", "split") for args, _ in self.ops.calls), 1)
        self.assertNotIn("fresh_from_pr", registry.load()["workers"]["worker"])

    def test_cli_fresh_prepare_binds_one_correction_note_and_reports_existing_path(self):
        prior = {"predecessor": {"session_id": "prior", "transcript_path": "/tmp/prior.jsonl"}}
        self._fresh_fixture(pending=False, prior=prior)
        for code, status in ((0, "prepared"), (1, "refused")):
            with self.subTest(status=status), mock.patch("sys.stdout", new_callable=io.StringIO) as output:
                self.assertEqual(herdr_coord.main(["fresh", "--prepare", "worker"]), code)
                result = json.loads(output.getvalue())
                self.assertEqual(result["state"], status)
                path = Path(os.environ["HERDR_COORD_HANDOFFS"]) / ".state" / "session-1.json"
                state = json.loads(path.read_text())
                self.assertEqual(state["predecessor"], prior["predecessor"])
                self.assertEqual(state["pending"]["skill"], "correction")
                self.assertEqual(state["pending"]["note_path"], result["note_path"])
                note = Path(result["note_path"])
                self.assertTrue(note.is_relative_to(path.parent.parent))
                self.assertIn("session-", note.name)
                if code == 0:
                    first = state
                    self.assertNotIn("missing_headings", result)
                    note.parent.mkdir(parents=True, exist_ok=True)
                    note.write_text("## Decisions\n## Tried and failed\n## Verification state",
                                    encoding="utf-8")
                else:
                    self.assertEqual(state, first)
                    self.assertEqual(result["missing_headings"], ["Pending stage"])
                    self.assertIn("rewrite it in place", result["detail"])
                self.assertEqual(result["headings"], ["Verification state", "Pending stage"])
        self.assertFalse(self.ops.calls)

    def test_fresh_twice_links_each_immediate_predecessor_and_clears_closed_pr(self):
        self._fresh_fixture()
        with self._fresh_worktree():
            self.assertEqual(actions.fresh("worker", ops=self.ops)["state"], "delivered")
        first = registry.load()["workers"]["worker"]
        state_path = Path(os.environ["HERDR_COORD_HANDOFFS"]) / ".state" / "session-2.json"
        note = self._fresh_fixture("session-2", prior=json.loads(state_path.read_text()))
        with self._fresh_worktree(pr_state="CLOSED"):
            self.assertEqual(actions.fresh(first["agent_name"], ops=self.ops)["state"], "delivered")
        worker = registry.load()["workers"]["worker"]
        self.assertEqual(worker["session_history"], ["session-1", "session-2", "session-3"])
        self.assertNotIn("fresh_from_pr", worker)
        state = json.loads((note.parent / ".state" / "session-3.json").read_text())
        self.assertEqual(state["predecessor"], {"session_id": "session-2", "transcript_path": str(self.ops.path("session-2"))})
        self.assertEqual(self.ops.fresh_panes, {worker["agent_name"]: "pane-3"})

    def test_fresh_rebinds_to_a_newer_note_without_optional_headings(self):
        note = self._fresh_fixture()
        newer = note.with_name("newer.md")
        newer.write_text("## Decisions\n## Tried and failed\n## Verification state\n## Pending stage\n## Next check",
                         encoding="utf-8")
        final = copy.deepcopy(END)
        final["message"]["content"] = [{"type": "text", "text": f"`/ce-handoff resume {newer}`"}]
        self.ops.write("session-1", [PROMPT, final], append=True)
        with self._fresh_worktree():
            result = actions.fresh("worker", ops=self.ops)
        self.assertEqual(result["state"], "delivered")
        self.assertEqual(result["text"], f"/ce-handoff resume {newer}")
        state = json.loads((note.parent / ".state" / "session-1.json").read_text())
        self.assertEqual(state["pending"]["note_path"], str(newer))

    def test_cli_worker_commands_refuse_another_lane_without_effects(self):
        for state, argv in (
            ("ended_without_proof", ["relay", "worker", "answer", "--token", "worker-state"]),
            ("running", ["nudge", "worker"]),
            ("quota_wait", ["resume", "worker"]),
            ("start_interrupted", ["restart", "worker"]),
        ):
            with self.subTest(command=argv[0]):
                self.set_state(state, lane="seo")
                before = registry.load()
                with mock.patch.object(adapters, "herdr", side_effect=self.ops.herdr), \
                        mock.patch("sys.stdout", new_callable=io.StringIO) as output:
                    self.assertEqual(herdr_coord.main(argv), 1)
                self.assertIn("lane seo", json.loads(output.getvalue())["detail"])
                self.assertEqual(registry.load(), before)
                self.assertFalse(self.ops.sends)
                self.assertFalse(self.ops.start_calls)

    def test_relay_checks_lane_inside_remember_even_when_no_slot_is_free(self):
        self.set_state("ended_without_proof")
        registry.update(lambda doc: doc["config"].update(cap=0))
        update = registry.update_with_events

        def handoff_before_remember(fn, **kwargs):
            if fn.__name__ == "remember":
                update(lambda doc, events: doc["workers"]["worker"].update(lane="seo"))
            return update(fn, **kwargs)

        with mock.patch.object(registry, "update_with_events", side_effect=handoff_before_remember):
            with self.assertRaisesRegex(actions.ActionError, "lane seo"):
                actions.relay("worker", "answer", state_token="worker-state", lane="main", ops=self.ops)
        worker = registry.load()["workers"]["worker"]
        self.assertEqual(worker["state"], "ended_without_proof")
        self.assertNotIn("relay_request", worker)
        self.assertNotIn("pending_action_id", worker)
        self.assertFalse(registry.load()["actions"])
        self.assertFalse(self.ops.sends)

    def test_preflight_rotation_cannot_persist_after_a_handoff(self):
        original = self.ops.herdr
        self.ops.write("session-2", [PROMPT])

        def preflight(*args, **kwargs):
            if args[:2] == ("agent", "get"):
                registry.update(lambda doc: doc["workers"]["worker"].update(lane="seo"))
                self.ops.sessions["worker"] = "session-2"
            return original(*args, **kwargs)

        with mock.patch.object(self.ops, "herdr", side_effect=preflight):
            with self.assertRaisesRegex(actions.ActionError, "lane seo"):
                actions.nudge("worker", lane="main", ops=self.ops)
        self.assertEqual(registry.load()["workers"]["worker"]["session_id"], "session-1")
        self.assertFalse(self.ops.sends)

    def test_receipt_replay_cannot_persist_after_a_handoff(self):
        self.ops.confirm = False
        actions.nudge("worker", lane="main", ops=self.ops, action_id="n1")
        prompt = copy.deepcopy(PROMPT)
        prompt["message"]["content"] = actions.NUDGE_TEXT
        self.ops.write("session-1", [prompt], append=True)
        records_for = actions.records_for

        def handoff_before_confirmation(worker, ops):
            registry.update(lambda doc: doc["workers"]["worker"].update(lane="seo"))
            return records_for(worker, ops)

        with mock.patch.object(actions, "records_for", side_effect=handoff_before_confirmation):
            with self.assertRaisesRegex(actions.ActionError, "lane seo"):
                actions.nudge("worker", lane="main", ops=self.ops, action_id="n1")
        self.assertEqual(registry.load()["actions"]["n1"]["status"], "delivery_unknown")
        self.assertEqual(registry.load()["workers"]["worker"]["pending_action_id"], "n1")
        self.assertEqual(len(self.ops.sends), 1)

    def test_action_prepare_checks_current_lane_and_handoff_claim(self):
        for changes, reason in (({"lane": "seo"}, "lane seo"),
                                ({"lane": "main", "handoff_claim": {
                                    "owner": start._start_owner(), "target": "seo"}}, "handoff")):
            with self.subTest(changes=changes):
                registry.update(lambda doc: doc["workers"]["worker"].update(changes))
                with self.assertRaisesRegex(actions.ActionError, reason):
                    actions._prepare(self.worker, "nudge", actions.NUDGE_TEXT, "n1", [], lane="main")
                self.assertFalse(registry.load()["actions"])
                self.assertNotIn("pending_action_id", registry.load()["workers"]["worker"])

    def test_live_handoff_refuses_user_commands_but_dead_owner_does_not(self):
        for state, command in (("ended_without_proof", "relay"), ("running", "nudge"),
                               ("quota_wait", "resume"), ("start_interrupted", "restart")):
            with self.subTest(command=command):
                self.set_state(state, handoff_claim={"owner": start._start_owner(), "target": "seo"})
                before = registry.load()
                argv = [command, "worker"] + (["answer", "--token", "worker-state"] if command == "relay" else [])
                with mock.patch.object(adapters, "herdr", side_effect=self.ops.herdr), \
                        mock.patch("sys.stdout", new_callable=io.StringIO) as output:
                    self.assertEqual(herdr_coord.main(argv), 1)
                self.assertIn("handoff", json.loads(output.getvalue())["detail"])
                self.assertEqual(registry.load(), before)
        self.set_state("running", handoff_claim={"owner": {"pid": os.getpid(), "created": 0}, "target": "seo"})
        self.assertEqual(actions.nudge("worker", lane="main", ops=self.ops)["status"], "delivered")

    def test_named_lane_commands_and_lane_neutral_watcher_sends(self):
        import watch

        self.set_state("ended_without_proof", lane="seo")
        self.assertEqual(actions.relay("worker", "answer", state_token="worker-state",
                                       lane="seo", ops=self.ops)["status"], "delivered")
        quota = copy.deepcopy(QUOTA)
        quota["quotaLimits"]["resetsAt"] = 200
        self.ops.write("session-1", [PROMPT, quota])
        self.set_state("running", last_growth_at=0, transcript_offset=self.ops.path("session-1").stat().st_size)
        watch.poll_once(ops=self.ops, now=100)
        watch.poll_once(ops=self.ops, now=201)
        self.assertEqual(self.ops.sends[-1], ("agent", "prompt", "worker", actions.RESUME_TEXT))
        self.ops.write("session-1", [PROMPT, TOOL, RESULT])
        self.set_state("running", last_growth_at=0, transcript_offset=self.ops.path("session-1").stat().st_size)
        watch.poll_once(ops=self.ops, now=1201)
        self.assertEqual(self.ops.sends[-1], ("agent", "prompt", "worker", actions.NUDGE_TEXT))

    def test_go_and_config_from_named_lane_are_repository_wide(self):
        registry.create_lane("seo")
        registry.update(lambda doc: doc["holds"].update(watcher_lost={"ts": 1}))
        context = {"lane": "seo", "tab_id": "w1:t1", "pane_id": "w1:t1:p1", "workspace_id": "w1",
                   "controller": {"agent": "claude", "kind": "id", "value": "coordinator-session"},
                   "source": "tab label"}
        with mock.patch.object(herdr_coord.lanes, "resolve_context", return_value=context), \
                mock.patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(herdr_coord.main(["go"]), 0)
            self.assertEqual(herdr_coord.main(["config", "set", "cap", "4"]), 0)
        self.assertEqual(registry.load()["holds"], {})
        self.assertEqual(registry.load()["config"]["cap"], 4)
        for lane in ("main", "seo"):
            self.assertEqual([event["kind"] for event in registry.read_events(0, lane=lane)], ["holds_cleared"])

    def test_cli_action_dispatch_passes_the_resolved_lane(self):
        context = {"lane": "seo", "tab_id": "w1:t1", "pane_id": "w1:t1:p1", "workspace_id": "w1",
                   "controller": {"agent": "claude", "kind": "id", "value": "coordinator-session"},
                   "source": "tab label"}
        for command, argv, expected in (
            ("nudge", ["nudge", "worker"], {"action_id": None}),
            ("resume", ["resume", "worker"], {"action_id": None}),
            ("relay", ["relay", "worker", "answer", "--token", "q1"],
             {"state_token": "q1", "action_id": None, "dismiss_form": False}),
        ):
            with self.subTest(command=command), \
                    mock.patch.object(herdr_coord.lanes, "resolve_context", return_value=context), \
                    mock.patch.object(actions, command, return_value={}) as run, \
                    mock.patch("sys.stdout", new_callable=io.StringIO):
                self.assertEqual(herdr_coord.main(argv), 0)
                run.assert_called_once_with(*(["worker", "answer"] if command == "relay" else ["worker"]),
                                            lane="seo", **expected)

    def prepare_handoff(self, state="running", **fields):
        for lane in ("seo", "app"):
            registry.create_lane(lane)
        self.set_state(state, issue=7, repo_path=str(Path(self.temp.name) / "example-repo"), **fields)
        self.workspace_id = AGENTS["idle"]["workspace_id"]
        self.ops.workspace_labels[self.workspace_id] = "example-repo #7"
        self.ops.workspace_worktrees[self.workspace_id] = {
            "checkout_path": self.temp.name, "is_linked_worktree": True,
        }

    def prepare_tabbed_handoff(self):
        self.prepare_handoff(label_tag="C2", title="Issue 7", tab_id="stale-tab")
        self.tab_id = AGENTS["idle"]["tab_id"]
        self.ops.workspace_worktrees[self.workspace_id] = {
            "checkout_path": str(Path(self.temp.name) / "coordinator"), "is_linked_worktree": True,
        }
        self.ops.workspace_labels[self.workspace_id] = "C2 coordinator"
        self.ops.tab_labels[self.tab_id] = "C2 #7 Issue 7"

    def test_handoff_tabbed_worker_renames_current_tab_only(self):
        self.prepare_tabbed_handoff()

        result = actions.handoff("worker", "seo", lane="main", ops=self.ops)

        self.assertEqual(result["state"], "handed_off")
        self.assertEqual(actions.worker_named("worker")["lane"], "seo")
        self.assertEqual(self.ops.renames, [("tab", "rename", self.tab_id, "seo-A #7 Issue 7")])
        self.assertEqual(self.ops.tab_labels[self.tab_id], "seo-A #7 Issue 7")
        self.assertEqual(self.ops.workspace_labels[self.workspace_id], "C2 coordinator")

        # A closed worker tab leaves its coordinator's workspace alive. The watcher's
        # existing agent lookup must still mark the worker lost, with no extra polling.
        import watch
        herdr = self.ops.herdr

        def closed_tab(*args, **kwargs):
            if args[:2] == ("agent", "get"):
                self.ops.calls.append((args, kwargs))
                return adapters.CommandResult(False, 1, "", "No agent occupies the pane",
                                              error_code="agent_not_found")
            return herdr(*args, **kwargs)

        self.ops.calls.clear()
        with mock.patch.object(self.ops, "herdr", side_effect=closed_tab):
            watch.poll_once(ops=self.ops, now=100)
        self.assertEqual(actions.worker_named("worker")["state"], "lost")
        self.assertEqual(self.ops.workspace_labels[self.workspace_id], "C2 coordinator")
        self.assertEqual(sum(args[:2] == ("agent", "get") for args, _ in self.ops.calls), 1)

    def test_handoff_tabbed_worker_restores_tab_label_when_commit_fails(self):
        self.prepare_tabbed_handoff()
        update = registry.update_with_events

        def fail_commit(fn, **kwargs):
            if fn.__name__ == "commit_handoff":
                raise OSError("registry commit failed")
            return update(fn, **kwargs)

        with mock.patch.object(registry, "update_with_events", side_effect=fail_commit):
            with self.assertRaisesRegex(actions.ActionError, "registry commit failed"):
                actions.handoff("worker", "seo", lane="main", ops=self.ops)

        self.assertEqual(self.ops.renames, [("tab", "rename", self.tab_id, "seo-A #7 Issue 7"),
                                           ("tab", "rename", self.tab_id, "C2 #7 Issue 7")])
        self.assertEqual(self.ops.tab_labels[self.tab_id], "C2 #7 Issue 7")
        self.assertEqual(self.ops.workspace_labels[self.workspace_id], "C2 coordinator")
        self.assertEqual(actions.worker_named("worker")["lane"], "main")
        self.assertNotIn("handoff_claim", actions.worker_named("worker"))

    def test_handoff_renames_refreshed_workspace_and_routes_one_event(self):
        self.prepare_handoff()
        result = actions.handoff("worker", "seo", lane="main", ops=self.ops)
        worker = actions.worker_named("worker")
        self.assertEqual(worker["lane"], "seo")
        self.assertEqual(worker["workspace_id"], self.workspace_id)
        self.assertEqual(worker["pane_id"], AGENTS["idle"]["pane_id"])
        self.assertNotIn("handoff_claim", worker)
        self.assertEqual(self.ops.renames, [("workspace", "rename", self.workspace_id, "seo-A #7")])
        self.assertEqual(result["to_lane"], "seo")
        events = [e for e in registry.read_events(0, lane=None) if e["kind"] == "worker_handoff"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["lanes"], ["main", "seo"])
        self.assertEqual(events[0]["payload"]["from_lane"], "main")
        self.assertEqual(events[0]["payload"]["to_lane"], "seo")
        for lane in ("main", "seo"):
            self.assertIn(events[0], registry.read_events(0, lane=lane))
        self.assertNotIn(events[0], registry.read_events(0, lane="app"))
        # Handed back, it takes the next free letter in main.
        actions.handoff("worker", "main", lane="seo", ops=self.ops)
        self.assertEqual(self.ops.workspace_labels[self.workspace_id], "example-repo-A #7")

    def test_handoff_takes_the_next_free_letter_in_the_receiving_lane(self):
        self.prepare_handoff(letter="A")
        registry.update(lambda doc: doc["workers"].update(held={
            "worker_id": "held", "lane": "seo", "state": "running", "letter": "A"}))
        result = actions.handoff("worker", "seo", lane="main", ops=self.ops)
        self.assertEqual(result["workspace_label"], "seo-B #7")
        self.assertEqual(actions.worker_named("worker")["letter"], "B")
        self.assertEqual(lanes.next_letter(registry.load(), "seo"), "C")
        self.assertEqual(lanes.next_letter(registry.load(), "main"), "A")  # its old letter is free again

    def test_handoff_uses_the_live_target_tag_and_stores_it_on_commit(self):
        binding = {"lane": "seo", "label_seen": "c12:issues", "source": "tab label", "explicit": False,
                   "controller": {"agent": "claude", "kind": "id", "value": "target-session"},
                   "pane_id": "target-pane", "contact": "norm-98 [bcefc3]"}
        for snapshot, bindings, tag in (
            ({"tab_ids": {"target-tab"}, "controller_counts": {"target-session": 1}},
             {"target-tab": binding}, "C12"),
            ({"tab_ids": set(), "controller_counts": {}}, {"target-tab": binding}, "seo"),
            ({"tab_ids": set(), "controller_counts": {}}, {}, "seo"),
            (None, {"target-tab": binding}, "seo"),
        ):
            with self.subTest(snapshot=snapshot, bindings=bindings):
                self.prepare_handoff(lane="main", label_tag="C3", coordinator_contact="source [123456]",
                                     title="fix: faster issue filing")
                registry.update(lambda doc: (doc["tab_bindings"].clear(), doc["tab_bindings"].update(bindings)))
                self.ops.workspace_labels[self.workspace_id] = "C3 #7 faster issue filing"
                with mock.patch.object(actions.lanes, "read_snapshot", return_value=snapshot):
                    result = actions.handoff("worker", "seo", lane="main", ops=self.ops)
                expected = f"{tag}-A #7 faster issue filing"
                self.assertEqual(result["workspace_label"], expected)
                self.assertEqual(self.ops.workspace_labels[self.workspace_id], expected)
                self.assertEqual(actions.worker_named("worker")["label_tag"], tag)
                contact = binding["contact"] if tag == "C12" else None
                self.assertEqual(actions.worker_named("worker")["coordinator_contact"], contact)
                event = [e for e in registry.read_events(0, lane="seo") if e["kind"] == "worker_handoff"][-1]
                self.assertEqual(event["payload"]["label_tag"], tag)
                self.assertEqual(event["payload"]["coordinator_contact"], contact)
                self.assertFalse(self.ops.sends)
                self.assertFalse(self.ops.start_calls)

    def test_handoff_resume_uses_receiving_lane_coordinator(self):
        self.prepare_handoff(lane="main", label_tag="C2", coordinator_contact="source [123456]")
        binding = {"lane": "seo", "label_seen": "C4-issues", "source": "tab label", "explicit": False,
                   "controller": {"agent": "claude", "kind": "id", "value": "target-session"},
                   "pane_id": "target-pane", "contact": "receiving coordinator [bcefc3]"}
        registry.update(lambda doc: doc["tab_bindings"].update({"target-tab": binding}))
        snapshot = {"tab_ids": {"target-tab"}, "controller_counts": {"target-session": 1}}
        with mock.patch.object(actions.lanes, "read_snapshot", return_value=snapshot):
            actions.handoff("worker", "seo", lane="main", ops=self.ops)
        worker = actions.worker_named("worker")
        self.assertEqual(worker["label_tag"], "C4")
        self.assertEqual(worker["coordinator_contact"], binding["contact"])
        self.assertFalse(self.ops.sends)
        self.assertFalse(self.ops.start_calls)
        self.set_state("lost")
        result = actions.resume("worker", lane="seo", ops=self.ops, action_id="handoff-resume")
        self.assertEqual(result["status"], "delivered")
        args = self.ops.start_calls[0]
        self.assertEqual(args[args.index("--append-system-prompt") + 1],
                         lanes.worker_note("seo", "C4", binding["contact"]))
        self.assertIn("lane seo, coordinated by C4 (messaging name: receiving coordinator [bcefc3])", args[-1])

    def test_resume_names_the_lanes_current_contact_after_a_coordinator_rename(self):
        self.prepare_handoff(lane="seo", label_tag="C4", coordinator_contact="old name [111111]")
        binding = {"lane": "seo", "label_seen": "C4-issues", "source": "tab label", "explicit": False,
                   "controller": {"agent": "claude", "kind": "id", "value": "target-session"},
                   "pane_id": "target-pane", "contact": "new name [222222]"}
        registry.update(lambda doc: doc["tab_bindings"].update({"target-tab": binding}))
        self.set_state("lost")
        actions.resume("worker", lane="seo", ops=self.ops, action_id="renamed-resume")
        args = self.ops.start_calls[0]
        self.assertEqual(args[args.index("--append-system-prompt") + 1],
                         lanes.worker_note("seo", "C4", "new name [222222]"))

    def test_resume_without_one_lane_contact_accepts_no_session_messages(self):
        self.prepare_handoff(lane="seo", label_tag="C4", coordinator_contact="moved away [111111]")
        self.set_state("lost")
        actions.resume("worker", lane="seo", ops=self.ops, action_id="no-contact-resume")
        args = self.ops.start_calls[0]
        self.assertEqual(args[args.index("--append-system-prompt") + 1], lanes.worker_note("seo", "C4", None))

    def test_resume_of_a_fill_started_worker_keeps_the_fixer_lane_line(self):
        self.prepare_handoff(lane="seo", label_tag="C4", fill=True)
        self.set_state("lost")
        actions.resume("worker", lane="seo", ops=self.ops, action_id="fill-resume")
        args = self.ops.start_calls[0]
        self.assertEqual(args[args.index("--append-system-prompt") + 1],
                         lanes.worker_note("seo", "C4", None) + " " + start.FIXER_NOTE)

    def test_handoff_failure_restores_the_stored_source_tag_and_title(self):
        self.prepare_handoff(lane="main", label_tag="C3", title="feat(scope): faster issue filing")
        binding = {"lane": "seo", "label_seen": "C12-issues", "source": "tab label", "explicit": False,
                   "controller": {"agent": "claude", "kind": "id", "value": "target-session"},
                   "pane_id": "target-pane"}
        registry.update(lambda doc: doc["tab_bindings"].update({"target-tab": binding}))
        source_label = "C3 #7 faster issue filing"
        target_label = "C12-A #7 faster issue filing"
        self.ops.workspace_labels[self.workspace_id] = source_label
        original = self.ops.herdr

        def rename(*args, **kwargs):
            result = original(*args, **kwargs)
            if args[:2] == ("workspace", "rename") and args[3] == target_label:
                self.set_state("running", relay_request={"text": "late relay"})
            return result

        snapshot = {"tab_ids": {"target-tab"}, "controller_counts": {"target-session": 1}}
        with mock.patch.object(actions.lanes, "read_snapshot", return_value=snapshot), \
                mock.patch.object(self.ops, "herdr", side_effect=rename):
            with self.assertRaisesRegex(actions.ActionError, "relay"):
                actions.handoff("worker", "seo", lane="main", ops=self.ops)
        self.assertEqual(self.ops.renames, [("workspace", "rename", self.workspace_id, target_label),
                                           ("workspace", "rename", self.workspace_id, source_label)])
        self.assertEqual(self.ops.workspace_labels[self.workspace_id], source_label)
        self.assertEqual(actions.worker_named("worker")["label_tag"], "C3")
        self.assertEqual(actions.worker_named("worker")["lane"], "main")
        self.assertNotIn("handoff_claim", actions.worker_named("worker"))

    def test_handoff_warns_only_when_target_has_no_live_owner(self):
        controller = {"agent": "claude", "kind": "id", "value": "target-session"}
        binding = {"lane": "seo", "label_seen": "SEO", "source": "tab label", "explicit": False,
                   "controller": controller, "pane_id": "target-pane"}
        cases = ((None, {}, False),
                 ({"tab_ids": set(), "controller_counts": {}}, {}, True),
                 ({"tab_ids": {"target-tab"}, "controller_counts": {}}, {"target-tab": binding}, True),
                 ({"tab_ids": set(), "controller_counts": {"target-session": 1}},
                  {"target-tab": binding}, False))
        for snapshot, bindings, warning in cases:
            with self.subTest(snapshot=snapshot, bindings=bindings):
                self.prepare_handoff(lane="main")
                registry.update(lambda doc: (doc["tab_bindings"].clear(), doc["tab_bindings"].update(bindings)))
                with mock.patch.object(actions.lanes, "read_snapshot", return_value=snapshot) as read:
                    result = actions.handoff("worker", "seo", lane="main", ops=self.ops)
                read.assert_called_once_with(caller_pane_id=None, ops=self.ops)
                self.assertEqual(result["state"], "handed_off")
                self.assertEqual(actions.worker_named("worker")["lane"], "seo")
                self.assertEqual("warning" in result, warning)
                if warning:
                    self.assertEqual(result["warning"],
                                     "target lane seo has no live coordinator; its unattended alert will fire")

    def test_handoff_returns_only_a_known_live_target_owners_contact(self):
        binding = {"lane": "seo", "label_seen": "SEO", "source": "tab label", "explicit": False,
                   "controller": {"agent": "claude", "kind": "id", "value": "target-session"},
                   "pane_id": "target-pane", "contact": "norm-98 [bcefc3]"}
        live = {"tab_ids": set(), "controller_counts": {"target-session": 1}}
        cases = ((None, {"target-tab": binding}, None),
                 ({"tab_ids": {"target-tab"}, "controller_counts": {}}, {"target-tab": binding}, None),
                 (live, {}, None),
                 (live, {"target-tab": binding}, "norm-98 [bcefc3]"),
                 (live, {"stale-tab": {**binding, "controller": {**binding["controller"], "value": "dead"}},
                         "target-tab": {key: value for key, value in binding.items() if key != "contact"}}, None),
                 (live, {"other-tab": {**binding, "lane": "app"}}, None))
        for snapshot, bindings, contact in cases:
            with self.subTest(snapshot=snapshot, bindings=bindings):
                self.prepare_handoff(lane="main", coordinator_contact="source [123456]")
                registry.update(lambda doc: (doc["tab_bindings"].clear(), doc["tab_bindings"].update(bindings)))
                with mock.patch.object(actions.lanes, "read_snapshot", return_value=snapshot):
                    result = actions.handoff("worker", "seo", lane="main", ops=self.ops)
                self.assertEqual(result["state"], "handed_off")
                self.assertEqual(actions.worker_named("worker")["coordinator_contact"], contact)
                if contact is None:
                    self.assertNotIn("target_contact", result)
                else:
                    self.assertEqual(result["target_contact"], contact)
                self.assertNotIn("target_contact_stale", result)

    def test_handoff_flags_only_known_renamed_target_contacts(self):
        binding = {"lane": "seo", "label_seen": "SEO", "source": "tab label", "explicit": False,
                   "controller": {"agent": "claude", "kind": "id", "value": "target-session"},
                   "pane_id": "target-pane", "contact": "example-repo-30 [4a7118]"}
        snapshot = {"tab_ids": set(), "controller_counts": {"target-session": 1}}
        self.sessions.mkdir(parents=True)
        for name, session_id, stale in (
            ("example-repo-a3", "target-session", True),
            ("example-repo-30", "target-session", False),
            ("unrelated", "unknown-session", False),
        ):
            with self.subTest(name=name, session_id=session_id):
                self.prepare_handoff(lane="main")
                registry.update(lambda doc: doc["tab_bindings"].update({"target-tab": binding}))
                (self.sessions / "owner.json").write_text(
                    json.dumps({"sessionId": session_id, "name": name}), encoding="utf-8")
                with mock.patch.object(actions.lanes, "read_snapshot", return_value=snapshot):
                    result = actions.handoff("worker", "seo", lane="main", ops=self.ops)
                self.assertEqual(result["state"], "handed_off")
                self.assertEqual(result["target_contact"], binding["contact"])
                if stale:
                    self.assertEqual(result["target_contact_stale"], name)
                else:
                    self.assertNotIn("target_contact_stale", result)
                self.assertEqual(registry.load()["tab_bindings"]["target-tab"], binding)

    def test_handoff_captures_contact_at_claim_even_when_commit_reports_an_error(self):
        original_herdr = self.ops.herdr
        save = registry.save
        for fail_after_commit in (False, True):
            with self.subTest(fail_after_commit=fail_after_commit):
                self.prepare_handoff(lane="main")
                binding = {"lane": "seo", "label_seen": "SEO", "source": "tab label", "explicit": False,
                           "controller": {"agent": "claude", "kind": "id", "value": "target-session"},
                           "pane_id": "target-pane", "contact": "norm-98 [bcefc3]"}
                registry.update(lambda doc: doc["tab_bindings"].update({"target-tab": binding}))
                failed = []

                def rename(*args, **kwargs):
                    if args[:2] == ("workspace", "rename"):
                        registry.update(lambda doc: doc["tab_bindings"]["target-tab"].update(
                            contact="herdr setup [21ec30]"))
                    return original_herdr(*args, **kwargs)

                def flaky_save(doc):
                    if fail_after_commit and not failed and doc["workers"]["worker"].get("lane") == "seo":
                        failed.append(True)
                        raise PermissionError(5, "Access is denied")
                    return save(doc)

                snapshot = {"tab_ids": {"target-tab"}, "controller_counts": {"target-session": 1}}
                with mock.patch.object(actions.lanes, "read_snapshot", return_value=snapshot), \
                        mock.patch.object(actions.lanes, "claude_session_names",
                                          return_value={"target-session": "renamed"}), \
                        mock.patch.object(self.ops, "herdr", side_effect=rename), \
                        mock.patch.object(registry, "save", side_effect=flaky_save):
                    result = actions.handoff("worker", "seo", lane="main", ops=self.ops)
                self.assertEqual(result["state"], "handed_off")
                self.assertEqual(result["target_contact"], "norm-98 [bcefc3]")
                self.assertEqual(result["target_contact_stale"], "renamed")
                self.assertEqual(bool(failed), fail_after_commit)
                self.assertEqual("warning" in result, fail_after_commit)
                self.assertEqual(registry.load()["tab_bindings"]["target-tab"]["contact"], "herdr setup [21ec30]")

    def test_handoff_reads_one_snapshot_before_any_registry_lock(self):
        self.prepare_handoff()
        load = registry.load
        locked = registry.locked
        snapshots = []
        names_read = []

        def read_snapshot(**kwargs):
            snapshots.append(True)
            return {"tab_ids": set(), "controller_counts": {}}

        def read_names():
            names_read.append(True)
            return {}

        def read_registry():
            self.assertEqual(snapshots, [True], "handoff must snapshot before any registry read")
            self.assertEqual(names_read, [True], "handoff must read names before any registry read")
            return load()

        def registry_lock(*args, **kwargs):
            self.assertEqual(names_read, [True], "handoff must read names before any registry lock")
            return locked(*args, **kwargs)

        with mock.patch.dict(os.environ, {"HERDR_PANE_ID": "caller-pane"}), \
                mock.patch.object(actions.lanes, "read_snapshot", side_effect=read_snapshot) as read, \
                mock.patch.object(actions.lanes, "claude_session_names", side_effect=read_names) as names, \
                mock.patch.object(registry, "load", side_effect=read_registry), \
                mock.patch.object(registry, "locked", side_effect=registry_lock):
            result = actions.handoff("worker", "seo", lane="main", ops=self.ops)
        read.assert_called_once_with(caller_pane_id="caller-pane", ops=self.ops)
        names.assert_called_once_with()
        self.assertEqual(result["state"], "handed_off")

    def test_handoff_carries_open_question_and_relayable_token(self):
        self.prepare_handoff("question", question_text="Pick A or B?")
        self.ops.statuses["worker"] = "blocked"
        actions.handoff("worker", "seo", lane="main", ops=self.ops)
        event = next(e for e in registry.read_events(0, lane="seo") if e["kind"] == "worker_handoff")
        self.assertEqual(event["payload"]["question_text"], "Pick A or B?")
        self.assertEqual(event["payload"]["state_token"], "worker-state")
        reply = actions.relay("worker", "1", state_token=event["payload"]["state_token"],
                              lane="seo", ops=self.ops)
        self.assertEqual(reply["status"], "delivered")

    def test_handoff_requires_a_current_workspace_id_before_renaming(self):
        self.prepare_handoff()
        self.ops.workspace_labels["workspace-1"] = "Unrelated workspace using the stale id"
        original = self.ops.herdr

        def herdr(*args, **kwargs):
            result = original(*args, **kwargs)
            if args[:2] == ("agent", "get"):
                result.data["result"]["agent"].pop("workspace_id", None)
            return result

        with mock.patch.object(self.ops, "herdr", side_effect=herdr):
            with self.assertRaisesRegex(actions.ActionError, "workspace id"):
                actions.handoff("worker", "seo", lane="main", ops=self.ops)
        self.assertFalse(self.ops.renames)
        self.assertEqual(actions.worker_named("worker")["lane"], "main")
        self.assertNotIn("handoff_claim", actions.worker_named("worker"))
        self.assertEqual(self.ops.workspace_labels["workspace-1"], "Unrelated workspace using the stale id")

    def test_handoff_carries_current_final_message_and_token(self):
        self.prepare_handoff("ended_without_proof", final_message="Please advise")
        original = self.ops.herdr

        def rename(*args, **kwargs):
            result = original(*args, **kwargs)
            if args[:2] == ("workspace", "rename"):
                self.set_state("ended_without_proof", final_message="New final message", state_token="latest")
            return result

        with mock.patch.object(self.ops, "herdr", side_effect=rename):
            actions.handoff("worker", "seo", lane="main", ops=self.ops)
        event = next(e for e in registry.read_events(0, lane="seo") if e["kind"] == "worker_handoff")
        self.assertEqual(event["payload"]["final_message"], "New final message")
        self.assertEqual(event["payload"]["state_token"], "latest")

    def test_handoff_crash_after_rename_is_repaired_without_another_rename(self):
        self.prepare_handoff()
        update = registry.update_with_events

        def crash(fn, **kwargs):
            if fn.__name__ == "commit_handoff":
                raise KeyboardInterrupt("process died before commit")
            return update(fn, **kwargs)

        dead_owner = {"pid": os.getpid(), "created": 0}
        with mock.patch.object(start, "_start_owner", return_value=dead_owner), \
                mock.patch.object(registry, "update_with_events", side_effect=crash):
            with self.assertRaisesRegex(KeyboardInterrupt, "process died"):
                actions.handoff("worker", "seo", lane="main", ops=self.ops)
        worker = actions.worker_named("worker")
        self.assertEqual(worker["lane"], "main")
        self.assertEqual(worker["handoff_claim"]["owner"], dead_owner)
        self.assertEqual(self.ops.workspace_labels[self.workspace_id], "seo-A #7")
        actions.handoff("worker", "seo", lane="main", ops=self.ops)
        self.assertEqual(len(self.ops.renames), 1)
        self.assertEqual(actions.worker_named("worker")["lane"], "seo")
        self.assertNotIn("handoff_claim", actions.worker_named("worker"))
        self.assertEqual(len([e for e in registry.read_events(0) if e["kind"] == "worker_handoff"]), 1)

    def test_handoff_live_claim_serializes_concurrent_targets(self):
        self.prepare_handoff()
        original = self.ops.herdr
        renaming = threading.Event()
        release = threading.Event()
        errors = []

        def herdr(*args, **kwargs):
            if args[:2] == ("workspace", "rename"):
                renaming.set()
                if not release.wait(10):
                    raise TimeoutError("test did not release rename")
            return original(*args, **kwargs)

        def first():
            try:
                actions.handoff("worker", "seo", lane="main", ops=self.ops)
            except BaseException as exc:
                errors.append(exc)

        with mock.patch.object(self.ops, "herdr", side_effect=herdr):
            thread = threading.Thread(target=first, daemon=True)
            thread.start()
            try:
                self.assertTrue(renaming.wait(10))
                with self.assertRaisesRegex(actions.ActionError, "handoff.*seo.*progress"):
                    actions.handoff("worker", "app", lane="main", ops=self.ops)
            finally:
                release.set()
                thread.join(10)
            self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(actions.worker_named("worker")["lane"], "seo")
        self.assertEqual(self.ops.workspace_labels[self.workspace_id], "seo-A #7")
        self.assertEqual(len(self.ops.renames), 1)

    def test_handoff_commit_rechecks_guards_and_rolls_label_back(self):
        for changes, reason in (({"pending_action_id": "late"}, "delivery.*unknown"),
                                ({"action_id": "late"}, "delivery.*unknown"),
                                ({"state": "starting", "start_owner": start._start_owner()}, "start"),
                                ({"state": "starting", "phase": "command_sent", "start_owner": start._start_owner()}, "start"),
                                ({"relay_request": {"text": "late relay"}}, "relay"),
                                ({"state": "cleaning"}, "clean"),
                                ({"state": "cleaned"}, "clean"),
                                ({"lane": "app"}, "lane app")):
            with self.subTest(changes=changes):
                self.prepare_handoff(lane="main", pending_action_id=None, action_id=None,
                                     relay_request=None, start_owner=None, phase="mode_checked")
                registry.update(lambda doc: doc["actions"].update(late={"status": "delivery_unknown"}))
                original = self.ops.herdr

                def rename(*args, **kwargs):
                    result = original(*args, **kwargs)
                    if args[:2] == ("workspace", "rename") and args[3] == "seo-A #7":
                        registry.update(lambda doc: doc["workers"]["worker"].update(changes))
                    return result

                with mock.patch.object(self.ops, "herdr", side_effect=rename):
                    with self.assertRaisesRegex(actions.ActionError, reason):
                        actions.handoff("worker", "seo", lane="main", ops=self.ops)
                self.assertEqual(self.ops.workspace_labels[self.workspace_id], "example-repo #7")
                self.assertNotIn("handoff_claim", actions.worker_named("worker"))
                self.assertFalse([e for e in registry.read_events(0, lane=None) if e["kind"] == "worker_handoff"])

    def test_handoff_rollback_failure_reports_both_labels_and_clears_claim(self):
        self.prepare_handoff()
        original = self.ops.herdr

        def rename(*args, **kwargs):
            result = original(*args, **kwargs)
            if args[:2] == ("workspace", "rename") and args[3] == "seo-A #7":
                self.set_state("running", relay_request={"text": "late relay"})
            return result

        self.ops.rename_results["example-repo #7"] = adapters.CommandResult(
            False, 1, "", "", error_code="rename_failed", error_message="workspace busy")
        with mock.patch.object(self.ops, "herdr", side_effect=rename):
            with self.assertRaises(actions.ActionError) as refused:
                actions.handoff("worker", "seo", lane="main", ops=self.ops)
        for text in ("relay", "example-repo #7", "seo-A #7", "workspace busy"):
            self.assertIn(text, str(refused.exception))
        self.assertEqual(actions.worker_named("worker")["lane"], "main")
        self.assertNotIn("handoff_claim", actions.worker_named("worker"))

    def test_handoff_rename_failure_leaves_source_lane_and_names_reason(self):
        self.prepare_handoff()
        self.ops.rename_results["seo-A #7"] = adapters.CommandResult(
            False, 1, "", "", error_code="rename_failed", error_message="workspace busy")
        with self.assertRaisesRegex(actions.ActionError, "workspace busy"):
            actions.handoff("worker", "seo", lane="main", ops=self.ops)
        self.assertEqual(actions.worker_named("worker")["lane"], "main")
        self.assertNotIn("handoff_claim", actions.worker_named("worker"))
        self.assertEqual(self.ops.workspace_labels[self.workspace_id], "example-repo #7")
        self.assertFalse([e for e in registry.read_events(0) if e["kind"] == "worker_handoff"])

    def test_handoff_rename_action_error_restores_label_and_releases_claim(self):
        self.prepare_handoff()
        original = self.ops.herdr

        def rename(*args, **kwargs):
            result = original(*args, **kwargs)
            if args[:2] == ("workspace", "rename") and args[3] == "seo-A #7":
                raise actions.ActionError("rename reply lost after applying")
            return result

        with mock.patch.object(self.ops, "herdr", side_effect=rename):
            with self.assertRaisesRegex(actions.ActionError, "rename reply lost"):
                actions.handoff("worker", "seo", lane="main", ops=self.ops)
        self.assertNotIn("handoff_claim", actions.worker_named("worker"))
        self.assertEqual(actions.worker_named("worker")["lane"], "main")
        self.assertEqual(self.ops.workspace_labels[self.workspace_id], "example-repo #7")
        self.assertFalse([e for e in registry.read_events(0) if e["kind"] == "worker_handoff"])

    def test_handoff_during_prepared_entry_refuses_without_cross_lane_send(self):
        self.prepare_handoff("starting", phase="agent_started", start_owner=start._start_owner(),
                             pane_id=AGENTS["idle"]["pane_id"], workspace_id=AGENTS["idle"]["workspace_id"])
        append = registry.append_event
        attempted = []
        sends = []

        def interleave(kind, payload, **kwargs):
            result = append(kind, payload, **kwargs)
            if kind == "entry_action_recorded":
                attempted.append(True)
                with self.assertRaisesRegex(actions.ActionError, "start|delivery.*unknown"):
                    actions.handoff("worker", "seo", lane="main", ops=self.ops)
            return result

        def send(worker, action, ops):
            sends.append(actions.worker_named("worker")["lane"])

        with mock.patch.object(registry, "append_event", side_effect=interleave), \
                mock.patch.object(start, "_prompt_entry", side_effect=send):
            start._send_entry(actions.worker_named("worker"), self.ops)
        self.assertEqual(attempted, [True])
        self.assertEqual(sends, ["main"])
        self.assertFalse(self.ops.renames)

    def test_handoff_refuses_live_unfinished_start_and_unknown_entry(self):
        owner = start._start_owner()
        for fields, reason in (({"state": "starting", "start_owner": owner}, "start"),
                               ({"state": "starting", "phase": "command_sent", "start_owner": owner}, "start"),
                               ({"action_id": "entry"}, "delivery.*unknown")):
            with self.subTest(fields=fields):
                self.prepare_handoff(lane="main", start_owner=None, action_id=None, phase="mode_checked")
                self.ops.calls.clear()
                registry.update(lambda doc: doc["actions"].update(entry={"status": "delivery_unknown"}))
                registry.update(lambda doc: doc["workers"]["worker"].update(fields))
                before = registry.load()
                with self.assertRaisesRegex(actions.ActionError, reason):
                    actions.handoff("worker", "seo", lane="main", ops=self.ops)
                self.assertEqual(registry.load(), before)
                self.assertTrue(all(call[0][:2] in {("tab", "list"), ("pane", "list")}
                                    for call in self.ops.calls))

    def test_handoff_allows_an_unfinished_start_with_a_dead_owner(self):
        self.prepare_handoff("start_interrupted", phase="worktree", start_owner={"pid": 42, "created": 1})
        with mock.patch.object(start, "_process_identity", return_value=None), \
                mock.patch.object(start, "_start_owner", return_value={"pid": 43, "created": 2}):
            self.assertEqual(actions.handoff("worker", "seo", lane="main", ops=self.ops)["state"], "handed_off")

    def test_handoff_allows_a_failed_start_owned_by_the_live_watcher(self):
        # Delta review, 2026-10-20: the watcher runs queued starts and stays alive, so a failed
        # start's start_owner stays live; only a start still in progress blocks a handoff.
        watcher = start._process_identity(os.getpid())
        self.prepare_handoff("start_failed", phase="worktree", start_owner=watcher, action_id=None)
        self.assertEqual(actions.handoff("worker", "seo", lane="main", ops=self.ops)["state"], "handed_off")

    def test_handoff_committed_before_a_registry_error_keeps_the_target_label(self):
        # Delta review, 2026-10-20: the commit is journaled before the registry replace, so a
        # failure after that point is still a committed handoff; renaming back would leave the
        # workspace labelled for the lane it no longer belongs to.
        self.prepare_handoff()
        save = registry.save
        failed = []

        def flaky(doc):
            if not failed and doc["workers"]["worker"].get("lane") == "seo":
                failed.append(True)
                raise PermissionError(5, "Access is denied")
            return save(doc)

        with mock.patch.object(registry, "save", side_effect=flaky):
            result = actions.handoff("worker", "seo", lane="main", ops=self.ops)
        self.assertTrue(failed)
        self.assertEqual(result["state"], "handed_off")
        worker = actions.worker_named("worker")
        self.assertEqual((worker["lane"], worker.get("handoff_claim")), ("seo", None))
        self.assertEqual(self.ops.workspace_labels[self.workspace_id], result["workspace_label"])
        self.assertEqual(result["warning"],
                         f"{PermissionError(5, 'Access is denied')}; "
                         "target lane seo has no live coordinator; its unattended alert will fire")

    def test_delivered_question_relay_keeps_receipt_and_allows_handoff(self):
        self.prepare_handoff("question")
        self.ops.statuses["worker"] = "blocked"
        result = actions.relay("worker", "1", state_token="worker-state", lane="main", ops=self.ops)
        self.assertEqual(result["status"], "delivered")
        receipt = actions.worker_named("worker")["relay_request"]
        actions.handoff("worker", "seo", lane="main", ops=self.ops)
        self.assertEqual(actions.worker_named("worker")["relay_request"], receipt)
        self.assertEqual(actions.relay("worker", "1", state_token="worker-state", lane="seo", ops=self.ops), result)
        self.assertEqual(len(self.ops.sends), 2)

    def test_handoff_refuses_only_unsettled_relay_receipts(self):
        for status in ("delivery_unknown", "pending", "delivered", "confirmed", "failed", "superseded"):
            with self.subTest(status=status):
                self.prepare_handoff(lane="main", relay_request={"action_id": "relay"})
                registry.update(lambda doc: doc["actions"].update(relay={"status": status}))
                if status in {"delivery_unknown", "pending"}:
                    before = registry.load()
                    with self.assertRaisesRegex(actions.ActionError, "relay"):
                        actions.handoff("worker", "seo", lane="main", ops=self.ops)
                    self.assertEqual(registry.load(), before)
                else:
                    actions.handoff("worker", "seo", lane="main", ops=self.ops)
                    self.assertEqual(actions.worker_named("worker")["relay_request"], {"action_id": "relay"})

    def test_handoff_running_to_in_tool_does_not_require_old_token(self):
        self.prepare_handoff()
        original = self.ops.herdr

        def rename(*args, **kwargs):
            result = original(*args, **kwargs)
            if args[:2] == ("workspace", "rename"):
                actions.change_worker("worker", "in_tool")
            return result

        with mock.patch.object(self.ops, "herdr", side_effect=rename):
            actions.handoff("worker", "seo", lane="main", ops=self.ops)
        worker = actions.worker_named("worker")
        self.assertEqual((worker["state"], worker["lane"]), ("in_tool", "seo"))
        self.assertNotEqual(worker["state_token"], "worker-state")
        event = next(e for e in registry.read_events(0, lane="seo") if e["kind"] == "worker_handoff")
        self.assertEqual(event["payload"]["state_token"], worker["state_token"])

    def test_handoff_refuses_cleanup_pending_action_or_relay_before_external_ops(self):
        for fields, reason in (({"state": "cleaning"}, "clean"),
                               ({"state": "cleaned"}, "clean"),
                               ({"cleanup_from": {"owner": start._start_owner()}}, "clean"),
                               ({"pending_action_id": "pending"}, "delivery.*unknown"),
                               ({"relay_request": {"text": "queued answer"}}, "relay")):
            with self.subTest(fields=fields):
                self.prepare_handoff()
                registry.update(lambda doc: doc["actions"].update(pending={"status": "delivery_unknown"}))
                registry.update(lambda doc: doc["workers"]["worker"].update(fields))
                before = registry.load()
                with self.assertRaisesRegex(actions.ActionError, reason):
                    actions.handoff("worker", "seo", lane="main", ops=self.ops)
                self.assertEqual(registry.load(), before)
                self.assertTrue(all(call[0][:2] in {("tab", "list"), ("pane", "list")}
                                    for call in self.ops.calls))

                def clear(doc):
                    for key in fields:
                        if key != "state":
                            doc["workers"]["worker"].pop(key, None)

                registry.update(clear)

    def test_handoff_refuses_foreign_unknown_and_same_lane_without_mutation(self):
        self.prepare_handoff(lane="seo")
        for lane, target, reason in (("main", "app", "lane seo"), ("seo", "unknown", "Unknown lane"),
                                     ("seo", "seo", "same lane")):
            with self.subTest(lane=lane, target=target):
                before = registry.load()
                with self.assertRaisesRegex(actions.ActionError, reason):
                    actions.handoff("worker", target, lane=lane, ops=self.ops)
                self.assertEqual(registry.load(), before)
                self.assertTrue(all(call[0][:2] in {("tab", "list"), ("pane", "list")}
                                    for call in self.ops.calls))

    def test_cli_handoff_passes_resolved_lane_and_refuses_legacy(self):
        context = {"lane": "seo", "tab_id": "w1:t1", "pane_id": "w1:t1:p1", "workspace_id": "w1",
                   "controller": {"agent": "claude", "kind": "id", "value": "coordinator-session"},
                   "source": "tab label"}
        with mock.patch.object(herdr_coord.lanes, "resolve_context", return_value=context), \
                mock.patch.object(actions, "handoff", return_value={}) as run, \
                mock.patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(herdr_coord.main(["handoff", "worker", "app"]), 0)
            run.assert_called_once_with("worker", "app", lane="seo")
        before = registry.load()
        with mock.patch.object(adapters, "herdr", side_effect=AssertionError("no external operations")), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(herdr_coord.main(["handoff", "worker", "app", "--legacy"]), 1)
        self.assertIn("--legacy", json.loads(output.getvalue())["detail"])
        self.assertEqual(registry.load(), before)

    def test_agent_status_reads_producer_field_and_defaults_to_unknown(self):
        for key, agent in AGENTS.items():
            state = "done" if key == "done_form" else key  # a form open on a pane herdr reads done
            with self.subTest(state=key):
                self.assertEqual(actions.agent_status(agent), state)
                self.assertEqual(actions.agent_status(dict(agent, status="legacy")), state)
        self.assertEqual(actions.agent_status({}), "unknown")

    def test_visible_text_reads_plain_stdout_fixture(self):
        self.ops.visible = (FIXTURES / "herdr-agent-read-visible.txt").read_text(encoding="utf-8")
        self.assertEqual(actions.visible_text(self.worker, self.ops, default="unavailable"),
                         self.ops.visible.rstrip())
        self.assertEqual(self.ops.calls[-1],
                         (("agent", "read", "worker", "--source", "visible"),
                          {"timeout": start.COMMAND_TIMEOUT}))

    def test_visible_text_legacy_json_empty_and_failed_reads(self):
        legacy = {"result": {"text": "  Question\n1. A\n \t"}}
        for result, expected in (
            (adapters.CommandResult(True, 0, json.dumps(legacy), "", legacy), "  Question\n1. A"),
            (success(legacy), "  Question\n1. A"),
            (adapters.CommandResult(True, 0, "  Question\n1. A\n \t", ""), "  Question\n1. A"),
            (adapters.CommandResult(True, 0, " \n\t", ""), "unavailable"),
            (success({"result": {"text": " \n\t"}}), "unavailable"),
            (success({"result": {"text": None}}), "unavailable"),
            (adapters.CommandResult(False, 1, "partial output", "read failed"), "unavailable"),
        ):
            with self.subTest(result=result), mock.patch.object(self.ops, "herdr", return_value=result):
                self.assertEqual(actions.visible_text(self.worker, self.ops, default="unavailable"), expected)

    def test_coordinator_sends_clear_typed_turn_before_delivery(self):
        original = self.ops.herdr
        sends = []

        def inspect_send(*args, **kwargs):
            if args[:2] in {("agent", "prompt"), ("agent", "send-keys"), ("pane", "send-text")}:
                self.assertFalse(actions.worker_named("worker").get("typed_turn"))
                sends.append(args)
            return original(*args, **kwargs)

        cases = (("relay", "ended_without_proof"), ("relay", "question"), ("nudge", "running"),
                 ("resume", "quota_wait"), ("resume", "lost"))
        with mock.patch.object(self.ops, "herdr", side_effect=inspect_send):
            for kind, state in cases:
                with self.subTest(kind=kind, state=state):
                    token = f"{kind}-{state}"
                    self.set_state(state, typed_turn=True, state_token=token, pending_action_id=None)
                    self.ops.statuses["worker"] = "blocked" if state == "question" else "idle"
                    if kind == "relay":
                        result = actions.relay("worker", "1", state_token=token, ops=self.ops)
                    else:
                        result = getattr(actions, kind)("worker", ops=self.ops)
                    self.assertEqual(result["status"], "delivered")
                    self.assertFalse(actions.worker_named("worker").get("typed_turn"))
        self.assertEqual(len(sends), 6)  # The question relay sends an option and Enter.

    def test_session_rotation_clears_typed_turn_but_same_session_preserves_it(self):
        self.set_state("running", typed_turn=True)
        worker = actions.worker_named("worker")
        same = actions.refresh_session(worker, {"agent_session": {"value": "session-1"}}, now=100)
        self.assertIs(same["typed_turn"], True)
        rotated = actions.refresh_session(same, {"agent_session": {"value": "session-2"}}, now=101)
        self.assertEqual(rotated["session_id"], "session-2")
        self.assertFalse(rotated.get("typed_turn"))
        self.assertFalse(actions.worker_named("worker").get("typed_turn"))

    def test_backgrounded_session_follows_its_continued_in_handoff(self):
        # C9 worker, 2026-12-07: the old transcript ends on an unanswered tool call and a handoff,
        # herdr still names the old session, and the queued relay waited behind in_tool for hours.
        self.ops.write("session-1", [{"type": "continued-in", "sessionId": "session-1",
                                      "continuedInSessionId": "session-2"}], append=True)
        self.ops.write("session-2", [PROMPT])
        agent = actions.agent_info(actions.worker_named("worker"), self.ops)
        self.assertEqual(agent["agent_session"]["value"], "session-2")
        rotated = actions.refresh_session(actions.worker_named("worker"), agent, now=101)
        self.assertEqual(rotated["session_id"], "session-2")
        # A session resumed after its handoff is live again and keeps its own id.
        self.ops.write("session-3", [{"type": "continued-in", "continuedInSessionId": "session-4"}, PROMPT])
        self.ops.sessions["worker"] = "session-3"
        self.assertEqual(actions.agent_info(rotated, self.ops)["agent_session"]["value"], "session-3")

    def test_nudge_retry_is_not_new_action_but_same_wording_can_be_new(self):
        first = actions.nudge("worker", ops=self.ops, action_id="n1")
        self.assertEqual(first["status"], "delivered")
        self.assertEqual(actions.nudge("worker", ops=self.ops, action_id="n1")["id"], "n1")
        self.assertEqual(len(self.ops.sends), 1)
        second = actions.nudge("worker", ops=self.ops)
        self.assertNotEqual(second["id"], first["id"])
        self.assertEqual(len(self.ops.sends), 2)
        self.assertEqual(self.ops.sends[0][3], self.ops.sends[1][3])

    def test_timeout_is_durable_unknown_and_never_retried(self):
        self.ops.error = "timeout"
        action = actions.nudge("worker", ops=self.ops, action_id="unknown")
        self.assertEqual(action["status"], "delivery_unknown")
        self.ops.error = None
        actions.nudge("worker", ops=self.ops, action_id="unknown")
        self.assertEqual(len(self.ops.sends), 1)
        with self.assertRaises(actions.ActionError):
            actions.nudge("worker", ops=self.ops)

    def test_delayed_delivery_reconciles_without_resend_and_binds_position(self):
        old = copy.deepcopy(PROMPT)
        old["message"]["content"] = actions.NUDGE_TEXT
        self.ops.write("session-1", [old])
        self.ops.confirm = False
        action = actions.nudge("worker", ops=self.ops, action_id="late")
        self.assertEqual(action["status"], "delivery_unknown")
        self.ops.write("session-1", [old], append=True)
        self.assertEqual(actions.nudge("worker", ops=self.ops, action_id="late")["status"], "delivered")
        self.assertEqual(len(self.ops.sends), 1)

    def test_screen_form_is_read_when_the_transcript_has_none(self):
        screen = (FIXTURES / "screen-form-reasked.txt").read_text(encoding="utf-8")
        self.assertEqual(actions.screen_form_lines(screen), [
            "Form (from the worker's screen):",
            "[Empty state] When the planning page has no items yet, which empty-state message should users see?",
            "  1. Start by adding a funder (coordinator recommends): It points users to their first action "
            "instead of only saying the page is empty.",
            "  2. Nothing here yet: A neutral message that only says the page is empty.",
        ])
        self.assertEqual(actions.screen_form_lines("no form here\nEnter to select later"), [])
        self.assertEqual(actions.screen_form_lines(""), [])

    def test_screen_form_reads_an_ask_header_form(self):
        # C21 worker, 2026-12-08 (Claude Code 2.1.337): herdr read the pane as idle, and a relay
        # was refused because this layout was not recognised as an open form.
        screen = (FIXTURES / "screen-form-ask-header.txt").read_text(encoding="utf-8")
        self.assertTrue(actions.screen_shows_form(screen))
        lines = actions.screen_form_lines(screen)
        self.assertTrue(lines[1].startswith("[Section] For holding findings per section"))
        self.assertEqual([line.split(":")[0] for line in lines[2:]],
                         ["  1. Product stage", "  2. Lane", "  3. Stage, mapped to its lane"])

    def test_screen_form_reads_a_tabbed_ask_header_form(self):
        # C9 worker, 2026-12-09: a three-question form in this layout was refused a plain relay (it has
        # tabs) and a --dismiss-form relay (not recognised as open), so no answer could get in.
        screen = (FIXTURES / "screen-form-ask-tabs.txt").read_text(encoding="utf-8")
        self.assertTrue(actions.screen_shows_form(screen))
        lines = actions.screen_form_lines(screen)
        self.assertTrue(lines[1].startswith("[Fax flag / Since 1984 / Name guard] #3700: a blank portal field"))
        self.assertEqual([line.split(":")[0] for line in lines[2:]],
                         ["  1. Type it in the field (Recommended)", "  2. Save as stated answer", "  3. Flag only"])
        # Still open while an answer is typed into its free-text option.
        typing = (FIXTURES / "screen-form-ask-tabs-typing.txt").read_text(encoding="utf-8")
        self.assertTrue(actions.screen_shows_form(typing))

    def test_screen_form_reads_a_lowercase_footer(self):
        # c11 workers, 2026-12-10: the footer read "enter to select · esc to cancel"; herdr showed the
        # panes idle, so four open forms raised no question event.
        for name, option in (("screen-form-lowercase-footer.txt", "1. First paying customer (Recommended)"),
                             ("screen-form-lowercase-multiselect.txt", "1. Sign up + onboarding")):
            with self.subTest(name):
                screen = (FIXTURES / name).read_text(encoding="utf-8")
                self.assertTrue(actions.screen_shows_form(screen))
                self.assertIn(option, "\n".join(actions.screen_form_lines(screen)))

    def test_screen_form_reads_a_tabbed_form(self):
        screen = (FIXTURES / "herdr-agent-read-tabbed-form.txt").read_text(encoding="utf-8")
        lines = actions.screen_form_lines(screen)
        self.assertTrue(lines[1].startswith("[Third arm Proposed] Three proposed fixes came only from"))
        self.assertTrue(lines[1].endswith("Which should I apply?"))
        self.assertEqual([line.split(":")[0] for line in lines[2:]],
                         ["  1. Retrieval-health checks", "  2. One item per harvest row",
                          "  3. X-test exception wording"])

    def test_screen_form_never_reaches_into_an_earlier_form(self):
        old = (FIXTURES / "screen-form-reasked.txt").read_text(encoding="utf-8")
        new = "\n".join([" ☐ Export", "│ Include drafts in the export?", "❯ 1. Yes", "  2. No",
                         "Enter to select · ↑/↓ to navigate · Esc to cancel"])
        lines = actions.screen_form_lines(old + "\n" + new)
        self.assertEqual(lines, ["Form (from the worker's screen):", "[Export] Include drafts in the export?",
                                 "  1. Yes", "  2. No"])
        self.assertNotIn("coordinator recommends", "\n".join(lines))

    def test_screen_form_reads_a_question_drawn_without_a_bar(self):
        # As drawn in the 2026-11-18 whosup test session (Claude Code 2.1.327).
        screen = "\n".join([" ☐ Empty state",
                            "Test: which empty-state message should users see on the planning page?",
                            "❯ 1. Nothing here yet", "     Neutral empty-state message.",
                            "  2. Start by adding a funder",
                            "     Action-oriented empty-state message that prompts the next step.",
                            "  3. Type something.",
                            "─────────────────────────", "  4. Chat about this",
                            "Enter to select · ↑/↓ to navigate · Esc to cancel"])
        self.assertEqual(actions.screen_form_lines(screen), [
            "Form (from the worker's screen):",
            "[Empty state] Test: which empty-state message should users see on the planning page?",
            "  1. Nothing here yet: Neutral empty-state message.",
            "  2. Start by adding a funder: Action-oriented empty-state message that prompts the next step.",
        ])

    def test_screen_form_keeps_a_numbered_description_with_its_option(self):
        screen = "\n".join([" ☐ Order", "│ Which order?", "❯ 1. Fast first",
                            "     1. Ship the cache, then 2. the index.", "  2. Safe first",
                            "Enter to select · ↑/↓ to navigate · Esc to cancel"])
        self.assertEqual(actions.screen_form_lines(screen)[2:],
                         ["  1. Fast first: 1. Ship the cache, then 2. the index.", "  2. Safe first"])

    def test_question_numeric_and_exact_free_text_use_form(self):
        for text, expected in [
            ("1", [("agent", "send-keys", "worker", "1"),
                   ("agent", "send-keys", "worker", "enter")]),
            ("Drew's exact words", [("agent", "send-keys", "worker", "3"),
                                    ("pane", "send-text", AGENTS["blocked"]["pane_id"], "Drew's exact words"),
                                    ("agent", "send-keys", "worker", "enter")]),
        ]:
            with self.subTest(text=text):
                self.set_state("question", state_token=text, pending_action_id=None)
                self.ops.statuses["worker"] = "blocked"
                self.ops.form_text = text
                before = len(self.ops.sends)
                result = actions.relay("worker", text, state_token=text, ops=self.ops)
                self.assertEqual(result["status"], "delivered")
                self.assertEqual(self.ops.sends[before:], expected)
                self.assertEqual(registry.load()["workers"]["worker"]["state"], "running")

    def test_first_free_text_relay_uses_refreshed_pane(self):
        self.set_state("question")
        self.ops.statuses["worker"] = "blocked"
        self.ops.form_text = "Drew's first answer"
        pane = AGENTS["blocked"]["pane_id"]
        self.assertNotEqual(actions.worker_named("worker")["pane_id"], pane)
        original = self.ops.herdr

        def herdr(*args, **kwargs):
            if args[:2] == ("pane", "send-text"):
                self.assertEqual(args[2], pane, "send targeted a stale pane")
            return original(*args, **kwargs)

        with mock.patch.object(self.ops, "herdr", side_effect=herdr):
            result = actions.relay("worker", self.ops.form_text, state_token="worker-state", ops=self.ops)
        self.assertEqual(result["status"], "delivered")
        self.assertEqual(self.ops.sends[1], ("pane", "send-text", pane, self.ops.form_text))
        self.assertEqual(actions.worker_named("worker")["pane_id"], pane)

    def test_free_text_uses_the_live_form_below_an_older_menu(self):
        # Hand-written screen: an earlier answered menu above the live form.
        self.ops.visible = ("Earlier question?\n1. Yes\n2. Type something.\n\n"
                            "Current question?\n1. A\n2. B\n3. C\n4. Type something.")
        self.set_state("question", state_token="tok", pending_action_id=None)
        self.ops.statuses["worker"] = "blocked"
        self.ops.form_text = "my words"
        actions.relay("worker", "my words", state_token="tok", ops=self.ops)
        self.assertEqual([call[3] for call in self.ops.sends], ["4", "my words", "enter"])

    def test_missing_free_text_option_refuses_without_sending(self):
        self.set_state("question")
        self.ops.statuses["worker"] = "blocked"
        self.ops.visible = "No recognizable free-text option"
        with self.assertRaisesRegex(actions.ActionError, "Cannot identify the form's free-text option"):
            actions.relay("worker", "words", state_token="worker-state", ops=self.ops)
        self.assertFalse(self.ops.sends)
        self.assertFalse(registry.load()["actions"])

    def test_missing_pane_id_refuses_typed_form_without_sending(self):
        self.set_state("question")
        self.ops.statuses["worker"] = "blocked"
        for pane_id in (None, ""):
            with self.subTest(pane_id=pane_id):
                registry.update(lambda doc: doc["workers"]["worker"].update(pane_id=pane_id))
                with self.assertRaisesRegex(actions.ActionError, "requires a worker pane_id"):
                    actions.relay("worker", "words", state_token="worker-state", ops=self.ops)
                self.assertFalse(self.ops.sends)
                self.assertFalse(registry.load()["actions"])
        registry.update(lambda doc: doc["workers"]["worker"].pop("pane_id"))
        with self.assertRaisesRegex(actions.ActionError, "requires a worker pane_id"):
            actions.relay("worker", "words", state_token="worker-state", ops=self.ops)
        self.assertFalse(self.ops.sends)
        self.assertFalse(registry.load()["actions"])
        # A numeric answer uses only key names and needs no pane id.
        self.assertEqual(actions.relay("worker", "1", state_token="worker-state", ops=self.ops)["status"],
                         "delivered")

    def test_text_step_rejection_fails_once_and_fresh_relay_is_accepted(self):
        self.set_state("question", state_token="q1")
        self.ops.statuses["worker"] = "blocked"
        rejection = {"error": {"code": "invalid_key", "message": "unsupported key words"},
                     "id": "cli:pane:send-text"}
        self.ops.send_results[("pane", "send-text")] = adapters.CommandResult(
            False, 1, json.dumps(rejection), "", rejection,
            error_code="invalid_key", error_message="unsupported key words")
        first = actions.relay("worker", "words", state_token="q1", ops=self.ops, action_id="rejected")
        self.assertEqual(first["status"], "failed")
        self.assertEqual(first["reason"], "invalid_key: unsupported key words")
        self.assertEqual(first["steps_sent"], ["3"])
        self.assertEqual(first["last_send"], ["pane", "send-text", AGENTS["blocked"]["pane_id"], "words"])
        self.assertNotIn("pending_action_id", registry.load()["workers"]["worker"])
        events = [e for e in registry.read_events(0) if e["kind"] == "delivery_failed"]
        self.assertEqual(len(events), 1)
        payload = events[0]["payload"]
        self.assertEqual(payload["worker_id"], "worker")
        self.assertEqual(payload["agent_name"], "worker")
        self.assertEqual(payload["action_id"], "rejected")
        self.assertEqual(payload["reason"], first["reason"])
        self.assertEqual(payload["steps_sent"], ["3"])
        self.assertTrue(payload["partial"])
        self.assertIn("check the pane", payload["detail"])
        self.assertFalse(any(e["kind"] == "delivery_unknown" for e in registry.read_events(0)))
        self.assertEqual(self.ops.sends, [("agent", "send-keys", "worker", "3"),
                                         ("pane", "send-text", AGENTS["blocked"]["pane_id"], "words")])
        self.ops.send_results.clear()
        # Neither replay nor reconciliation retries the failed action.
        self.assertEqual(actions.relay("worker", "words", state_token="q1", ops=self.ops)["status"], "failed")
        self.assertEqual(actions.reconcile_action("rejected", ops=self.ops)["status"], "failed")
        self.assertEqual(len(self.ops.sends), 2)
        self.set_state("question", state_token="q2")
        self.ops.form_text = "words"
        fresh = actions.relay("worker", "words", state_token="q2", ops=self.ops)
        self.assertEqual(fresh["status"], "delivered")
        self.assertNotEqual(fresh["id"], first["id"])
        self.assertEqual(len(self.ops.sends), 5)
        # Matching later transcript content cannot change the failed receipt.
        self.assertEqual(actions.reconcile_action("rejected", ops=self.ops)["status"], "failed")
        self.assertEqual(sum(e["kind"] == "delivery_failed" for e in registry.read_events(0)), 1)

    def test_rejection_before_any_step_reports_no_partial_delivery(self):
        self.set_state("question")
        self.ops.statuses["worker"] = "blocked"
        self.ops.send_results[("agent", "send-keys")] = adapters.CommandResult(
            False, 1, "", "", error_code="invalid_key", error_message="unsupported key 1")
        action = actions.relay("worker", "1", state_token="worker-state", ops=self.ops)
        self.assertEqual(action["status"], "failed")
        self.assertEqual(action["steps_sent"], [])
        event = next(e for e in registry.read_events(0) if e["kind"] == "delivery_failed")
        self.assertFalse(event["payload"]["partial"])
        self.assertIn("No earlier steps were applied", event["payload"]["detail"])
        self.assertEqual(len(self.ops.sends), 1)

    def test_uncertain_text_step_stays_unknown_and_blocks_later_sends(self):
        for failure in (
            adapters.CommandResult(False, None, "", "", error_code="timeout", error_message="timeout"),
            adapters.CommandResult(False, None, "", "", error_code="command_not_found", error_message="OS error"),
            adapters.CommandResult(False, 1, "", "", error_code="command_failed", error_message="no output"),
            adapters.CommandResult(False, 1, "", ""),
            adapters.CommandResult(False, 1, "", "", error_code=""),
            OSError("broken pipe"),
            TimeoutError("timed out"),
        ):
            with self.subTest(failure=failure):
                registry.update(lambda doc: doc["actions"].clear())
                self.set_state("question", state_token="q1", pending_action_id=None)
                self.ops.statuses["worker"] = "blocked"
                self.ops.sends.clear()
                self.ops.send_results[("pane", "send-text")] = failure
                action = actions.relay("worker", "words", state_token="q1", ops=self.ops)
                self.assertEqual(action["status"], "delivery_unknown")
                self.assertEqual(action["steps_sent"], ["3"])
                self.assertEqual(len(self.ops.sends), 2)
                self.assertEqual(actions.reconcile_action(action["id"], ops=self.ops)["status"], "delivery_unknown")
                self.set_state("question", state_token="q2")
                with self.assertRaisesRegex(actions.ActionError, "Previous action delivery is unknown"):
                    actions.relay("worker", "new words", state_token="q2", ops=self.ops)
                self.assertEqual(len(self.ops.sends), 2)
        self.assertFalse(any(e["kind"] == "delivery_failed" for e in registry.read_events(0)))

    def test_a_compaction_summary_never_confirms_a_send(self):
        action = {"transcript_position": 0, "text": "Yes on all of those"}
        summary = {"type": "user", "isSidechain": False, "isCompactSummary": True,
                   "message": {"role": "user", "content": "Yes on all of those"}}
        self.assertFalse(actions._confirmed(action, [summary]))
        self.assertTrue(actions._confirmed(action, [dict(summary, isCompactSummary=False)]))

    def test_a_relay_that_never_reached_a_send_fails_instead_of_blocking_later_relays(self):
        # c22-s6-intake-questions, 2026-12-09: the registry lock timed out before the first step, so
        # nothing was typed, yet the relay stayed unknown and refused every later relay.
        self.set_state("question", state_token="q1")
        self.ops.statuses["worker"] = "blocked"
        self.ops.write("session-1", [PROMPT])
        original = registry.update
        def locked(change):
            if getattr(change, "__name__", "") == "record_send":
                raise TimeoutError("Timed out acquiring registry lock")
            return original(change)
        with mock.patch.object(registry, "update", side_effect=locked):
            action = actions.relay("worker", "go ahead", state_token="q1", ops=self.ops)
        self.assertEqual(action["status"], "failed")
        self.assertIn("nothing was typed", action["reason"])
        self.assertFalse(self.ops.sends)
        actions.relay("worker", "1", state_token="q1", ops=self.ops)
        self.assertTrue(self.ops.sends)
        # One already stuck that way clears when the next relay reconciles it.
        stuck = {"id": "stuck", "worker_id": "worker", "kind": "relay", "text": "go", "session_id": "session-1",
                 "state_token": "q1", "transcript_position": 1, "transport": "dismiss",
                 "status": "delivery_unknown", "steps_sent": [], "reason": "Timed out acquiring registry lock"}
        self.set_state("question", state_token="q2")
        registry.update(lambda doc: (doc["actions"].update({"stuck": stuck}),
                                     doc["workers"]["worker"].update(pending_action_id="stuck")))
        self.ops.sends.clear()
        self.ops.statuses["worker"] = "blocked"
        actions.relay("worker", "2", state_token="q2", ops=self.ops)
        self.assertEqual(registry.load()["actions"]["stuck"]["status"], "failed")
        self.assertTrue(self.ops.sends)

    def test_fresh_rebinds_to_a_newer_complete_note_beside_the_bound_one(self):
        # Live 12-13 (C25): a refusal for unpushed commits left the session bound to its first
        # note, and the worker's second handoff was refused for naming its own newer note.
        bound = self._fresh_fixture()
        newer = bound.parent / "pr-step.md"
        state_path = bound.parent / ".state" / "session-1.json"
        other = bound.parent / ".state" / "session-9.json"
        closing = f"Handoff saved.\n\n```\n/ce-handoff resume {newer}\n```"
        complete = bound.read_text(encoding="utf-8")
        for case, text, claimed in (("incomplete", "## Decisions", False), ("bound elsewhere", complete, True)):
            with self.subTest(case=case):
                self._fresh_fixture(closing=closing)
                newer.write_text(text, encoding="utf-8")
                other.write_text(json.dumps({"pending": {"note_path": str(newer)}} if claimed else {}), encoding="utf-8")
                with self._fresh_worktree(), self.assertRaisesRegex(actions.ActionError, "bound handoff note"):
                    actions.fresh("worker", lane="main", ops=self.ops)
                self.assertEqual(json.loads(state_path.read_text())["pending"]["note_path"], str(bound))
                self.assertFalse(self.ops.sends)
        other.unlink()
        self._fresh_fixture(closing=closing)
        newer.write_text(complete, encoding="utf-8")
        with self._fresh_worktree():
            result = actions.fresh("worker", lane="main", ops=self.ops)
        self.assertEqual(result["state"], "delivered")
        self.assertEqual([send[3] for send in self.ops.sends], [f"/ce-handoff resume {newer}"])
        self.assertEqual(json.loads(state_path.read_text())["pending"]["note_path"], str(newer))

    def _stage_relay_fixture(self, text, *, skill, refused_at="2026-12-10T17:30:05+00:00", transport="prompt"):
        root = Path(self.temp.name) / "handoffs"
        self.enterContext(mock.patch.dict(os.environ, HERDR_COORD_HANDOFFS=str(root)))
        state_path = root / ".state" / "session-1.json"
        state_path.parent.mkdir(parents=True, exist_ok=True)
        note = root / "session-1.md"
        state_path.write_text(json.dumps({"pending": {"skill": skill, "refused_at": refused_at,
                                                      "note_path": str(note)}}), encoding="utf-8")
        action = {"id": "stage-relay", "worker_id": "worker", "kind": "relay", "text": text,
                  "session_id": "session-1", "state_token": "q1", "transcript_position": 1,
                  "transport": transport, "status": "delivery_unknown", "steps_sent": ["3"],
                  "created_at": 1796923805.75}  # 2026-12-10T17:30:05.750+00:00
        registry.update(lambda doc: doc["actions"].update({action["id"]: action}))
        self.set_state("question", state_token="q2", pending_action_id=action["id"])
        return action["id"], note

    def test_a_refused_stage_relay_fails_and_allows_the_next_relay(self):
        action_id, note = self._stage_relay_fixture("/ce-code-review x", skill="ce-code-review")
        self.ops.statuses["worker"] = "blocked"
        actions.relay("worker", f"Write the handoff note to {note}", state_token="q2", ops=self.ops)

        action = registry.load()["actions"][action_id]
        self.assertEqual(action["status"], "failed")
        self.assertEqual(action["reason"], "stage-context hook refused /ce-code-review; the worker did not see "
                         f"the refusal. Relay a plain instruction to write the handoff note to {note}, then run fresh.")
        self.assertTrue(any(event["kind"] == "delivery_failed" and event["payload"]["action_id"] == action_id
                            and event["payload"]["reason"] == action["reason"] for event in registry.read_events(0)))
        self.assertTrue(self.ops.sends)

    def test_stage_refusal_requires_a_matching_unconfirmed_relay(self):
        command = "/compound-engineering:ce-work"
        recorded = copy.deepcopy(PROMPT)
        recorded["message"]["content"] = (f"<command-name>{command}</command-name>"
                                          "<command-args></command-args>")
        for text, options, records, status in (
            (command, {"skill": "ce-work", "refused_at": "2026-12-10T17:30:04+00:00"},
             [PROMPT], "delivery_unknown"),
            (command, {"skill": "ce-plan"}, [PROMPT], "delivery_unknown"),
            ("Please continue", {"skill": "ce-work"}, [PROMPT], "delivery_unknown"),
            ("/ce-handoff resume note.md", {"skill": "ce-work"}, [PROMPT], "delivery_unknown"),
            (command, {"skill": "ce-work", "transport": "form"}, [PROMPT], "delivery_unknown"),
            (command, {"skill": "ce-work"}, [PROMPT, recorded], "delivered"),
            (command, {"skill": "ce-work"}, [PROMPT], "failed"),
        ):
            with self.subTest(text=text, options=options, status=status):
                action_id, _ = self._stage_relay_fixture(text, **options)
                action = actions.reconcile_action(action_id, ops=self.ops, records=records)
                self.assertEqual(action["status"], status)

    def test_relay_confirms_a_delivered_unknown_action_instead_of_refusing(self):
        # Live: norm-308's relay arrived but stayed delivery_unknown, so every later relay was
        # refused until the watcher reconciled it.
        self.set_state("question", state_token="q1")
        self.ops.statuses["worker"] = "blocked"
        self.ops.write("session-1", [PROMPT])
        first = {"id": "earlier", "worker_id": "worker", "kind": "relay", "text": "go ahead",
                 "session_id": "session-1", "state_token": "q1", "transcript_position": 1,
                 "transport": "prompt", "status": "delivery_unknown", "reason": "Send timed out"}
        registry.update(lambda doc: (doc["actions"].update({"earlier": first}),
                                     doc["workers"]["worker"].update(pending_action_id="earlier")))
        with self.assertRaisesRegex(actions.ActionError, "Previous action delivery is unknown"):
            actions.relay("worker", "1", state_token="q1", ops=self.ops)
        delivered = copy.deepcopy(PROMPT)
        delivered["message"]["content"] = "go ahead"
        self.ops.write("session-1", [delivered], append=True)
        actions.relay("worker", "1", state_token="q1", ops=self.ops)
        self.assertEqual(registry.load()["actions"]["earlier"]["status"], "delivered")
        self.assertTrue(self.ops.sends)

    def test_a_relayed_skill_command_is_confirmed_from_its_command_record(self):
        # c11-idea1, 2026-11-25: "/ce-brainstorm <brief>" relayed to a fresh ad-hoc worker arrived,
        # but stayed delivery_unknown, so every later relay to that worker, its form answer
        # included, was refused. Claude Code records the command by its resolved name and args.
        brief = "Idea 1: spillover runner pool.\nRead the brief first."

        def command(name, args, message=True):
            record = copy.deepcopy(PROMPT)
            record["message"]["content"] = ((f"<command-message>{name.lstrip('/')}</command-message>\n" if message else "")
                                            + f"<command-name>{name}</command-name>\n<command-args>{args}</command-args>")
            return record

        action = {"transcript_position": 0, "text": f"/ce-brainstorm {brief}", "transport": "prompt"}
        expansion = copy.deepcopy(PROMPT)
        expansion["message"]["content"] = "Base directory for this skill: /skills/ce-brainstorm"
        expansion["isMeta"] = True
        for record, expected in ((command("/compound-engineering:ce-brainstorm", brief), True),
                                 (command("/ce-brainstorm", brief, message=False), True),
                                 (command("/compound-engineering:ce-brainstorm", brief + " more"), False),
                                 (command("/compound-engineering:ce-plan", brief), False)):
            with self.subTest(content=record["message"]["content"][:70]):
                self.assertIs(actions._confirmed(action, [record, expansion]), expected)
        # A qualified name must match in full: another plugin's skill of the same short name is not it.
        qualified = {"transcript_position": 0, "text": f"/compound-engineering:ce-brainstorm {brief}",
                     "transport": "prompt"}
        self.assertTrue(actions._confirmed(qualified, [command("/compound-engineering:ce-brainstorm", brief)]))
        self.assertFalse(actions._confirmed(qualified, [command("/other-plugin:ce-brainstorm", brief)]))
        bare = {"transcript_position": 0, "text": "/ce-review", "transport": "prompt"}
        self.assertTrue(actions._confirmed(bare, [command("/compound-engineering:ce-review", "")]))
        # Plain text that merely mentions a command is not confirmed by the command record.
        plain = {"transcript_position": 0, "text": "please run ce-brainstorm", "transport": "prompt"}
        self.assertFalse(actions._confirmed(plain, [command("/compound-engineering:ce-brainstorm", "")]))

    def test_a_stuck_skill_command_relay_clears_on_the_next_reconcile(self):
        # The watcher reconciles a delivery_unknown action every poll; once the command record
        # matches, the action is delivered and the worker's next relay is no longer refused.
        self.set_state("question", state_token="q1")
        self.ops.statuses["worker"] = "blocked"
        record = copy.deepcopy(PROMPT)
        record["message"]["content"] = ("<command-message>compound-engineering:ce-brainstorm</command-message>\n"
                                        "<command-name>/compound-engineering:ce-brainstorm</command-name>\n"
                                        "<command-args>Idea 1.</command-args>")
        self.ops.write("session-1", [PROMPT, record])
        stuck = {"id": "stuck", "worker_id": "worker", "kind": "relay", "text": "/ce-brainstorm Idea 1.",
                 "session_id": "session-1", "state_token": "q0", "transcript_position": 1,
                 "transport": "prompt", "status": "delivery_unknown", "reason": "awaiting transcript confirmation"}
        registry.update(lambda doc: (doc["actions"].update({"stuck": stuck}),
                                     doc["workers"]["worker"].update(pending_action_id="stuck")))
        self.assertEqual(actions.reconcile_action("stuck", ops=self.ops)["status"], "delivered")
        self.assertNotIn("pending_action_id", registry.load()["workers"]["worker"])

    def test_a_relayed_permission_answer_is_confirmed_by_the_waiting_tools_result(self):
        # c10-cli-pr6-approvals, 2026-11-25: "1" answered a Bash permission prompt, which records
        # only the tool's result, so the relay stayed delivery_unknown and refused every later one.
        sidechain = copy.deepcopy(RESULT)
        sidechain["isSidechain"] = True

        def beside(record, message=TOOL["message"]["id"], call="toolu_parallel"):
            # A parallel call: another record of the same assistant message.
            other = copy.deepcopy(record)
            other["message"]["id"] = message
            for block in other["message"]["content"]:
                if block.get("type") == "tool_use":
                    block["id"] = call
            return other

        other_result = copy.deepcopy(RESULT)
        for block in other_result["message"]["content"]:
            block["tool_use_id"] = "toolu_parallel"
        old_call = beside(TOOL, message="msg_older")
        cases = (
            ("the waiting tool's result follows the send, and the worker goes on", "1", [TOOL], [RESULT, END], True),
            ("the result alone: an unwritten question may still be open", "1", [TOOL], [RESULT], False),
            ("another call of the same message is written late", "1", [TOOL], [RESULT, beside(ASK), END], False),
            ("a: two calls open, only the other one finishes", "1", [TOOL, beside(TOOL)], [RESULT, END], False),
            ("a: two calls open, both finish", "1", [TOOL, beside(TOOL)], [RESULT, other_result, END], False),
            ("a: the other call finished before the send", "1", [TOOL, beside(TOOL), other_result], [RESULT, END], True),
            ("b: a question is open beside the call that finishes", "1", [TOOL, beside(ASK)], [RESULT, END], False),
            ("b: the question was asked first", "1", [beside(ASK), TOOL], [RESULT, END], False),
            ("an older call that never got a result is not waiting", "1", [old_call, TOOL], [RESULT, END], True),
            ("a late result of an older call proves nothing", "1", [old_call, TOOL], [other_result, END], False),
            ("the tool finished before the send", "1", [TOOL, RESULT], [END], False),
            ("the tool is still waiting", "1", [TOOL], [END], False),
            ("only a sidechain result follows", "1", [TOOL], [sidechain, END], False),
            ("an AskUserQuestion answer that does not match", "9", [ASK], [ANSWER], False),
        )
        for name, text, before, after, expected in cases:
            with self.subTest(name):
                action = {"transcript_position": len(before), "text": text, "transport": "form"}
                self.assertEqual(actions._confirmed(action, before + after), expected)

    def test_a_stuck_permission_relay_clears_on_the_next_reconcile(self):
        self.set_state("question", state_token="q1")
        self.ops.write("session-1", [PROMPT, TOOL, RESULT, END])
        stuck = {"id": "stuck", "worker_id": "worker", "kind": "relay", "text": "1",
                 "session_id": "session-1", "state_token": "q0", "transcript_position": 2,
                 "transport": "form", "status": "delivery_unknown", "reason": "awaiting transcript confirmation"}
        registry.update(lambda doc: (doc["actions"].update({"stuck": stuck}),
                                     doc["workers"]["worker"].update(pending_action_id="stuck")))
        self.assertEqual(actions.reconcile_action("stuck", ops=self.ops)["status"], "delivered")
        self.assertNotIn("pending_action_id", registry.load()["workers"]["worker"])

    def test_a_prompt_relay_typed_into_an_unwritten_form_clears_on_the_next_reconcile(self):
        # c5-planning-broad-brush, 2026-12-01: the form was written after the send, with the relay as its answer.
        self.set_state("ended_without_proof", state_token="e1")
        question = ASK["message"]["content"][0]["input"]["questions"][0]["question"]
        text = "Keep the length target editable in place, with Chat as an extra way."
        answer = copy.deepcopy(ANSWER)
        # The parser reads questions from the assistant tool_use, so toolUseResult.questions stays empty here.
        answer["toolUseResult"] = {"questions": [], "answers": {question: text}, "annotations": {}}
        self.ops.write("session-1", [PROMPT, END, ASK, answer])
        stuck = {"id": "stuck", "worker_id": "worker", "kind": "relay", "text": text,
                 "session_id": "session-1", "state_token": "e1", "transcript_position": 2,
                 "transport": "prompt", "status": "delivery_unknown", "reason": "awaiting transcript confirmation"}
        registry.update(lambda doc: (doc["actions"].update({"stuck": stuck}),
                                     doc["workers"]["worker"].update(pending_action_id="stuck")))
        self.assertEqual(actions.reconcile_action("stuck", ops=self.ops)["status"], "delivered")
        self.assertNotIn("pending_action_id", registry.load()["workers"]["worker"])
        # Only the recorded answer confirms; other text against the same record does not.
        other = dict(stuck, id="other", text="Something Drew never said.")
        self.assertFalse(actions._confirmed(other, [PROMPT, END, ASK, answer]))
        # A multi-select records typed text as one quoted item, alone or beside ticked labels (c11-D,
        # 2026-12-10: the relay stayed unknown and every later relay queued behind it).
        multi = copy.deepcopy(ASK)
        multi["message"]["content"][0]["input"]["questions"][0]["multiSelect"] = True
        for recorded, expected in ((f'"{text}"', True), (f'Sign up, "{text}"', True),
                                   (f'"{text}", Upload', True), (f'"Earlier: {text}"', False), (text, True)):
            with self.subTest(recorded=recorded):
                picked = copy.deepcopy(answer)
                picked["toolUseResult"]["answers"] = {question: recorded}
                self.assertEqual(actions._confirmed(stuck, [PROMPT, END, multi, picked]), expected)

    def test_a_relay_held_in_the_input_queue_behind_an_open_form_is_confirmed(self):
        # c9 website acquisition, 2026-12-04: the relay landed mid-turn and was written only as a
        # queue-operation enqueue; the turn then opened a form (written only once answered), which held
        # the queued prompt back, and the unconfirmed relay refused every answer to that form.
        text = "Coordinator relaying Drew's words for the plan: the free tier is the baseline."
        shape = [json.loads(line.replace("RELAY_TEXT", text)) for line in
                 (FIXTURES / "relay-enqueued-while-form-unwritten.jsonl").read_text(encoding="utf-8").splitlines()]
        enqueue = shape[2]
        # The same words already queued once before this send prove nothing about it.
        self.ops.write("session-1", [PROMPT, *shape[:3]])
        self.set_state("waiting_background", state_token="w1")
        self.ops.confirm = False  # the pane takes the text; the transcript writes no prompt for it
        action = actions.relay("worker", text, state_token="w1", ops=self.ops)
        self.assertEqual(action["status"], "delivery_unknown")
        self.assertEqual([call[1] for call in self.ops.sends], ["prompt"])
        # The transcript as it then stood: the form is unwritten, and no prompt record carries the relay.
        self.ops.write("session-1", [shape[0], shape[1], shape[3]], append=True)
        self.assertFalse(transcript.open_form_questions(actions.records_for(self.worker, self.ops)))
        self.assertEqual(actions.reconcile_action(action["id"], ops=self.ops)["status"], "delivery_unknown")
        # Other words in the queue prove nothing either.
        self.ops.write("session-1", [dict(enqueue, content="Words that were never relayed.")], append=True)
        self.assertEqual(actions.reconcile_action(action["id"], ops=self.ops)["status"], "delivery_unknown")
        self.ops.write("session-1", [enqueue], append=True)
        # A nudge types the same words every time, so a queued copy cannot be told from another's.
        nudge = dict(registry.load()["actions"][action["id"]], kind="nudge")
        self.assertFalse(actions._enqueued(nudge, self.worker, self.ops))
        self.assertEqual(actions.reconcile_action(action["id"], ops=self.ops)["status"], "delivered")
        self.assertNotIn("pending_action_id", registry.load()["workers"]["worker"])
        self.assertEqual(len(self.ops.sends), 1)

    def test_a_refused_relay_leaves_no_trace(self):
        # c9 website acquisition, 2026-12-04: a probe refused behind an unconfirmed relay stayed on
        # the worker as its relay_request.
        self.set_state("question", state_token="q1")
        self.ops.statuses["worker"] = "blocked"
        held = {"id": "held", "worker_id": "worker", "kind": "relay", "text": "never confirmed",
                "session_id": "session-1", "state_token": "q0", "transcript_position": 1,
                "transport": "prompt", "status": "delivery_unknown", "reason": "Send timed out"}
        request = {"action_id": "held", "text": "never confirmed", "state_token": "q0"}
        registry.update(lambda doc: (doc["actions"].update({"held": held}),
                                     doc["workers"]["worker"].update(pending_action_id="held",
                                                                     relay_request=request)))
        # A send refreshes the worker's pane identity first; that is not the relay's trace.
        relay_fields = ("relay_request", "pending_action_id", "queued_relay", "state", "state_token",
                        "reopened_at", "reopen_action_id")
        before = copy.deepcopy(registry.load())
        for dismiss in (False, True):
            with self.subTest(dismiss_form=dismiss):
                with self.assertRaisesRegex(actions.ActionError, "Previous action delivery is unknown"):
                    actions.relay("worker", "x", state_token="q1", ops=self.ops, dismiss_form=dismiss)
                after = registry.load()
                for field in relay_fields:
                    self.assertEqual(after["workers"]["worker"].get(field), before["workers"]["worker"].get(field))
                self.assertEqual(after["actions"], before["actions"])
                self.assertFalse([e for e in registry.read_events(0) if e["kind"].startswith(("action", "relay"))])
        self.assertFalse(self.ops.sends)

    def test_a_refused_relay_restores_only_its_own_request(self):
        # Review of the 2026-12-04 fix: a rollback must not erase a concurrent relay's request, and
        # must cover any exception that ends a send before its action is recorded.
        prior = {"action_id": "prior", "text": "earlier words", "state_token": "q0"}
        newer = {"action_id": "newer", "text": "newer words", "state_token": "q1", "claim": "other"}

        def replaced(*args, **kwargs):
            registry.update(lambda doc: doc["workers"]["worker"].update(relay_request=newer))
            raise actions.ActionError("refused")

        def claimed_by_other_request(*args, **kwargs):
            action_id = kwargs["action_id"]
            registry.update(lambda doc: doc["actions"].update({action_id: {
                "id": action_id, "worker_id": "worker", "kind": "relay", "text": "other words"}}))
            raise actions.ActionError("Action id already belongs to a different request")

        def unreadable(*args, **kwargs):
            raise PermissionError("transcript unreadable")

        def lost_meanwhile(*args, **kwargs):
            registry.update(lambda doc: doc["workers"]["worker"].update(state="lost", state_token="l1"))
            raise actions.ActionError("refused")

        for refusal, kept, state in ((replaced, newer, "question"), (claimed_by_other_request, prior, "question"),
                                     (unreadable, prior, "question"), (lost_meanwhile, prior, "lost")):
            with self.subTest(refusal=refusal.__name__):
                registry.update(lambda doc: doc["actions"].clear())
                self.set_state("question", state_token="q1", relay_request=prior)
                with mock.patch.object(actions, "_send", side_effect=refusal):
                    with self.assertRaises(Exception):
                        actions.relay("worker", "x", state_token="q1", ops=self.ops)
                self.assertEqual(registry.load()["workers"]["worker"]["relay_request"], kept)
                self.assertEqual(registry.load()["workers"]["worker"]["state"], state)

    def test_a_relay_typed_behind_an_unsent_draft_is_confirmed(self):
        # example-repo #2458, 2026-10-20: Drew's unsent draft went out ahead of the typed relay, so the
        # prompt was draft + relay and the relay stayed delivery_unknown, refusing every later one.
        text = "yes add the policy change label and all the worker to commit those 2 files"
        action = {"transcript_position": 0, "text": text, "transport": "prompt"}

        def prompt(content):
            record = copy.deepcopy(PROMPT)
            record["message"]["content"] = content
            return record

        cases = (
            ("draft then relay (live #2458)", "add the policy label and allow the commit" + text, True),
            ("relay alone", text, True),
            ("trailing newline", text + "\n", True),
            ("relay quoted mid-prompt", f"Earlier you said '{text}', but wait", False),
            ("a different prompt", "something else entirely", False),
            ("a tool result ending with it", [{"type": "tool_result", "tool_use_id": "t", "content": text}], False),
            ("a system-written record ending with it", "<local-command-stdout>" + text, False),
        )
        for name, content, expected in cases:
            with self.subTest(name):
                self.assertEqual(actions._confirmed(action, [prompt(content)]), expected)
        # relay() refuses only empty text, so a blank relay must not match every prompt's end.
        self.assertFalse(actions._confirmed(dict(action, text="  "), [prompt("anything at all")]))
        # A short answer's ending identifies nothing: "yes" ends "...my eyes", "1" ends "issue 241".
        for short, content in (("yes", "rest my eyes"), ("1", "Investigate issue 241"), ("go", "long ago")):
            with self.subTest(short=short):
                self.assertFalse(actions._confirmed(dict(action, text=short), [prompt(content)]))
                self.assertTrue(actions._confirmed(dict(action, text=short), [prompt(short)]))
        # ...unless the prompt was written within seconds of the send (live #2458: 0.6 s).
        sent = datetime(2026, 10, 20, 13, 19, 5, tzinfo=timezone.utc).timestamp()
        short = dict(action, text="go ahead", created_at=sent)
        for delay, expected in ((0.6, True), (29, True), (31, False), (-5, False)):
            with self.subTest(delay=delay):
                record = prompt("draft textgo ahead")
                record["timestamp"] = datetime.fromtimestamp(sent + delay, timezone.utc).isoformat().replace("+00:00", "Z")
                self.assertEqual(actions._confirmed(short, [record]), expected)
        self.assertFalse(actions._confirmed(dict(short, created_at=None), [prompt("draftgo ahead")]))
        # A prompt queued while the worker was busy is an attachment; it is the send's own prompt.
        def queued(text):
            return {"type": "attachment", "isSidechain": False,
                    "attachment": {"type": "queued_command", "commandMode": "prompt", "prompt": text}}
        self.assertTrue(actions._confirmed(action, [queued("draft" + text)]))
        self.assertTrue(actions._confirmed(action, [queued(text)]))
        self.assertFalse(actions._confirmed(action, [queued("something else"), prompt("Never mind; " + text)]))
        # Only the prompt the send produced carries the draft; Drew's later prompt is his own.
        own = prompt("Never mind; " + text)
        self.assertFalse(actions._confirmed(action, [prompt("something else first"), own]))
        # A command expansion or background notice before it does not use up the first prompt.
        meta = dict(prompt("Base directory for this skill: ..."), isMeta=True)
        self.assertTrue(actions._confirmed(action, [meta, prompt("draft" + text)]))
        # Nor does the Esc marker a --dismiss-form relay writes first (c23, 2026-12-09: Drew's draft
        # in the form went out ahead of the relay and the relay stayed delivery_unknown).
        interrupt = prompt([{"type": "text", "text": "[Request interrupted by user for tool use]"}])
        dismissed = dict(action, transport="dismiss")
        self.assertTrue(actions._confirmed(dismissed, [interrupt, prompt("draft" + text)]))

    def test_textless_unknown_action_is_refused_without_a_crash(self):
        self.set_state("question", state_token="q1")
        self.ops.statuses["worker"] = "blocked"
        self.ops.write("session-1", [PROMPT, PROMPT])
        legacy = {"id": "legacy", "worker_id": "worker", "kind": "resume", "session_id": "session-1",
                  "transcript_position": 1, "transport": "prompt", "status": "delivery_unknown",
                  "reason": "Send timed out"}
        registry.update(lambda doc: (doc["actions"].update({"legacy": legacy}),
                                     doc["workers"]["worker"].update(pending_action_id="legacy")))
        with self.assertRaisesRegex(actions.ActionError, "Previous action delivery is unknown"):
            actions.relay("worker", "1", state_token="q1", ops=self.ops)
        self.assertFalse(self.ops.sends)

    def test_raw_command_failed_json_is_a_known_rejection(self):
        self.set_state("question")
        self.ops.statuses["worker"] = "blocked"
        rejection = json.dumps({"error": {"code": "invalid_key", "message": "unsupported key words"}})
        self.ops.send_results[("pane", "send-text")] = adapters.CommandResult(
            False, 1, rejection, "", error_code="command_failed", error_message=rejection)
        action = actions.relay("worker", "words", state_token="worker-state", ops=self.ops)
        self.assertEqual(action["status"], "failed")
        self.assertEqual(action["steps_sent"], ["3"])
        self.assertEqual(action["reason"], "command_failed: " + rejection)
        self.assertEqual(sum(e["kind"] == "delivery_failed" for e in registry.read_events(0)), 1)
        self.assertFalse(any(e["kind"] == "delivery_unknown" for e in registry.read_events(0)))

    def store_legacy_unknown(self, reason):
        self.set_state("question", pending_action_id="legacy", state_token="q1")
        action = {"id": "legacy", "worker_id": "worker", "kind": "relay", "text": "words",
                  "session_id": "session-1", "state_token": "q1", "transport": "form",
                  "transcript_position": 1, "status": "delivery_unknown", "reason": reason}
        registry.update(lambda doc: doc["actions"].update(legacy=action))
        return action

    def test_old_explicit_rejection_reconciles_to_failed_with_unknown_steps(self):
        reason = 'command_failed: {"error":{"code":"invalid_key","message":"unsupported key words"}}'
        self.store_legacy_unknown(reason)
        action = actions.reconcile_action("legacy", ops=self.ops)
        self.assertEqual(action["status"], "failed")
        self.assertEqual(action["reason"], reason)
        self.assertIsNone(action["steps_sent"])
        self.assertNotIn("pending_action_id", registry.load()["workers"]["worker"])
        self.assertEqual(actions.reconcile_action("legacy", ops=self.ops), action)
        events = [e for e in registry.read_events(0) if e["kind"] == "delivery_failed"]
        self.assertEqual(len(events), 1)
        self.assertIsNone(events[0]["payload"]["steps_sent"])
        self.assertIsNone(events[0]["payload"]["partial"])
        self.assertIn("check the pane", events[0]["payload"]["detail"])
        self.assertFalse(self.ops.sends)

    def test_old_uncertain_or_malformed_reason_stays_unknown(self):
        for reason in ("timeout: timed out", "command_failed: no output", "command_failed: {",
                       "command_failed: []", 'command_failed: {"error":"invalid_key"}',
                       'command_failed: {"error":{"message":"failed"}}',
                       'command_failed: {"error":{"code":null}}'):
            with self.subTest(reason=reason):
                self.store_legacy_unknown(reason)
                self.assertEqual(actions.reconcile_action("legacy", ops=self.ops, records=[])["status"],
                                 "delivery_unknown")
                self.assertEqual(registry.load()["workers"]["worker"]["pending_action_id"], "legacy")
        self.assertFalse(self.ops.sends)
        self.assertFalse(any(e["kind"] == "delivery_failed" for e in registry.read_events(0)))

    def test_watch_poll_recovers_old_rejection_and_notifies_with_repository_prefix(self):
        import watch

        reason = 'command_failed: {"error":{"code":"invalid_key","message":"unsupported key words"}}'
        self.store_legacy_unknown(reason)
        self.ops.statuses["worker"] = "blocked"
        watch.poll_once(ops=self.ops, now=100)
        self.assertEqual(registry.load()["actions"]["legacy"]["status"], "failed")
        self.assertEqual(len(self.ops.notifications), 1)
        notification = self.ops.notifications[0]
        self.assertEqual(notification[2], f"main: {watch.repo_root.display_name(self.temp.name)} #1: Worker delivery failed")
        self.assertIn(reason, notification[4])
        self.assertIn("check the pane", notification[4])
        watch.poll_once(ops=self.ops, now=101)
        self.assertEqual(len(self.ops.notifications), 1)
        self.assertFalse(self.ops.sends)

    def test_running_relay_queued_and_ended_relay_waits_for_slot(self):
        self.assertEqual(actions.relay("worker", "words", state_token="worker-state", ops=self.ops)["state"], "queued")
        self.assertFalse(self.ops.sends)
        registry.update(lambda doc: doc["workers"]["worker"].pop("queued_relay"))
        self.set_state("ended_without_proof")
        registry.update(lambda doc: doc["config"].update(cap=1))
        self.add_worker("busy", session="busy-session", issue=2)
        result = actions.relay("worker", "exact words", state_token="worker-state", ops=self.ops)
        self.assertEqual(result["state"], "relay_pending")
        self.assertFalse(self.ops.sends)
        with self.assertRaises(actions.ActionError):
            actions.relay("worker", "replacement", state_token="worker-state", ops=self.ops)

    def test_relay_reopens_a_done_worker_in_a_free_slot_or_queues(self):
        # Live: norm-289 was done (PR merged) when commissioning found a defect in its work.
        for state in ("done", "awaiting_merge"):
            with self.subTest(state=state):
                self.set_state(state, state_token="worker-state", pending_action_id=None)
                self.ops.sends.clear()
                result = actions.relay("worker", f"follow-up {state}", state_token="worker-state", ops=self.ops)
                self.assertNotEqual(result.get("state"), "relay_pending")
                self.assertEqual([call[1] for call in self.ops.sends], ["prompt"])
                self.assertEqual(registry.load()["workers"]["worker"]["state"], "running")
        self.set_state("done", state_token="worker-state", pending_action_id=None)
        registry.update(lambda doc: doc["config"].update(cap=1))
        self.add_worker("busy", session="busy-session", issue=2)
        self.ops.sends.clear()
        result = actions.relay("worker", "follow-up at cap", state_token="worker-state", ops=self.ops)
        self.assertEqual(result["state"], "relay_pending")
        self.assertFalse(self.ops.sends)

    def test_relay_to_waiting_background_worker_sends_a_prompt_using_its_own_slot(self):
        # Live: example-app #37 sat idle at its prompt with a long-lived Postgres shell open.
        self.set_state("waiting_background")
        registry.update(lambda doc: doc["config"].update(cap=1))
        with self.assertRaisesRegex(actions.ActionError, "Stale relay"):
            actions.relay("worker", "new report", state_token="old-token", ops=self.ops)
        result = actions.relay("worker", "new report", state_token="worker-state", ops=self.ops)
        self.assertNotEqual(result.get("state"), "relay_pending")
        self.assertEqual([call[1] for call in self.ops.sends], ["prompt"])
        self.assertEqual(self.ops.sends[0][3], "new report")

    def test_relay_queues_when_slot_is_taken_during_preflight(self):
        self.set_state("ended_without_proof")
        registry.update(lambda doc: doc["config"].update(cap=1))
        original = self.ops.herdr

        def preflight(*args, **kwargs):
            if args[:2] == ("agent", "get"):
                self.add_worker("busy", session="busy-session", issue=2)
            return original(*args, **kwargs)

        with mock.patch.object(self.ops, "herdr", side_effect=preflight):
            result = actions.relay("worker", "Drew's words", state_token="worker-state", ops=self.ops)
        self.assertEqual(result["state"], "relay_pending")
        self.assertEqual(registry.load()["workers"]["worker"]["state"], "relay_pending")
        self.assertFalse(self.ops.sends)

    def test_ended_relay_replay_after_crash_before_ack_does_not_resend(self):
        self.set_state("ended_without_proof", state_token="turn-1")
        seq = registry.append_event("worker_state", {"state": "ended_without_proof"})
        first = actions.relay("worker", "Please use A", state_token="turn-1", ops=self.ops)
        self.assertEqual(first["status"], "delivered")
        self.assertIn(seq, [event["seq"] for event in registry.read_events(registry.load()["lanes"]["main"]["ack_seq"])])
        replay = actions.relay("worker", "Please use A", state_token="turn-1", ops=self.ops, action_id=first["id"])
        self.assertEqual(replay["id"], first["id"])
        self.assertEqual(len(self.ops.sends), 1)
        registry.ack(seq)
        self.assertNotIn(seq, [event["seq"] for event in registry.read_events(registry.load()["lanes"]["main"]["ack_seq"])])

    def test_relay_replay_after_next_question_is_stale_without_sending(self):
        first_question = actions.change_worker("worker", "question", question_text="Q1")
        question_seq = registry.load()["event_seq"]
        self.ops.statuses["worker"] = "blocked"
        first = actions.relay("worker", "1", state_token=first_question["state_token"], ops=self.ops)
        self.assertEqual(first["status"], "delivered")
        self.assertEqual(first["state_token"], first_question["state_token"])
        # Crash-before-ack: Q1 is still replayable after the worker reaches Q2.
        second_question = actions.change_worker("worker", "question", question_text="Q2")
        self.ops.statuses["worker"] = "blocked"
        before = list(self.ops.sends)
        self.assertIn(question_seq, [e["seq"] for e in registry.read_events(registry.load()["lanes"]["main"]["ack_seq"])])
        for text in ("1", "different answer"):
            for action_id in (None, first["id"], "fresh-id"):
                with self.subTest(text=text, action_id=action_id), self.assertRaisesRegex(actions.ActionError, "Stale relay replay"):
                    actions.relay("worker", text, state_token=first_question["state_token"], ops=self.ops, action_id=action_id)
        self.assertEqual(self.ops.sends, before)
        self.assertEqual(len(registry.load()["actions"]), 1)
        with self.assertRaisesRegex(actions.ActionError, "different request"):
            actions.relay("worker", "1", state_token=second_question["state_token"], ops=self.ops, action_id=first["id"])
        # Q2's token binds a new answer even when the text is unchanged.
        result = actions.relay("worker", "1", state_token=second_question["state_token"], ops=self.ops)
        self.assertEqual(result["status"], "delivered")
        self.assertNotEqual(result["id"], first["id"])
        self.assertEqual(result["state_token"], second_question["state_token"])
        sends = list(self.ops.sends)
        for action_id in (None, result["id"], "another-id"):
            replay = actions.relay("worker", "1", state_token=second_question["state_token"], ops=self.ops, action_id=action_id)
            self.assertEqual(replay["id"], result["id"])
        self.assertEqual(self.ops.sends, sends)
        self.assertEqual(len(sends), len(before) + 2)
        self.assertEqual(len(registry.load()["actions"]), 2)

    def test_deliberate_identical_relay_to_running_worker_is_queued_not_typed(self):
        self.set_state("ended_without_proof", state_token="turn-1")
        first = actions.relay("worker", "Please use A", state_token="turn-1", ops=self.ops)
        self.assertEqual(first["status"], "delivered")
        again = actions.relay("worker", "Please use A",
                              state_token=registry.load()["workers"]["worker"]["state_token"], ops=self.ops)
        self.assertEqual(again["state"], "queued")
        self.assertEqual(len(self.ops.sends), 1)
        self.assertEqual(len(registry.load()["actions"]), 1)

    # Relays to a busy worker (c5-planning, 2026-12-01: twelve were refused and read as sent).

    def queued(self):
        return [part["text"] for part in actions.queued_parts(registry.load()["workers"]["worker"])]

    def test_cli_relay_to_an_in_tool_worker_queues_and_exits_zero(self):
        self.set_state("in_tool")
        for text in ("First comment", "Second comment", "First comment"):
            with mock.patch.object(adapters, "herdr", side_effect=self.ops.herdr), \
                    mock.patch("sys.stdout", new_callable=io.StringIO) as output:
                self.assertEqual(herdr_coord.main(["relay", "worker", text, "--token", "any"]), 0)
            result = json.loads(output.getvalue())
            self.assertEqual(result["state"], "queued")
        self.assertEqual(result["position"], 1)  # the same words again are one relay, not two
        self.assertEqual(self.queued(), ["First comment", "Second comment"])
        self.assertFalse(self.ops.sends)
        self.assertFalse(registry.load()["actions"])
        kinds = [event["kind"] for event in registry.read_events(0)]
        self.assertEqual(kinds.count("relay_queued"), 2)
        self.assertNotIn("relay_queued", {event["kind"] for event in registry.read_events(0)
                                          if registry.event_actionable(event)})

    def test_cli_relay_result_always_names_its_state(self):
        self.set_state("ended_without_proof")
        with mock.patch.object(adapters, "herdr", side_effect=self.ops.herdr), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(herdr_coord.main(["relay", "worker", "answer", "--token", "worker-state"]), 0)
        result = json.loads(output.getvalue())
        self.assertIn(result["state"], {"delivered", "delivery_unknown"})
        self.assertEqual(result["state"], result["status"])

    def test_queued_relays_go_in_order_as_one_prompt_when_the_worker_settles(self):
        import watch

        self.set_state("running")
        actions.relay("worker", "One", state_token="x", ops=self.ops)
        actions.relay("worker", "Two", state_token="x", ops=self.ops)
        watch._deliver_queued(self.ops)
        self.assertFalse(self.ops.sends)  # never typed into a running turn
        self.set_state("waiting_background", state_token="settled")
        watch._deliver_queued(self.ops)
        self.assertEqual(self.ops.sends, [("agent", "prompt", "worker", "One\n\nTwo")])
        [action] = registry.load()["actions"].values()
        self.assertEqual((action["kind"], action["status"], action["state_token"]), ("relay", "delivered", "settled"))
        self.assertEqual(len(action["queued_part_ids"]), 2)
        self.assertEqual(self.queued(), [])
        watch._deliver_queued(self.ops)
        self.assertEqual(len(self.ops.sends), 1)

    def test_a_queue_waits_behind_an_open_form_and_goes_in_after_it_is_answered(self):
        import watch

        self.set_state("running")
        actions.relay("worker", "Comment while busy", state_token="x", ops=self.ops)
        self.ops.write("session-1", [PROMPT, ASK])
        self.ops.statuses["worker"] = "blocked"
        watch.poll_once(ops=self.ops, now=100)
        worker = registry.load()["workers"]["worker"]
        self.assertEqual(worker["state"], "question")
        self.assertIn("1 relay(s) are queued behind this form", worker["question_text"])
        self.assertFalse(self.ops.sends)
        # The form's answer is a direct relay; the queue stays behind it.
        result = actions.relay("worker", "1", state_token=worker["state_token"], ops=self.ops)
        self.assertEqual(result["status"], "delivered")
        self.assertEqual(self.ops.sends[-1], ("agent", "send-keys", "worker", "enter"))
        self.assertEqual(self.queued(), ["Comment while busy"])
        self.set_state("waiting_background", state_token="settled")
        watch._deliver_queued(self.ops)
        self.assertEqual(self.ops.sends[-1], ("agent", "prompt", "worker", "Comment while busy"))
        self.assertEqual(self.queued(), [])

    def test_queued_text_lives_in_the_registry_across_a_watcher_restart(self):
        import watch

        self.set_state("in_tool")
        actions.relay("worker", "Keep me", state_token="x", ops=self.ops)
        # A restarted watcher reads only the file: the queue must be on disk, not in memory.
        on_disk = json.loads((registry._home() / "registry.json").read_text(encoding="utf-8"))
        self.assertEqual([part["text"] for part in on_disk["workers"]["worker"]["queued_relay"]["parts"]],
                         ["Keep me"])
        self.set_state("ended_without_proof", state_token="settled")
        watch._deliver_queued(self.ops)
        self.assertEqual(self.ops.sends, [("agent", "prompt", "worker", "Keep me")])

    def test_a_relay_queued_during_delivery_stays_queued_for_the_next_boundary(self):
        import watch

        self.set_state("running")
        actions.relay("worker", "One", state_token="x", ops=self.ops)
        self.set_state("waiting_background", state_token="settled")
        records_for = actions.records_for

        def late_relay(worker, ops):
            if not late:
                late.append(actions.relay("worker", "Late", state_token="settled", ops=self.ops))
            return records_for(worker, ops)

        late = []
        with mock.patch.object(actions, "records_for", side_effect=late_relay):
            watch._deliver_queued(self.ops)
        self.assertEqual(late[0]["state"], "queued")  # it never overtakes the queue
        self.assertEqual(self.ops.sends, [("agent", "prompt", "worker", "One")])
        self.assertEqual(self.queued(), ["Late"])
        self.set_state("done", state_token="settled-2")
        watch._deliver_queued(self.ops)
        self.assertEqual(self.ops.sends[-1], ("agent", "prompt", "worker", "Late"))
        self.assertEqual(self.queued(), [])

    def typed_by_hand(self, content, *, at):
        # The coordinator's own `herdr agent prompt`: a plain user prompt, written with its time to
        # the millisecond, as Claude Code writes transcript timestamps.
        record = copy.deepcopy(PROMPT)
        record["message"]["content"] = content
        record["timestamp"] = (datetime.fromtimestamp(at, timezone.utc).isoformat(timespec="milliseconds")
                               .replace("+00:00", "Z"))
        return record

    def test_a_queued_relay_already_typed_by_hand_is_dropped_from_the_send(self):
        # c5-planning-broad-brush, 2026-12-01: sends were refused behind an unknown relay, so the
        # coordinator typed the queued words by hand; the queued copy must not go in again.
        import watch

        self.set_state("running")
        typed = "Drew's answer on length: keep the target editable in place, with Chat as an extra way."
        actions.relay("worker", typed, state_token="x", ops=self.ops)
        actions.relay("worker", "A later comment", state_token="x", ops=self.ops)
        queued_at = actions.queued_parts(registry.load()["workers"]["worker"])[0]["queued_at"]
        long_paste = f'\n\n<pasted_content id="ab12">\n{typed}\n</pasted_content id="ab12">\n'
        self.ops.write("session-1", [PROMPT, self.typed_by_hand(long_paste, at=queued_at + 60), END])
        self.set_state("ended_without_proof", state_token="settled")
        watch._deliver_queued(self.ops)
        self.assertEqual(self.ops.sends, [("agent", "prompt", "worker", "A later comment")])
        self.assertEqual(self.queued(), [])
        [event] = [event for event in registry.read_events(0) if event["kind"] == "queued_relay_already_typed"]
        self.assertEqual((event["payload"]["texts"], event["payload"]["remaining"]), ([typed], 1))
        self.assertFalse(registry.event_actionable(event))

    def test_a_queue_typed_in_full_by_hand_sends_nothing(self):
        import watch

        self.set_state("running")
        actions.relay("worker", "Only comment", state_token="x", ops=self.ops)
        queued_at = actions.queued_parts(registry.load()["workers"]["worker"])[0]["queued_at"]
        self.ops.write("session-1", [PROMPT, self.typed_by_hand("Only comment", at=queued_at + 1), END])
        self.set_state("ended_without_proof", state_token="settled")
        watch._deliver_queued(self.ops)
        self.assertFalse(self.ops.sends)
        self.assertFalse(registry.load()["actions"])
        self.assertEqual(self.queued(), [])

    def test_typed_while_busy_as_an_attachment_or_at_the_same_instant_counts(self):
        import watch

        for name, shape, offset in (("queued attachment", "attachment", 5), ("same instant", "prompt", 0)):
            with self.subTest(name):
                registry.update(lambda doc: (doc["actions"].clear(), doc["workers"]["worker"].pop("queued_relay", None)))
                self.ops.sends.clear()
                self.set_state("running")
                actions.relay("worker", "Hand typed", state_token="x", ops=self.ops)
                queued_at = PINNED_QUEUED_AT
                registry.update(lambda doc: doc["workers"]["worker"]["queued_relay"]["parts"][0]
                                .update(queued_at=queued_at))
                record = self.typed_by_hand("Hand typed", at=queued_at + offset)
                if shape == "attachment":
                    record = {"type": "attachment", "isSidechain": False, "timestamp": record["timestamp"],
                              "attachment": {"type": "queued_command", "commandMode": "prompt", "prompt": "Hand typed"}}
                self.ops.write("session-1", [PROMPT, record, END])
                self.set_state("ended_without_proof", state_token=f"settled-{name}")
                watch._deliver_queued(self.ops)
                self.assertFalse(self.ops.sends)
                self.assertEqual(self.queued(), [])

    def test_a_queue_time_just_below_a_millisecond_stays_in_that_millisecond(self):
        # The float nearest below 608.801 s: floor(q * 1000) in float arithmetic rounds the product up
        # to 608801 and would cut into the next millisecond, so a prompt stamped .800 would read as
        # typed before the queue and the relay would go in twice.
        self.assertEqual(actions._to_whole_millisecond(1764700608.8009999), 1764700608.8)
        self.assertEqual(actions._to_whole_millisecond(1764700608.801), 1764700608.801)

    def test_a_queue_that_changes_while_the_transcript_is_read_sends_nothing_this_poll(self):
        import watch

        self.set_state("running")
        actions.relay("worker", "Hand typed", state_token="x", ops=self.ops)
        queued_at = actions.queued_parts(registry.load()["workers"]["worker"])[0]["queued_at"]
        self.ops.write("session-1", [PROMPT, self.typed_by_hand("Hand typed", at=queued_at + 5), END])
        self.set_state("ended_without_proof", state_token="settled")
        read = actions.records_for

        def read_then_change(worker, ops):
            # Another writer re-keys the queue between the read and the drop.
            registry.update(lambda doc: doc["workers"]["worker"]["queued_relay"].update(action_id="changed"))
            return read(worker, ops)

        with mock.patch.object(actions, "records_for", side_effect=read_then_change):
            watch._deliver_queued(self.ops)
        self.assertFalse(self.ops.sends)
        self.assertEqual(self.queued(), ["Hand typed"])
        watch._deliver_queued(self.ops)  # the next poll drops it
        self.assertFalse(self.ops.sends)
        self.assertEqual(self.queued(), [])

    def test_a_queued_relay_is_still_sent_unless_its_exact_words_were_typed_after_it_was_queued(self):
        import watch

        text = "Please also check the cap."
        for name, content, offset in (("typed before it was queued", text, -60),
                                      ("typed the millisecond before", text, -0.001),
                                      ("quoted inside a longer prompt", f"Earlier I said: {text} Thoughts?", 60),
                                      ("different words", "Please check the cap.", 60),
                                      ("no timestamp", text, None)):
            with self.subTest(name):
                registry.update(lambda doc: (doc["actions"].clear(), doc["workers"]["worker"].pop("queued_relay", None),
                                             doc["workers"]["worker"].pop("pending_action_id", None)))
                self.ops.sends.clear()
                self.set_state("running")
                actions.relay("worker", text, state_token="x", ops=self.ops)
                queued_at = PINNED_QUEUED_AT  # the millisecond case must not depend on the clock
                registry.update(lambda doc: doc["workers"]["worker"]["queued_relay"]["parts"][0]
                                .update(queued_at=queued_at))
                record = self.typed_by_hand(content, at=queued_at + (offset or 0))
                if offset is None:
                    record.pop("timestamp")
                self.ops.write("session-1", [PROMPT, record, END])
                self.set_state("ended_without_proof", state_token=f"settled-{name}")
                watch._deliver_queued(self.ops)
                self.assertEqual(self.ops.sends, [("agent", "prompt", "worker", text)])

    def test_replaying_a_queued_relay_after_it_went_in_returns_that_send(self):
        import watch

        self.set_state("running")
        actions.relay("worker", "One", state_token="x", ops=self.ops, action_id="drew-1")
        self.set_state("waiting_background", state_token="settled")
        watch._deliver_queued(self.ops)
        self.set_state("running")
        replay = actions.relay("worker", "One", state_token="y", ops=self.ops, action_id="drew-1")
        self.assertEqual(replay["status"], "delivered")
        self.assertEqual(self.queued(), [])
        actions.relay("worker", "Two", state_token="y", ops=self.ops, action_id="drew-2")
        with self.assertRaisesRegex(actions.ActionError, "different request"):
            actions.relay("worker", "Other", state_token="y", ops=self.ops, action_id="drew-2")
        self.assertEqual(self.queued(), ["Two"])
        self.assertEqual(len(self.ops.sends), 1)

    def test_a_queued_relay_whose_send_is_rejected_before_any_step_is_queued_again(self):
        import watch

        self.set_state("running")
        actions.relay("worker", "One", state_token="x", ops=self.ops, action_id="drew-1")
        self.set_state("waiting_background", state_token="settled")
        self.ops.send_results[("agent", "prompt")] = adapters.CommandResult(
            False, 1, "", "", error_code="agent_not_found", error_message="rejected")
        watch._deliver_queued(self.ops)
        [action] = registry.load()["actions"].values()
        self.assertEqual((action["status"], action["steps_sent"]), ("failed", []))
        self.assertEqual(self.queued(), ["One"])
        [event] = [e for e in registry.read_events(0) if e["kind"] == "delivery_failed"]
        self.assertIn("queued again", event["payload"]["detail"])
        # A replay of the queued id while it waits again stays one queued relay.
        self.set_state("running")
        self.assertEqual(actions.relay("worker", "One", state_token="y", ops=self.ops,
                                       action_id="drew-1")["state"], "queued")
        self.assertEqual(self.queued(), ["One"])
        del self.ops.send_results[("agent", "prompt")]
        self.set_state("done", state_token="settled-2")
        watch._deliver_queued(self.ops)
        self.assertEqual(self.ops.sends[-1], ("agent", "prompt", "worker", "One"))
        self.assertEqual(self.queued(), [])

    def reject_prompt(self, code):
        self.ops.send_results[("agent", "prompt")] = adapters.CommandResult(
            False, 1, "", "", error_code=code, error_message="rejected")

    def test_a_requeued_send_is_relayed_again_as_queued_not_as_its_failure(self):
        import watch

        self.set_state("running")
        actions.relay("worker", "One", state_token="x", ops=self.ops)
        self.set_state("waiting_background", state_token="settled")
        self.reject_prompt("agent_not_found")
        watch._deliver_queued(self.ops)
        self.assertEqual(actions.relay("worker", "One", state_token="settled", ops=self.ops)["state"], "queued")
        self.assertEqual(self.queued(), ["One"])

    def test_a_queued_id_replays_to_the_queue_while_requeued_and_to_the_report_after_the_cap(self):
        import watch

        self.set_state("running")
        actions.relay("worker", "One", state_token="x", ops=self.ops, action_id="drew-1")
        self.reject_prompt("agent_not_found")
        self.set_state("waiting_background", state_token="settled-0")
        watch._deliver_queued(self.ops)
        self.set_state("running")
        self.assertEqual(actions.relay("worker", "One", state_token="y", ops=self.ops,
                                       action_id="drew-1")["state"], "queued")
        self.assertEqual(self.queued(), ["One"])
        for attempt in range(1, actions.MAX_REQUEUES + 1):
            self.set_state("waiting_background", state_token=f"settled-{attempt}")
            watch._deliver_queued(self.ops)
        self.assertEqual(self.queued(), [])
        self.set_state("running")
        replay = actions.relay("worker", "One", state_token="y", ops=self.ops, action_id="drew-1")
        self.assertEqual(replay["status"], "failed")  # the reported send, not a fresh queue
        self.assertFalse(replay.get("requeued"))
        self.assertEqual(self.queued(), [])
        # Every attempt was refused by herdr; the replay itself attempted nothing.
        self.assertEqual(len(self.ops.sends), actions.MAX_REQUEUES + 1)

    def test_a_rejection_that_may_follow_typing_reports_the_text_and_never_resends(self):
        import watch

        self.set_state("running")
        actions.relay("worker", "One", state_token="x", ops=self.ops)
        self.set_state("waiting_background", state_token="settled")
        self.reject_prompt("input_rejected")  # not a known before-typing refusal
        watch._deliver_queued(self.ops)
        self.assertEqual(self.queued(), [])
        [event] = [e for e in registry.read_events(0) if e["kind"] == "delivery_failed"]
        self.assertIn("It carried queued relays: 'One'", event["payload"]["detail"])
        self.assertTrue(registry.event_actionable(event))

    def test_a_partial_send_reports_the_text_and_is_not_requeued(self):
        self.set_state("running")
        actions.relay("worker", "One", state_token="x", ops=self.ops)
        self.set_state("waiting_background", state_token="settled")
        self.ops.error = "timeout"  # the send stays delivery_unknown
        actions.deliver_queued("worker", ops=self.ops)
        [action] = registry.load()["actions"].values()
        registry.update(lambda doc: doc["actions"][action["id"]].update(steps_sent=["One"]))
        actions._failed(action["id"], "agent_not_found: gone")
        self.assertEqual(self.queued(), [])
        [event] = [e for e in registry.read_events(0) if e["kind"] == "delivery_failed"]
        self.assertIn("It carried queued relays: 'One'", event["payload"]["detail"])

    def test_requeues_stop_after_the_cap_and_the_text_is_reported(self):
        import watch

        self.set_state("running")
        actions.relay("worker", "One", state_token="x", ops=self.ops)
        self.reject_prompt("agent_not_found")
        for attempt in range(actions.MAX_REQUEUES + 1):
            self.set_state("waiting_background", state_token=f"settled-{attempt}")
            watch._deliver_queued(self.ops)
        self.assertEqual(self.queued(), [])
        details = [e["payload"]["detail"] for e in registry.read_events(0) if e["kind"] == "delivery_failed"]
        self.assertEqual(sum("queued again" in detail for detail in details), actions.MAX_REQUEUES)
        self.assertIn("It carried queued relays: 'One'", details[-1])

    def test_an_abandon_claimed_during_delivery_stops_the_send_and_keeps_the_queue(self):
        import watch

        self.set_state("running")
        actions.relay("worker", "One", state_token="x", ops=self.ops)
        self.set_state("done", state_token="settled")
        records_for = actions.records_for

        def abandon_mid_send(worker, ops):
            current = registry.load()["workers"]["worker"]
            if current["state"] == "done":
                self.assertIsNotNone(herdr_coord._claim_for_cleanup(current, abandon=True))
            return records_for(worker, ops)

        with mock.patch.object(actions, "records_for", side_effect=abandon_mid_send):
            watch._deliver_queued(self.ops)
        self.assertFalse(self.ops.sends)
        self.assertFalse(registry.load()["actions"])
        self.assertEqual(self.queued(), ["One"])  # still there for the abandon to report

    def test_a_deduplicated_relay_id_replays_to_the_send_that_carried_it(self):
        import watch

        self.set_state("running")
        actions.relay("worker", "Same", state_token="x", ops=self.ops, action_id="drew-1")
        actions.relay("worker", "Same", state_token="x", ops=self.ops, action_id="drew-2")
        self.set_state("waiting_background", state_token="settled")
        watch._deliver_queued(self.ops)
        self.set_state("running")
        self.assertEqual(actions.relay("worker", "Same", state_token="y", ops=self.ops,
                                       action_id="drew-2")["status"], "delivered")
        self.assertEqual(self.queued(), [])
        self.assertEqual(len(self.ops.sends), 1)

    def test_stale_tokens_and_other_lanes_still_refuse(self):
        self.set_state("running")
        actions.relay("worker", "Queued", state_token="x", ops=self.ops)
        self.set_state("waiting_background", state_token="settled")
        with self.assertRaisesRegex(actions.ActionError, "Stale relay replay"):
            actions.relay("worker", "New", state_token="old-token", ops=self.ops)
        self.set_state("in_tool", lane="seo")
        before = registry.load()
        with self.assertRaisesRegex(actions.ActionError, "lane seo"):
            actions.relay("worker", "New", state_token="x", ops=self.ops, lane="main")
        self.assertEqual(registry.load(), before)
        self.assertEqual(self.queued(), ["Queued"])
        self.assertFalse(self.ops.sends)

    def test_a_hold_keeps_the_queue_until_go(self):
        import watch

        self.set_state("running")
        registry.update(lambda doc: doc["holds"].update(watcher_lost={"since": 1}))
        result = actions.relay("worker", "Held words", state_token="x", ops=self.ops)
        self.assertIn("after Drew runs go", result["detail"])
        self.set_state("waiting_background", state_token="settled")
        watch._deliver_queued(self.ops)
        self.assertFalse(self.ops.sends)
        actions.go(ops=self.ops)
        watch._deliver_queued(self.ops)
        self.assertEqual(self.ops.sends, [("agent", "prompt", "worker", "Held words")])

    def test_forget_reports_the_queued_text_it_drops(self):
        self.set_state("running", adhoc=True)
        actions.relay("worker", "Unsent", state_token="x", ops=self.ops)
        result = actions.forget("worker")
        self.assertEqual(result["dropped_relays"], ["Unsent"])
        [event] = [event for event in registry.read_events(0) if event["kind"] == "relay_queue_dropped"]
        self.assertEqual(event["payload"]["texts"], ["Unsent"])
        self.assertTrue(registry.event_actionable(event))

    def test_handoff_carries_the_queue_and_reports_it(self):
        self.prepare_tabbed_handoff()
        self.set_state("running")
        actions.relay("worker", "Travels along", state_token="x", ops=self.ops, lane="main")
        result = actions.handoff("worker", "seo", lane="main", ops=self.ops)
        self.assertEqual(result["queued_relays"], 1)
        self.assertEqual(self.queued(), ["Travels along"])

    def test_unknown_relay_replay_with_same_token_is_deduplicated(self):
        self.set_state("question", state_token="q1")
        self.ops.statuses["worker"] = "blocked"
        self.ops.error = "timeout"
        first = actions.relay("worker", "1", state_token="q1", ops=self.ops)
        self.assertEqual(first["status"], "delivery_unknown")
        self.assertEqual(registry.load()["workers"]["worker"]["state_token"], "q1")
        self.ops.error = None
        replay = actions.relay("worker", "1", state_token="q1", ops=self.ops)
        self.assertEqual(replay["id"], first["id"])
        self.assertEqual(replay["status"], "delivery_unknown")
        self.assertEqual(len(self.ops.sends), 1)
        actions.change_worker("worker", "running")
        self.assertEqual(actions.relay("worker", "1", state_token="q1", ops=self.ops)["id"], first["id"])
        actions.change_worker("worker", "question", question_text="Q2")
        with self.assertRaisesRegex(actions.ActionError, "Stale relay replay"):
            actions.relay("worker", "1", state_token="q1", ops=self.ops)
        self.assertEqual(len(self.ops.sends), 1)

    def test_question_changes_during_preflight_refuses_send(self):
        self.set_state("question", state_token="q1")
        self.ops.statuses["worker"] = "blocked"
        original = self.ops.herdr

        def preflight(*args, **kwargs):
            if args[:2] == ("agent", "get"):
                self.set_state("question", state_token="q2")
            return original(*args, **kwargs)

        with mock.patch.object(self.ops, "herdr", side_effect=preflight):
            with self.assertRaisesRegex(actions.ActionError, "Worker state changed"):
                actions.relay("worker", "1", state_token="q1", ops=self.ops)
        self.assertFalse(self.ops.sends)

    def test_relay_lookup_ignores_entry_receipts_without_text(self):
        self.set_state("ended_without_proof", state_token="q1")
        registry.update(lambda doc: doc["actions"].update(entry={
            "id": "entry", "worker_id": "worker", "kind": "entry", "status": "delivered"}))
        result = actions.relay("worker", "continue", state_token="q1", ops=self.ops)
        self.assertEqual(result["status"], "delivered")
        self.assertEqual(len(self.ops.sends), 1)

    def test_rotation_preserves_a_relay_request_for_another_action(self):
        self.ops.error = "timeout"
        actions.nudge("worker", ops=self.ops, action_id="old")
        request = {"action_id": "new-relay", "text": "Continue", "state_token": "worker-state"}
        self.set_state("relay_pending", relay_request=request)
        current = actions.refresh_session(actions.worker_named("worker"), {"agent_session": {"value": "session-2"}})
        self.assertEqual(current["relay_request"], request)
        self.assertEqual(registry.load()["actions"]["old"]["status"], "superseded")

    def test_rotation_supersedes_unknown_once_and_allows_new_nudge(self):
        self.ops.error = "timeout"
        first = actions.nudge("worker", ops=self.ops, action_id="old")
        self.assertEqual(first["status"], "delivery_unknown")
        self.ops.sessions["worker"] = "session-2"
        self.ops.write("session-2", [PROMPT])
        self.ops.error = None
        worker = actions.worker_named("worker")
        agent = actions.agent_info(worker, self.ops)
        rotated = actions.refresh_session(worker, agent)
        actions.refresh_session(worker, agent)  # stale caller snapshot is harmless
        self.assertNotIn("pending_action_id", rotated)
        self.assertEqual(registry.load()["actions"]["old"]["status"], "superseded")
        events = [e for e in registry.read_events(0) if e["kind"] == "action_superseded"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["payload"]["action_id"], "old")
        self.assertEqual(events[0]["payload"]["previous_session_id"], "session-1")
        self.assertEqual(len(self.ops.sends), 1)
        self.assertEqual(actions.nudge("worker", ops=self.ops, action_id="old")["status"], "superseded")
        self.assertEqual(actions._unknown("old", "late failure")["status"], "superseded")
        self.assertEqual(len(self.ops.sends), 1)
        second = actions.nudge("worker", ops=self.ops, action_id="new")
        self.assertEqual(second["status"], "delivered")
        self.assertEqual(second["session_id"], "session-2")
        self.assertEqual(len(self.ops.sends), 2)

    def test_rotation_supersedes_a_textless_unknown_action_without_failing(self):
        # Entry and resume actions have no "text"; superseding one must not raise.
        self.ops.error = "timeout"
        actions.nudge("worker", ops=self.ops, action_id="old")
        registry.update(lambda doc: doc["actions"]["old"].pop("text", None))
        self.ops.sessions["worker"] = "session-2"
        self.ops.write("session-2", [PROMPT])
        self.ops.error = None
        worker = actions.worker_named("worker")
        rotated = actions.refresh_session(worker, actions.agent_info(worker, self.ops))
        self.assertNotIn("pending_action_id", rotated)
        events = [e for e in registry.read_events(0) if e["kind"] == "action_superseded"]
        self.assertEqual(len(events), 1)
        self.assertIsNone(events[0]["payload"]["text"])

    def test_change_worker_recovers_event_after_registry_replace_failure(self):
        with mock.patch.object(registry, "save", side_effect=RuntimeError("crash before replace")):
            with self.assertRaisesRegex(RuntimeError, "crash before replace"):
                actions.change_worker("worker", "question", now=123, expected="running", question_text="Q1")
        current = actions.change_worker("worker", "question", now=456, expected="running", question_text="Q1")
        events = [e for e in registry.read_events(0) if e["kind"] == "worker_state"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["payload"], current)
        self.assertEqual(current["last_change"], 123)
        self.assertEqual(current["question_text"], "Q1")

    def test_change_worker_appends_event_before_replacing_state(self):
        replace = registry.os.replace
        checked = []

        def inspect_replace(source, target):
            if Path(target).name == "registry.json":
                doc = json.loads(Path(source).read_text(encoding="utf-8"))
                if doc["workers"]["worker"]["state"] == "question":
                    event_path = registry._home() / "events.jsonl"
                    self.assertTrue(event_path.exists(), "State replacement preceded its event")
                    events = [json.loads(line) for line in event_path.read_text(encoding="utf-8").splitlines()]
                    self.assertEqual(events[-1]["payload"], doc["workers"]["worker"])
                    self.assertEqual(events[-1]["seq"], doc["event_seq"])
                    checked.append(True)
            replace(source, target)

        with mock.patch.object(registry.os, "replace", side_effect=inspect_replace):
            actions.change_worker("worker", "question", question_text="Q1")
        self.assertEqual(checked, [True])

    def test_unknown_report_flag_and_event_recover_together(self):
        self.ops.confirm = False
        with mock.patch.object(actions, "report_delivery_unknown"):
            actions.nudge("worker", ops=self.ops, action_id="unknown")
        with mock.patch.object(registry, "save", side_effect=RuntimeError("crash before replace")):
            with self.assertRaises(RuntimeError):
                actions.report_delivery_unknown("unknown")
        actions.report_delivery_unknown("unknown")
        events = [e for e in registry.read_events(0) if e["kind"] == "delivery_unknown"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["payload"]["action_id"], "unknown")
        self.assertTrue(registry.load()["actions"]["unknown"]["delivery_unknown_reported"])

    def test_resume_keeps_the_workers_letter(self):
        self.set_state("lost", lane="seo", label_tag="C3", letter="D", title="fix: faster filing")
        self.ops.sessions["worker"] = "new-session"
        self.ops.write("new-session", [PROMPT])
        actions.resume("worker", ops=self.ops, action_id="resume-1")
        args = self.ops.start_calls[0]
        self.assertEqual(args[args.index("--name") + 1], "C3-D faster filing")
        self.assertEqual(registry.load()["workers"]["worker"]["letter"], "D")

    def test_resume_lost_uses_explicit_model_mode_and_confirms_session_before_prompt(self):
        self.set_state("lost", lane="seo", label_tag="C3", coordinator_contact="stored at start [000000]")
        # The note names the lane's recorded contact, not the one stored at start.
        registry.update(lambda doc: doc["tab_bindings"].update({"seo-tab": {
            "lane": "seo", "pane_id": "seo-pane", "contact": "norm-98 [bcefc3]",
            "controller": {"agent": "claude", "kind": "id", "value": "seo-session"}}}))
        registry.update(lambda doc: doc["config"].update(permission_mode="bypassPermissions"))
        self.ops.sessions["worker"] = "new-session"
        self.ops.write("new-session", [PROMPT])
        result = actions.resume("worker", ops=self.ops, action_id="resume-1")
        self.assertEqual(result["status"], "delivered")
        self.assertEqual(self.ops.start_calls[0], (
            "agent", "start", "worker", "--kind", "claude", "--pane", "pane-1", "--",
            "--resume", "session-1", "--name", "C3-A", "--model", "claude-opus-5-5", "--permission-mode", "bypassPermissions",
            "--append-system-prompt", lanes.worker_note("seo", "C3", "norm-98 [bcefc3]")))
        self.assertIn("lane seo, coordinated by C3 (messaging name: norm-98 [bcefc3])", self.ops.start_calls[0][-1])
        worker = registry.load()["workers"]["worker"]
        self.assertEqual(worker["session_id"], "new-session")
        self.assertEqual(worker["session_history"], ["session-1", "new-session"])
        self.assertLess(next(i for i, (args, _) in enumerate(self.ops.calls) if args[1] == "get"),
                        next(i for i, (args, _) in enumerate(self.ops.calls) if args[1] == "prompt"))
        actions.resume("worker", ops=self.ops, action_id="resume-1")
        self.assertEqual(len(self.ops.start_calls), 1)
        self.assertEqual(len(self.ops.sends), 1)

    def test_resume_unconfirmed_session_and_start_timeout_send_no_prompt(self):
        self._assert_unconfirmed_resume(None)

    def test_resume_start_timeout_sends_no_prompt(self):
        self._assert_unconfirmed_resume("timeout")

    def _assert_unconfirmed_resume(self, error):
        self.set_state("lost", pending_action_id=None)
        self.ops.sessions["worker"] = None
        self.ops.error = error
        with mock.patch.object(start, "SESSION_TIMEOUT", 0):
            result = actions.resume("worker", ops=self.ops)
        self.assertEqual(result["status"], "delivery_unknown")
        self.assertFalse(self.ops.sends)
        self.set_state("lost")
        with self.assertRaisesRegex(actions.ActionError, "Previous action delivery is unknown"):
            actions.resume("worker", ops=self.ops)
        self.assertEqual(len(self.ops.start_calls), 1)
        self.assertFalse(self.ops.sends)

    def test_blocked_resume_is_not_sent_and_exposes_a_relayable_question(self):
        import watch

        self.set_state("lost")
        self.ops.statuses["worker"] = "blocked"
        old_token = actions.worker_named("worker")["state_token"]
        result = actions.resume("worker", ops=self.ops, action_id="blocked-resume")
        self.assertEqual(result["status"], "not_sent")
        self.assertEqual(result["state"], "question")
        self.assertIn("asking a question", result["reason"])
        worker = actions.worker_named("worker")
        self.assertEqual(worker["state"], "question")
        self.assertNotIn("pending_action_id", worker)
        self.assertNotEqual(worker["state_token"], old_token)
        self.assertEqual(worker["question_text"], self.ops.visible)
        questions = [event for event in registry.read_events(0)
                     if event["kind"] == "worker_state" and event["payload"]["state"] == "question"]
        self.assertEqual(len(questions), 1)
        self.assertEqual(questions[0]["payload"]["state_token"], worker["state_token"])
        watch.poll_once(ops=self.ops, now=100)
        self.assertEqual(len(self.ops.notifications), 1)
        self.assertIn(self.ops.visible, self.ops.notifications[0][4])
        self.assertFalse(self.ops.sends)
        # Identical later input cannot turn a known-unsent prompt into delivery proof.
        prompt = copy.deepcopy(PROMPT)
        prompt["message"]["content"] = actions.RESUME_TEXT
        self.ops.write("session-1", [prompt], append=True)
        self.assertEqual(actions.reconcile_action(result["id"], ops=self.ops)["status"], "not_sent")
        self.assertEqual(actions.resume("worker", ops=self.ops, action_id=result["id"])["status"], "not_sent")
        self.assertEqual(len(self.ops.start_calls), 1)
        self.assertFalse(self.ops.sends)
        relay = actions.relay("worker", "1", state_token=worker["state_token"], ops=self.ops)
        self.assertEqual(relay["status"], "delivered")
        self.assertEqual([send[1] for send in self.ops.sends], ["send-keys", "send-keys"])

    def test_resume_blocked_producer_fixture_sends_no_prompt_or_retry(self):
        self.set_state("lost")
        self.ops.statuses["worker"] = "blocked"
        result = actions.resume("worker", ops=self.ops, action_id="blocked-resume")
        self.assertEqual(result["status"], "not_sent")
        self.assertIn("asking a question", result["reason"])
        self.assertEqual(len(self.ops.start_calls), 1)
        self.assertFalse(self.ops.sends)
        self.assertEqual(registry.load()["workers"]["worker"]["state"], "question")
        actions.resume("worker", ops=self.ops, action_id="blocked-resume")
        self.assertEqual(len(self.ops.start_calls), 1)
        self.assertFalse(self.ops.sends)

    def test_ended_relay_blocked_producer_fixture_refuses_normal_prompt(self):
        self.set_state("ended_without_proof")
        self.ops.statuses["worker"] = "blocked"
        with self.assertRaisesRegex(actions.ActionError, "blocked worker needs a question relay"):
            actions.relay("worker", "Continue", state_token="worker-state", ops=self.ops)
        self.assertFalse(self.ops.sends)
        self.assertFalse(registry.load()["actions"])

    def test_all_sends_obey_holds_and_go_returns_every_hold(self):
        holds = {"herdr_lost": {"ts": 1}, "watcher_lost": {"ts": 2}}
        registry.update(lambda doc: doc["holds"].update(holds))
        for state, function in [("running", lambda: actions.nudge("worker", ops=self.ops)),
                                ("lost", lambda: actions.resume("worker", ops=self.ops)),
                                ("question", lambda: actions.relay("worker", "1", state_token="worker-state", ops=self.ops))]:
            self.set_state(state)
            with self.subTest(state=state), self.assertRaises(actions.ActionError):
                function()
        self.assertFalse(self.ops.sends)
        self.assertFalse(self.ops.start_calls)
        self.assertEqual(actions.go(ops=self.ops), {"cleared": holds})
        self.assertEqual(registry.load()["holds"], {})
        self.assertEqual(actions.go(ops=self.ops), {"cleared": {}})

    def test_blocked_agent_never_receives_normal_prompt(self):
        self.ops.statuses["worker"] = "blocked"
        with self.assertRaises(actions.ActionError):
            actions.nudge("worker", ops=self.ops)
        self.assertFalse(self.ops.sends)

    def test_action_id_cannot_be_rebound(self):
        actions.nudge("worker", ops=self.ops, action_id="shared")
        self.set_state("ended_without_proof")
        with self.assertRaises(actions.ActionError):
            actions.relay("worker", "other", state_token="worker-state", ops=self.ops, action_id="shared")

    def test_cli_ack_go_status_and_action_dispatch(self):
        registry.update(lambda doc: doc["holds"].update(herdr_lost={"ts": 123}, watcher_lost={"ts": 456}))
        with mock.patch("watch.watcher_alive", return_value=False), mock.patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(herdr_coord.main(["status"]), 0)
            self.assertIn("#1\tworker\trunning\tPR=-\tlast_change=", output.getvalue())
            self.assertIn("watcher: stale", output.getvalue())
            self.assertIn("hold: herdr_lost since 123\n", output.getvalue())
            self.assertIn("hold: watcher_lost since 456\n", output.getvalue())
        with mock.patch("sys.stdout", new_callable=io.StringIO):
            for _ in range(3):
                registry.append_event("observed", {})
            self.assertEqual(herdr_coord.main(["ack", "3"]), 0)
            self.assertEqual(registry.load()["lanes"]["main"]["ack_seq"], 3)
            self.assertEqual(herdr_coord.main(["ack", "-1"]), 1)
            self.assertEqual(herdr_coord.main(["go"]), 0)
            with mock.patch.object(actions, "relay", return_value={"status": "delivered"}) as relay:
                self.assertEqual(herdr_coord.main(["relay", "worker", "exact words", "--token", "q1", "--action-id", "r1"]), 0)
                relay.assert_called_once_with("worker", "exact words", state_token="q1", action_id="r1",
                                              dismiss_form=False, lane="main")

    def test_status_counts_live_claude_sessions_by_issue(self):
        root = Path(self.temp.name)
        worktree = root / "worker-1"
        other_tree = root / "worker-12"
        self.set_state("running", worktree_path=str(worktree), session_id="current-session")

        def agent(session, pane, cwd, *, foreground_cwd=None, kind="claude"):
            return {"agent": kind, "agent_session": {"value": session} if session else None,
                    "pane_id": pane, "workspace_id": "w1", "cwd": str(cwd),
                    "foreground_cwd": str(foreground_cwd) if foreground_cwd else None}

        current = agent("current-session", "p1", worktree)
        old_plan = agent("old-plan-session", "p2", root,
                         foreground_cwd=root / "scratch" / ".." / worktree.name / "src")
        old_brainstorm = agent("old-brainstorm-session", "p3", worktree)
        cases = (
            ("three sessions", [current, old_plan, old_brainstorm],
             ["extra_sessions: #1\t3 open\tcurrent=current-\textra=old-plan(p2),old-brai(p3)"]),
            ("one Claude session", [current, agent("codex-session", "p2", worktree, kind="codex")], []),
            ("inventory failure", None, ["sessions: unknown (agent list unavailable)"]),
            ("duplicate session IDs and missing IDs", [
                current, old_plan, agent("old-plan-session", "p4", worktree),
                agent(None, "p5", worktree), agent(None, "p5", worktree), agent(None, "p6", worktree),
            ], ["extra_sessions: #1\t4 open\tcurrent=current-\textra=old-plan(p2),-(p5),-(p6)"]),
            ("separate worktrees", [
                current, agent("other-session", "p4", other_tree), agent("other-history", "p5", other_tree),
            ], ["extra_sessions: #12\t2 open\tcurrent=other-se\textra=other-hi(p5)"]),
        )
        for name, agents, expected in cases:
            if name == "separate worktrees":
                self.add_worker(name="other", session="other-session", issue=12)
                registry.update(lambda doc: doc["workers"]["other"].update(worktree_path=str(other_tree)))
            self.agent_inventory = (adapters.CommandResult(False, 1, "", "", error_message="agent list unavailable")
                                    if agents is None else success({"result": {"agents": agents}}))
            self.herdr.reset_mock()
            with self.subTest(name=name), mock.patch("sys.stdout", new_callable=io.StringIO) as output:
                self.assertEqual(herdr_coord.main(["status"]), 0)
                self.assertEqual([line for line in output.getvalue().splitlines()
                                  if line.startswith(("extra_sessions:", "sessions:"))], expected)
                self.assertEqual([call.args for call in self.herdr.call_args_list if call.args == ("agent", "list")],
                                 [("agent", "list")])

    def test_cli_relay_requires_token(self):
        with mock.patch.object(actions, "relay", return_value={"status": "delivered"}) as relay, mock.patch("sys.stderr", new_callable=io.StringIO) as error:
            with self.assertRaises(SystemExit) as refused:
                herdr_coord.main(["relay", "worker", "answer"])
        self.assertEqual(refused.exception.code, 2)
        self.assertIn("--token", error.getvalue())
        relay.assert_not_called()


if __name__ == "__main__":
    unittest.main()
