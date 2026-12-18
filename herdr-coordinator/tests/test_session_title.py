from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import io
import json
import os
import re
import subprocess
import tempfile
import unittest
from unittest import mock

import lanes
import session_title

SKILL = Path(__file__).resolve().parents[1] / "SKILL.md"
SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "session_title.py"


def context(label, pane="w1:p1"):
    return {"tab_id": "w1:t1", "pane_id": pane, "workspace_id": "w1",
            "controller": {"agent": "claude", "kind": "id", "value": "s-1"}, "tab_label": label}


class SessionTitleTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp())
        patcher = mock.patch.dict(os.environ, {"HERDR_ENV": "1", "HERDR_COORD_BASE": str(self.base)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_hook(self, label, current="example-repo-3d", session="s-1", pane="w1:p1"):
        with mock.patch.object(lanes, "read_caller_context", return_value=context(label, pane)):
            out = session_title.run({"session_id": session, "session_title": current})
        return json.loads(out)["hookSpecificOutput"]["sessionTitle"] if out else None

    def test_a_numbered_coordinator_tab_names_the_session_once(self):
        self.assertEqual(self.run_hook("C10-billing"), "C10-billing")
        # Already set by the hook: silent, even before Claude reports the new title.
        self.assertIsNone(self.run_hook("C10-billing"))
        # A manual /rename holds until the tab is renamed.
        self.assertIsNone(self.run_hook("C10-billing", current="my own name"))
        self.assertEqual(self.run_hook("C10-payments", current="my own name"), "C10-payments")

    def test_only_numbered_tabs_and_changed_titles(self):
        self.assertEqual(self.run_hook("C2 workflow"), "C2 workflow")
        for label in ("seo", "3", "C", "Cats", "C2x", "", "  "):
            with self.subTest(label=label):
                self.assertIsNone(self.run_hook(label, session="other"))
        self.assertIsNone(self.run_hook("C3 data", current="C3 data", session="third"))

    def test_a_registered_worker_pane_is_skipped(self):
        repo = self.base / "repos" / "example-repo-1234"
        repo.mkdir(parents=True)
        (repo / "registry.json").write_text(json.dumps({"workers": {
            "w": {"pane_id": "w1:p9", "state": "running"},
            "old": {"pane_id": "w1:p8", "state": "cleaned"}}}), encoding="utf-8")
        self.assertIsNone(self.run_hook("C2-A session auto-title", pane="w1:p9"))
        self.assertEqual(self.run_hook("C2 workflow", pane="w1:p8"), "C2 workflow")

    def test_outside_herdr_or_with_a_bad_event_it_says_nothing(self):
        with mock.patch.dict(os.environ, {"HERDR_ENV": ""}):
            self.assertIsNone(self.run_hook("C10-billing"))
        for session in (None, "../x", "a/b"):
            with self.subTest(session=session):
                self.assertIsNone(self.run_hook("C10-billing", session=session))

    def test_main_is_silent_and_exits_zero_on_any_error(self):
        for stdin in ("not json", "[]", json.dumps({"session_id": "s-9"})):
            with self.subTest(stdin=stdin), \
                    mock.patch.object(lanes, "read_caller_context", side_effect=ValueError("herdr down")), \
                    mock.patch("sys.stdin", io.StringIO(stdin)), mock.patch("sys.stdout", new=io.StringIO()) as out:
                self.assertEqual(session_title.main(), 0)
                self.assertEqual(out.getvalue(), "")

    def test_the_script_runs_standalone_outside_herdr(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("HERDR_")}
        result = subprocess.run([sys.executable, str(SCRIPT)], input='{"session_id": "s-1"}',
                                capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))

    def test_skill_frontmatter_declares_a_hook_that_cannot_block(self):
        # Skill hooks get no ${CLAUDE_SKILL_DIR} (live 2026-11-30: the path came out empty), and a
        # missing script's exit 2 blocked the prompt, so the command names the installed path and
        # always exits 0.
        front = SKILL.read_text(encoding="utf-8").split("---\n")[1]
        self.assertRegex(front, re.compile(
            r"hooks:\n  UserPromptSubmit:\n    - hooks:\n        - type: command\n"
            r"          command: '.*\"\$HOME/\.claude/skills/herdr-coordinator/scripts/session_title\.py\""
            r".* \|\| true'\n"))
        self.assertNotIn("CLAUDE_SKILL_DIR", front)


if __name__ == "__main__":
    unittest.main()
