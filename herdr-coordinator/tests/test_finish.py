import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import copy
import json
import os
import subprocess
import tempfile
import unittest
from unittest import mock
from datetime import datetime, timezone

import adapters
import finish
import herdr_coord
import start
import transcript


NOW = datetime(2026, 10, 6, 22, 0, tzinfo=timezone.utc).timestamp()
FIXTURE = Path(__file__).parent / "fixtures" / "session-probe-full.jsonl"
# What ce-brainstorm writes (CE 3.30.4, norm #330): the brainstorm contract in frontmatter.
PLAN_TEXT = ("---\ntitle: X - Plan\ntype: feat\nartifact_contract: ce-unified-plan/v1\n"
             "product_contract_source: ce-brainstorm\nexecution: code\n---\n\n# X - Plan\n")


def success(data=None):
    return adapters.CommandResult(True, 0, "", "", data)


def failure(message, code="command_failed", data=None):
    return adapters.CommandResult(False, 1, "", message, data, code, message)


def pr(*, age=120, state="OPEN", number=42):
    created = datetime.fromtimestamp(NOW - age, timezone.utc).isoformat().replace("+00:00", "Z")
    return {
        "number": number, "state": state, "url": f"https://example.test/pull/{number}",
        "createdAt": created, "mergedAt": created if state == "MERGED" else None,
    }


def check(name="tests", bucket="pass"):
    return {"name": name, "state": "SUCCESS" if bucket == "pass" else "PENDING", "bucket": bucket}


def records_with_final(text):
    records, _ = transcript.read_records(FIXTURE)
    records = copy.deepcopy(records)
    for record in reversed(records):
        if record.get("type") != "assistant" or record.get("isSidechain", False) is not False:
            continue
        for block in record.get("message", {}).get("content", []):
            if isinstance(block, dict) and block.get("type") == "text":
                block["text"] = text
                return records
    raise AssertionError("real fixture has no final assistant text")


class FakeOps:
    """Reject unexpected calls instead of invoking any external command."""

    def __init__(self):
        self.calls = []
        self.prs = success([pr()])
        self.checks = success([check()])
        self.agent = failure("No agent occupies the pane", "agent_not_found")
        self.close = success({"result": {}})
        self.workspace = success(json.loads((FIXTURE.parent / "herdr-workspace-get-main.json").read_text(encoding="utf-8")))
        self.git_status = success()
        self.git_diff = success()
        self.pr_view = success(pr(state="MERGED", number=309))
        self.issue_view = success({"state": "CLOSED"})

    def _reply(self, command, args, kwargs, result):
        self.calls.append((command, args, kwargs))
        if isinstance(result, Exception):
            raise result
        return result

    def gh(self, *args, **kwargs):
        if args[:2] == ("pr", "list"):
            return self._reply("gh", args, kwargs, self.prs)
        if args[:2] == ("pr", "checks"):
            return self._reply("gh", args, kwargs, self.checks)
        if args[:2] == ("pr", "view"):
            return self._reply("gh", args, kwargs, self.pr_view)
        if args[:2] == ("issue", "view"):
            return self._reply("gh", args, kwargs, self.issue_view)
        raise AssertionError(f"unexpected gh command: {args}")

    def herdr(self, *args, **kwargs):
        replies = {
            ("agent", "get"): self.agent,
            ("workspace", "close"): self.close,
            ("workspace", "get"): self.workspace,
            ("pane", "close"): self.close,
        }
        if args[:2] not in replies:
            raise AssertionError(f"unexpected herdr command: {args}")
        return self._reply("herdr", args, kwargs, replies[args[:2]])

    def git(self, *args, **kwargs):
        replies = {("status", "--porcelain"): self.git_status,
                   ("diff", "--name-only"): self.git_diff}
        if args[:2] not in replies:
            raise AssertionError(f"unexpected git command: {args}")
        return self._reply("git", args, kwargs, replies[args[:2]])


class FinishTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=os.path.realpath(tempfile.gettempdir()))
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.repo = self.root / "repo"
        self.worktree = self.root / "worker tree"
        self.repo.mkdir()
        self.worktree.mkdir()
        self.worker = {
            "worker_id": "repo#7", "issue": 7, "entry_command": "ce-work",
            "repo_path": str(self.repo), "worktree_path": str(self.worktree),
            "branch": "issue/7", "agent_name": "issue-7-probe", "workspace_id": "workspace-7",
        }
        self.ops = FakeOps()
        self.ops.workspace.data["result"]["workspace"].update(
            workspace_id="workspace-7", worktree={"checkout_path": str(self.worktree), "is_linked_worktree": True})
        self.config = {}
        self.final = "Please tell me which product behavior you want."
        self.records = records_with_final(self.final)

    def verify(self, *, handoff_note=None):
        before = copy.deepcopy((self.worker, self.config, self.records))
        decision = finish.verify_done(self.worker, ops=self.ops, config=self.config, now=NOW, records=self.records)
        self.assertEqual((self.worker, self.config, self.records), before)
        keys = {"state", "pr", "url", "no_ci", "overdue", "detail", "final_message"}
        if handoff_note is not None:
            keys.add("handoff_note")
            self.assertEqual(decision.get("handoff_note"), handoff_note)
        self.assertEqual(set(decision), keys)
        return decision

    def artifact(self, path="docs/plans/x-requirements.md"):
        artifact = self.worktree / path
        artifact.parent.mkdir(parents=True, exist_ok=True)
        artifact.write_text(PLAN_TEXT, encoding="utf-8")
        return artifact

    def worker_wrote(self, *paths):
        """git status reports these worktree paths as changed; every other path is untouched."""
        written = set(paths)

        def git(*args, **kwargs):
            if args[:2] != ("status", "--porcelain"):
                return FakeOps.git(self.ops, *args, **kwargs)
            self.ops.calls.append(("git", args, kwargs))
            result = success()
            result.stdout = f"?? {args[-1]}\n" if args[-1] in written else ""
            return result

        self.ops.git = git

    def test_passing_checks_for_each_pr_entry_command(self):
        for command in ("ce-work", "/ce-debug", "lfg", "/compound-engineering:ce-work"):
            with self.subTest(command=command):
                self.worker["entry_command"] = command
                self.ops.calls.clear()
                result = self.verify()
                self.assertEqual(result["state"], "done")
                self.assertEqual(result["pr"], 42)
                self.assertEqual(result["url"], "https://example.test/pull/42")
                self.assertFalse(result["no_ci"])
                self.assertFalse(result["overdue"])
                self.assertIsNone(result["final_message"])
                self.assertEqual(self.ops.calls[0][1], (
                    "pr", "list", "--head", "issue/7", "--state", "all", "--json",
                    "number,state,url,createdAt,mergedAt,isDraft,headRefOid",
                ))
                self.assertEqual(self.ops.calls[1][1], ("pr", "checks", "42", "--json", "name,state,bucket"))
                self.assertTrue(all(call[2]["cwd"] == str(self.repo) for call in self.ops.calls))

    def test_verify_done_recognizes_only_a_closing_handoff_before_pr_proof(self):
        note = "/tmp/worker notes/handoff.md"
        block = f"```\n/ce-handoff resume {note}\n```"
        for text in (
            f"{block}\n\nMore prose.",
            f"{block}\n\n```\nLater code.\n```",
            f"```\nEarlier code.\n```\n/ce-handoff resume {note}\n```",
            f"````\n{block}\n````",
            "```\n/ce-handoff resume notes/handoff.md\n```",
            "```\n/ce-handoff resume /tmp/handoff.txt\n```",
            f"```\n/ce-handoff resume {note}\nExtra line.\n```",
        ):
            with self.subTest(text=text):
                self.records = records_with_final(text)
                self.assertEqual(self.verify()["state"], "done")

        self.ops.calls.clear()
        final = f"Progress saved.\n\n{block}\n \t\n"
        self.records = records_with_final(final)
        result = self.verify(handoff_note=note)
        self.assertEqual(result["state"], "ended_without_proof")
        self.assertEqual(result["detail"], "handoff written: run fresh")
        self.assertEqual(result["final_message"], final)
        self.assertEqual(self.ops.calls, [])

    def test_verify_done_recognizes_handoff_for_a_worker_without_an_issue(self):
        note = "/tmp/handoff.md"
        self.worker.pop("issue")
        self.records = records_with_final(f"```\n/ce-handoff resume {note}\n```")
        self.assertEqual(self.verify(handoff_note=note)["state"], "ended_without_proof")
        self.assertEqual(self.ops.calls, [])

    def test_verify_done_recognizes_handoff_before_document_proof(self):
        artifact = self.artifact()
        self.worker_wrote("docs/plans/x-requirements.md")
        note = "/tmp/handoff.md"
        summary = f"Saved `{artifact}`."
        for command in ("ce-brainstorm", "ce-plan"):
            with self.subTest(command=command):
                self.worker["entry_command"] = command
                self.records = records_with_final(summary)
                self.assertEqual(self.verify()["state"], "done")

                self.ops.calls.clear()
                self.records = records_with_final(f"{summary}\n\n```\n/ce-handoff resume {note}\n```")
                self.assertEqual(self.verify(handoff_note=note)["state"], "ended_without_proof")
                self.assertEqual(self.ops.calls, [])

    def test_verify_done_requires_a_changed_head_after_fresh_for_the_same_pr(self):
        self.worker["fresh_from_pr"] = {"number": 42, "head_sha": "old-head"}
        for state in ("OPEN", "MERGED"):
            with self.subTest(state=state):
                self.ops.calls.clear()
                self.ops.prs = success([dict(pr(state=state), headRefOid="old-head")])
                result = self.verify()
                self.assertEqual(result["state"], "ended_without_proof")
                self.assertEqual(result["detail"], "no new PR or PR update since the fresh session")
                self.assertEqual(result["final_message"], self.final)
                self.assertEqual([call[1][:2] for call in self.ops.calls], [("pr", "list")])

        self.ops.prs = success([dict(pr(), headRefOid="new-head")])
        self.ops.checks = success([check(bucket="pending")])
        self.assertEqual(self.verify()["state"], "awaiting_checks")
        self.ops.checks = success([check()])
        result = self.verify()
        self.assertEqual(result["state"], "done")
        self.assertEqual(result["pr"], 42)

    def test_verify_done_uses_a_new_pr_number_after_fresh(self):
        self.worker["fresh_from_pr"] = {"number": 42, "head_sha": "old-head"}
        self.ops.prs = success([
            dict(pr(number=42, age=60), headRefOid="old-head"),
            dict(pr(number=43, age=120), headRefOid="old-head"),
        ])
        result = self.verify()
        self.assertEqual(result["state"], "done")
        self.assertEqual(result["pr"], 43)
        self.assertEqual(self.ops.calls[-1][1], ("pr", "checks", "43", "--json", "name,state,bucket"))

    def test_pending_checks_never_overdue_and_can_become_done(self):
        for age in (120, 3600, 7200):
            with self.subTest(age=age):
                self.ops.prs = success([pr(age=age)])
                self.ops.checks = success([check("build", "pass"), check("tests", "pending")])
                result = self.verify()
                self.assertEqual(result["state"], "awaiting_checks")
                self.assertFalse(result["overdue"])
                self.assertIsNone(result["final_message"])
        self.ops.checks = success([check()])
        self.assertEqual(self.verify()["state"], "done")

    def test_failing_checks_are_named_even_when_another_check_is_pending(self):
        self.ops.checks = success([check("unit tests", "fail"), check("lint", "fail"), check("deploy", "pending")])
        result = self.verify()
        self.assertEqual(result["state"], "ended_without_proof")
        self.assertIn("unit tests", result["detail"])
        self.assertIn("lint", result["detail"])
        self.assertEqual(result["final_message"], self.final)

    def test_cancelled_and_skipped_checks_do_not_prove_all_checks_passed(self):
        for bucket in ("cancel", "skipping"):
            with self.subTest(bucket=bucket):
                self.ops.checks = success([check("tests", bucket)])
                self.assertEqual(self.verify()["state"], "ended_without_proof")

    def test_declared_no_ci_requires_ten_minute_grace(self):
        self.config["no_ci_repos"] = [str(self.repo)]
        for response in (success([]), failure("no checks reported on branch"), failure("No checks were reported")):
            for age, state in ((540, "awaiting_checks"), (600, "done"), (660, "done")):
                with self.subTest(response=response, age=age):
                    self.ops.prs = success([pr(age=age)])
                    self.ops.checks = response
                    result = self.verify()
                    self.assertEqual(result["state"], state)
                    self.assertEqual(result["no_ci"], state == "done")
                    if state == "done":
                        self.assertIn("no CI", result["detail"])

    def test_undeclared_repo_with_empty_checks_waits_and_only_then_is_overdue(self):
        for age in (120, 3599, 3600, 7200):
            for response in (success([]), failure("no checks reported")):
                with self.subTest(age=age, response=response):
                    self.ops.prs = success([pr(age=age)])
                    self.ops.checks = response
                    result = self.verify()
                    self.assertEqual(result["state"], "awaiting_checks")
                    self.assertFalse(result["no_ci"])
                    self.assertEqual(result["overdue"], age >= 3600)

    def test_failed_check_lookup_never_counts_as_no_ci(self):
        for declared in (False, True):
            for age in (660, 3600):
                for response in (failure("HTTP 401"), failure("HTTP 503", data=[check()]), TimeoutError("timed out")):
                    with self.subTest(declared=declared, age=age, response=response):
                        self.config["no_ci_repos"] = [str(self.repo)] if declared else []
                        self.ops.prs = success([pr(age=age)])
                        self.ops.checks = response
                        result = self.verify()
                        self.assertEqual(result["state"], "awaiting_checks")
                        self.assertFalse(result["no_ci"])
                        self.assertEqual(result["overdue"], age >= 3600)
                        self.assertIn("lookup failed", result["detail"])

    def test_no_checks_text_must_be_in_stderr_not_stdout(self):
        self.config["no_ci_repos"] = [str(self.repo)]
        self.ops.prs = success([pr(age=660)])
        self.ops.checks = adapters.CommandResult(False, 1, "no checks reported", "HTTP 401")
        self.assertEqual(self.verify()["state"], "awaiting_checks")

    def test_malformed_check_response_and_missing_creation_time_cannot_prove_no_ci(self):
        self.config["no_ci_repos"] = [str(self.repo)]
        for data in (None, {}, [check(bucket="unknown")]):
            with self.subTest(data=data):
                self.ops.prs = success([pr(age=3600)])
                self.ops.checks = success(data)
                result = self.verify()
                self.assertEqual(result["state"], "awaiting_checks")
                self.assertTrue(result["overdue"])
        self.ops.prs.data[0]["createdAt"] = "invalid"
        self.ops.checks = success([])
        result = self.verify()
        self.assertEqual(result["state"], "awaiting_checks")
        self.assertFalse(result["overdue"])

    def test_no_ci_declaration_must_name_this_absolute_repository(self):
        self.ops.prs = success([pr(age=660)])
        self.ops.checks = success([])
        for declaration in ([str(self.worktree)], ["repo"], str(self.repo)):
            with self.subTest(declaration=declaration):
                self.config["no_ci_repos"] = declaration
                self.assertEqual(self.verify()["state"], "awaiting_checks")

    def test_non_draft_checks_keep_existing_results_with_a_configured_guard(self):
        self.config["draft_guard_check"] = "ci"
        for age in (120, 660):
            for bucket, state in (("pass", "done"), ("pending", "awaiting_checks"),
                                  ("fail", "ended_without_proof"), ("cancel", "ended_without_proof"),
                                  ("skipping", "ended_without_proof")):
                with self.subTest(age=age, bucket=bucket):
                    self.ops.prs = success([dict(pr(age=age), isDraft=False)])
                    self.ops.checks = success([check("ci", bucket)])
                    self.assertEqual(self.verify()["state"], state)
        self.ops.checks = success([])
        self.assertEqual(self.verify()["state"], "awaiting_checks")

    def test_young_draft_awaits_checks_regardless_of_check_results(self):
        self.config["draft_guard_check"] = "ci"
        for checks in ([], [check()], [check(bucket="fail")], [check(bucket="pending")],
                       [check(bucket="cancel")], [check("ci", "fail")]):
            with self.subTest(checks=checks):
                self.ops.prs = success([dict(pr(age=finish.NO_CI_GRACE - 1), isDraft=True)])
                self.ops.checks = success(checks)
                self.assertEqual(self.verify()["state"], "awaiting_checks")

    def test_old_draft_with_pending_guard_awaits_checks(self):
        self.config["draft_guard_check"] = "ci"
        self.ops.prs = success([dict(pr(age=660), isDraft=True)])
        for others in ([], [check()], [check(bucket="skipping")]):
            for response in (success, lambda data: failure("checks pending", data=data)):
                with self.subTest(others=others, response=response):
                    self.ops.checks = response([check("ci", "pending"), *others])
                    result = self.verify()
                    self.assertEqual(result["state"], "awaiting_checks")
                    self.assertEqual(result["detail"], "checks pending")

    def test_old_draft_without_pending_or_real_failures_is_done(self):
        self.config["draft_guard_check"] = "ci"
        self.ops.prs = success([dict(pr(age=660), isDraft=True)])
        for guard in (None, "pass", "fail", "cancel", "skipping"):
            for others in ([], [check()], [check(bucket="skipping")],
                           [check(), check("lint", "skipping")]):
                with self.subTest(guard=guard, others=others):
                    self.ops.checks = success([check("ci", guard)] + others if guard else others)
                    result = self.verify()
                    self.assertEqual(result["state"], "done")
                    self.assertNotIn(result["state"], start.SLOT_STATES)
                    self.assertEqual(result["pr"], 42)
                    self.assertIn("draft", result["detail"].lower())

    def test_old_draft_with_other_pending_check_awaits_checks(self):
        self.config["draft_guard_check"] = "ci"
        self.ops.prs = success([dict(pr(age=660), isDraft=True)])
        for guard in (None, "pass", "fail", "cancel", "skipping", "pending"):
            with self.subTest(guard=guard):
                checks = [check("tests", "pending")]
                self.ops.checks = success(checks + [check("ci", guard)] if guard else checks)
                result = self.verify()
                self.assertEqual(result["state"], "awaiting_checks")
                self.assertEqual(result["detail"], "checks pending")

    def test_old_draft_real_failure_precedes_pending_checks_and_guard(self):
        self.config["draft_guard_check"] = "ci"
        self.ops.prs = success([dict(pr(age=660), isDraft=True)])
        for bucket in ("fail", "cancel"):
            for guard in (None, "pass", "fail", "cancel", "skipping", "pending"):
                for response in (success, lambda data: failure("checks failed", data=data)):
                    with self.subTest(bucket=bucket, guard=guard, response=response):
                        checks = [check("tests", bucket), check("deploy", "pending")]
                        self.ops.checks = response(checks + [check("ci", guard)] if guard else checks)
                        result = self.verify()
                        self.assertEqual(result["state"], "ended_without_proof")
                        self.assertIn(f"tests ({bucket})", result["detail"])
                        self.assertNotIn("ci (", result["detail"])
                        self.assertEqual(result["final_message"], self.final)

    def test_old_check_free_draft_records_pr_and_draft_note_at_grace(self):
        for age in (finish.NO_CI_GRACE, finish.NO_CI_GRACE + 1):
            for response in (success([]), failure("no checks reported"), failure("No checks were reported")):
                with self.subTest(age=age, response=response):
                    self.ops.prs = success([dict(pr(age=age), isDraft=True)])
                    self.ops.checks = response
                    result = self.verify()
                    self.assertEqual(result["state"], "done")
                    self.assertEqual(result["pr"], 42)
                    self.assertEqual(result["url"], "https://example.test/pull/42")
                    self.assertIn("draft", result["detail"].lower())
                    self.assertFalse(result["no_ci"])

    def test_draft_failing_guard_and_thirteen_skipped_checks_is_done(self):
        self.config["draft_guard_check"] = "ci"
        self.ops.prs = success([dict(pr(age=660), isDraft=True)])
        checks = [check("ci", "fail"), *[check(f"lane-{n}", "skipping") for n in range(13)]]
        for response in (success(checks), failure("checks failed", data=checks)):
            with self.subTest(returncode=response.returncode):
                self.ops.checks = response
                result = self.verify()
                self.assertEqual(result["state"], "done")
                self.assertEqual(result["pr"], 42)
                self.assertIn("draft", result["detail"].lower())

    def test_draft_without_guard_counts_every_check(self):
        self.ops.prs = success([dict(pr(age=660), isDraft=True)])
        for bucket, state in (("pass", "done"), ("skipping", "done"),
                              ("fail", "ended_without_proof"), ("cancel", "ended_without_proof"),
                              ("pending", "awaiting_checks")):
            with self.subTest(bucket=bucket):
                self.ops.checks = success([check("ci", bucket)])
                self.assertEqual(self.verify()["state"], state)

    def test_declared_no_ci_draft_uses_same_draft_path(self):
        self.config.update(no_ci_repos=[str(self.repo)], draft_guard_check="ci")
        for age, state in ((finish.NO_CI_GRACE - 1, "awaiting_checks"), (finish.NO_CI_GRACE, "done")):
            for checks in ([], [check("ci", "fail"), check("lane", "skipping")]):
                with self.subTest(age=age, checks=checks):
                    self.ops.prs = success([dict(pr(age=age), isDraft=True)])
                    self.ops.checks = success(checks)
                    result = self.verify()
                    self.assertEqual(result["state"], state)
                    self.assertFalse(result["no_ci"])
                    if state == "done":
                        self.assertIn("draft", result["detail"].lower())

    def test_non_boolean_or_missing_is_draft_keeps_non_draft_behavior(self):
        self.config["draft_guard_check"] = "ci"
        for value in (False, None, 0, 1, "true", "false", [], {}):
            for response, state in ((success([]), "awaiting_checks"),
                                    (success([check("ci", "fail")]), "ended_without_proof"),
                                    (failure("checks failed", data=[check("ci", "fail")]), "awaiting_checks")):
                with self.subTest(value=value, response=response):
                    self.ops.prs = success([dict(pr(age=660), isDraft=value)])
                    self.ops.checks = response
                    self.assertEqual(self.verify()["state"], state)
        del self.ops.prs.data[0]["isDraft"]
        self.assertEqual(self.verify()["state"], "awaiting_checks")

    def test_draft_with_unknown_creation_time_cannot_finish(self):
        self.ops.prs = success([dict(pr(age=660), isDraft=True, createdAt="invalid")])
        self.ops.checks = success([check()])
        self.assertEqual(self.verify()["state"], "awaiting_checks")

    def test_draft_lookup_errors_and_invalid_check_data_cannot_finish(self):
        self.ops.prs = success([dict(pr(age=660), isDraft=True)])
        for response in (failure("HTTP 503"), TimeoutError("timed out"),
                         adapters.CommandResult(False, None, "", "timed out", [check()]),
                         success(None), success({}), success([check(bucket="unknown")]),
                         failure("checks failed", data=[check(bucket="unknown")])):
            with self.subTest(response=response):
                self.ops.checks = response
                self.assertEqual(self.verify()["state"], "awaiting_checks")

    def test_latest_open_pr_controls_draft_handling(self):
        self.ops.prs = success([dict(pr(age=700, number=40), isDraft=False),
                                dict(pr(age=660), isDraft=True),
                                dict(pr(age=600, state="MERGED", number=43), isDraft=False)])
        self.ops.checks = success([])
        result = self.verify()
        self.assertEqual(result["state"], "done")
        self.assertEqual(result["pr"], 42)
        self.ops.prs.data.append(dict(pr(age=600, number=44), isDraft=False))
        result = self.verify()
        self.assertEqual(result["state"], "awaiting_checks")
        self.assertEqual(result["pr"], 44)

    def test_draft_guard_config_requires_non_empty_string_and_strips_whitespace(self):
        self.assertEqual(herdr_coord._config_value("draft_guard_check", "  ci \t"), "ci")
        for value in ("", " \t\n", None, 1, True, []):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, "draft_guard_check"):
                    herdr_coord._config_value("draft_guard_check", value)

    def test_brainstorm_existing_relative_and_absolute_artifacts(self):
        self.worker["entry_command"] = "ce-brainstorm"
        artifact = self.artifact()
        self.worker_wrote("docs/plans/x-requirements.md")
        for named in ("docs/plans/x-requirements.md", str(artifact), artifact.as_posix()):
            for wrap in ("{}", "`{}`"):
                with self.subTest(named=named, wrap=wrap):
                    self.ops.calls.clear()
                    text = "Requirements saved to " + wrap.format(named) + "."
                    self.records = records_with_final(text)
                    result = self.verify()
                    self.assertEqual(result["state"], "done")
                    self.assertIsNone(result["pr"])
                    self.assertIsNone(result["url"])
                    self.assertEqual(result["final_message"], text)
                    self.assertFalse([call for call in self.ops.calls if call[0] == "gh"])

    def test_brainstorm_existing_file_the_worker_did_not_write_is_not_proof(self):
        # norm #329: the final text asked for confirmation and named docs/AGENTS.md, an existing repo file.
        self.worker["entry_command"] = "ce-brainstorm"
        self.artifact("docs/AGENTS.md")
        self.worker_wrote()
        text = "Synthesis follows the rules in docs/AGENTS.md. Confirm and I'll write the requirements-only plan next."
        self.records = records_with_final(text)
        result = self.verify()
        self.assertEqual(result["state"], "ended_without_proof")
        self.assertEqual(result["final_message"], text)
        self.assertFalse([call for call in self.ops.calls if call[0] == "gh"])
        # A written artifact named after an untouched one still proves the run.
        self.artifact()
        self.worker_wrote("docs/plans/x-requirements.md")
        self.records = records_with_final("Read docs/AGENTS.md; saved docs/plans/x-requirements.md.")
        result = self.verify()
        self.assertEqual(result["state"], "done")
        self.assertIn("x-requirements.md", result["detail"])
        # Unreadable git status never proves the artifact.
        del self.ops.git
        self.ops.git_status = failure("not a git repository")
        self.assertEqual(self.verify()["state"], "ended_without_proof")

    def test_strategy_artifact_is_done_and_without_one_uses_the_pr(self):
        self.worker["entry_command"] = "ce-strategy"
        self.artifact("STRATEGY.md")
        self.records = records_with_final("Strategy written to STRATEGY.md.")
        # Changed in the worktree (uncommitted): done without a PR lookup.
        self.ops.git_status = success()
        self.ops.git_status.stdout = " M STRATEGY.md\n"
        result = self.verify()
        self.assertEqual(result["state"], "done")
        self.assertFalse([call for call in self.ops.calls if call[0] == "gh"])
        # Committed on the branch: diff against origin/main shows it.
        self.ops.calls.clear()
        self.ops.git_status = success()
        self.ops.git_diff = success()
        self.ops.git_diff.stdout = "STRATEGY.md\n"
        self.assertEqual(self.verify()["state"], "done")
        # A failed status with a non-empty diff is not proof.
        self.ops.calls.clear()
        self.ops.git_status = failure("not a git repository")
        self.assertTrue(self.verify()["state"] != "done" or
                        [call for call in self.ops.calls if call[0] == "gh"])
        self.assertTrue([call for call in self.ops.calls if call[0] == "gh"])
        diff_calls = [call for call in self.ops.calls if call[0] == "git" and call[1][0] == "diff"]
        self.assertEqual(diff_calls[0][1][2], "origin/main...HEAD")
        self.ops.git_status = success()
        # Pre-existing and untouched: not proof; falls through to the PR route.
        self.ops.calls.clear()
        self.ops.git_diff = success()
        result = self.verify()
        self.assertTrue([call for call in self.ops.calls if call[0] == "gh"])
        self.records = records_with_final("Strategy discussion finished; nothing saved yet.")
        self.ops.calls.clear()
        result = self.verify()
        self.assertNotEqual(result.get("reason"), "unsupported entry command")
        self.assertTrue([call for call in self.ops.calls if call[0] == "gh"])

    def test_plan_written_artifact_is_done(self):
        artifact = self.artifact("docs/plans/x-plan.md")
        artifact.write_text(PLAN_TEXT.replace("ce-brainstorm", "ce-plan-bootstrap"), encoding="utf-8")
        final = "Plan ready at docs/plans/x-plan.md. What would you like to do next?"
        for command, status, diff, writes in (
            ("ce-plan", "?? docs/plans/x-plan.md\0", "", []),
            ("/compound-engineering:ce-plan", "", "docs/plans/x-plan.md\0", []),
            ("ce-plan", "", "", self.wrote(artifact)),
            ("ce-plan", "", "", self.wrote(artifact, tool="Edit")),
        ):
            with self.subTest(command=command, status=status, diff=diff, writes=bool(writes)):
                self.worker["entry_command"] = command
                self.ops.git_status.stdout = status
                self.ops.git_diff.stdout = diff
                self.records = [*writes, *records_with_final(final)]
                self.ops.calls.clear()
                result = self.verify()
                self.assertEqual(result["state"], "done")
                self.assertEqual(result["detail"], f"plan artifact written: {artifact}")
                self.assertEqual(result["final_message"], final)
                self.assertIsNone(result["pr"])
                self.assertFalse([call for call in self.ops.calls if call[0] == "gh"])

    def test_plan_without_written_artifact_is_not_proof(self):
        self.worker["entry_command"] = "ce-plan"
        self.artifact("docs/plans/existing.md")
        for final in ("Planning finished.", "Plan ready at docs/plans/existing.md."):
            with self.subTest(final=final):
                self.records = records_with_final(final)
                self.ops.calls.clear()
                result = self.verify()
                self.assertEqual(result["state"], "ended_without_proof")
                self.assertEqual(result["detail"],
                                 "final message names no plan this worker wrote under the plans directory")
                self.assertFalse([call for call in self.ops.calls if call[0] == "gh"])

    def test_plan_that_changed_code_needs_a_pr(self):
        self.worker["entry_command"] = "ce-plan"
        self.artifact()
        self.records = records_with_final("Plan ready at docs/plans/x-requirements.md.")
        for status, diff in (
            ("?? docs/plans/x-requirements.md\0 M src/app.py\0", ""),
            ("", "docs/plans/x-requirements.md\0src/app.py\0"),
        ):
            with self.subTest(status=status, diff=diff):
                self.ops.git_status.stdout = status
                self.ops.git_diff.stdout = diff
                self.ops.prs = success([])
                result = self.verify()
                self.assertEqual(result["state"], "ended_without_proof")
                self.assertEqual(result["detail"], "no open PR on the worker branch")
                self.ops.prs = success([pr()])
                self.assertEqual(self.verify()["pr"], 42)

    def test_plan_that_moved_on_to_build_needs_a_pr(self):
        self.worker["entry_command"] = "ce-plan"
        self.artifact()
        self.worker_wrote("docs/plans/x-requirements.md")
        final = records_with_final("Plan ready at docs/plans/x-requirements.md.")
        entry = self.command("ce-plan")
        for stage in ("ce-work", "ce-debug", "lfg"):
            for advanced in (self.stage(f"compound-engineering:{stage}"), [self.command(stage)]):
                with self.subTest(stage=stage, kind=advanced[0]["type"]):
                    self.records = [entry, *advanced, *final]
                    self.ops.prs = success([])
                    result = self.verify()
                    self.assertEqual(result["state"], "ended_without_proof")
                    self.assertEqual(result["detail"], "no open PR on the worker branch")
                    self.ops.prs = success([pr()])
                    self.assertEqual(self.verify()["pr"], 42)

    def test_plan_own_entry_does_not_advance_the_run(self):
        self.worker["entry_command"] = "ce-plan"
        self.artifact()
        self.worker_wrote("docs/plans/x-requirements.md")
        final = records_with_final("Plan ready at docs/plans/x-requirements.md.")
        for entry in ("ce-plan", "compound-engineering:ce-plan"):
            with self.subTest(entry=entry):
                records = [self.command(entry), *self.stage(entry)]
                self.assertEqual(finish.later_stage(records), "ce-plan")
                self.assertIsNone(finish.later_stage(records, exclude={"ce-plan"}))
                self.records = [*records, *final]
                self.ops.calls.clear()
                self.assertEqual(self.verify()["state"], "done")
                self.assertFalse([call for call in self.ops.calls if call[0] == "gh"])

    def test_brainstorm_html_and_paths_with_spaces(self):
        self.worker["entry_command"] = "ce-brainstorm"
        artifact = self.artifact("docs/my work/plans/x requirements.html")
        self.worker_wrote("docs/my work/plans/x requirements.html")
        for text in (f"Saved `{artifact}`", "Saved docs/my work/plans/x requirements.html"):
            with self.subTest(text=text):
                self.records = records_with_final(text)
                self.assertEqual(self.verify()["state"], "done")

    def stage(self, skill, *, sidechain=False, failed=False):
        """A Skill call and its result, as norm #330's worker recorded them (Claude Code 2.1.304)."""
        use = {"type": "assistant", "isSidechain": sidechain, "message": {"role": "assistant", "content": [
            {"type": "tool_use", "id": "toolu_stage", "name": "Skill", "input": {"skill": skill, "args": "x"}}]}}
        result = {"type": "user", "isSidechain": sidechain, "message": {"role": "user", "content": [
            {"tool_use_id": "toolu_stage", "type": "tool_result", "content": f"Launching skill: {skill}"}
            | ({"is_error": True} if failed else {})]}}
        return [use, result]

    def command(self, name, *, wrap=False):
        text = (f"<command-message>{name}</command-message>\n<command-name>/{name}</command-name>\n"
                f"<command-args>#7</command-args>")
        if wrap:  # a loaded skill body that quotes a command record is not one
            text = "Base directory for this skill: x\n\nExample: " + text
        return {"type": "user", "isSidechain": False, "message": {"role": "user", "content": text}}

    def test_brainstorm_file_that_is_not_a_requirements_plan_is_not_proof(self):
        # norm #330, 2026-10-20: mid-build, the final message named a solutions note the worker wrote.
        self.worker["entry_command"] = "ce-brainstorm"
        notes = "docs/solutions/integration-issues/sessionstart-systemmessage-is-user-visible.md"
        self.artifact(notes)
        self.worker_wrote(notes, "docs/plans/bare-plan.md", "docs/plans/body-only.md", "docs/plans/x-requirements.md")
        plain = self.artifact("docs/plans/bare-plan.md")
        plain.write_text("# Plan without frontmatter\n", encoding="utf-8")
        body = self.artifact("docs/plans/body-only.md")
        body.write_text("# Plan\n\nartifact_contract: ce-unified-plan/v1\nproduct_contract_source: ce-brainstorm\n",
                        encoding="utf-8")
        other = self.artifact("docs/plans/x-requirements.md")
        other.write_text(PLAN_TEXT.replace("ce-brainstorm", "ce-plan"), encoding="utf-8")
        for named in (notes, "docs/plans/bare-plan.md", "docs/plans/body-only.md", "docs/plans/x-requirements.md"):
            with self.subTest(named=named):
                self.records = records_with_final(f"U6 done; wrote and committed `{named}`. Next U7.")
                result = self.verify()
                self.assertEqual(result["state"], "ended_without_proof")
                self.assertIn("requirements plan", result["detail"])
        other.write_text(PLAN_TEXT, encoding="utf-8")
        self.assertEqual(self.verify()["state"], "done")

    def test_brainstorm_that_moved_on_to_build_needs_a_pr(self):
        self.worker["entry_command"] = "ce-brainstorm"
        self.artifact()
        self.worker_wrote("docs/plans/x-requirements.md")
        final = records_with_final("Progress: U6 done, plan at docs/plans/x-requirements.md. Starting U7.")
        for label, records in (
            ("skill ce-plan", [*self.stage("compound-engineering:ce-plan"), *final]),
            ("skill ce-work", [*self.stage("compound-engineering:ce-work"), *final]),
            ("skill lfg", [*self.stage("lfg"), *final]),
            ("command ce-work", [self.command("compound-engineering:ce-work"), *final]),
            ("recorded stage", final),
        ):
            with self.subTest(label):
                self.worker.pop("advanced_stage", None)
                if label == "recorded stage":
                    self.worker["advanced_stage"] = "ce-work"
                self.records = records
                self.ops.calls.clear()
                self.ops.prs = success([])
                result = self.verify()
                self.assertEqual(result["state"], "ended_without_proof")
                self.assertEqual(result["detail"], "no open PR on the worker branch")
                self.assertTrue([call for call in self.ops.calls if call[0] == "gh"])
                self.ops.prs = success([pr()])
                result = self.verify()
                self.assertEqual(result["state"], "done")
                self.assertEqual(result["pr"], 42)
        self.worker.pop("advanced_stage")
        # Neither a sidechain's skill, a skill body quoting a command, nor a non-build skill moves the run on.
        for records in ([*self.stage("compound-engineering:ce-work", sidechain=True), *final],
                        [self.command("compound-engineering:ce-work", wrap=True), *final],
                        [*self.stage("compound-engineering:ce-doc-review"), *final],
                        [self.command("compound-engineering:ce-brainstorm"), *final]):
            with self.subTest(first=records[0]["type"]):
                self.records = records
                self.ops.calls.clear()
                self.assertEqual(self.verify()["state"], "done")
                self.assertFalse([call for call in self.ops.calls if call[0] == "gh"])

    def test_strategy_that_moved_on_to_build_needs_a_pr(self):
        self.worker["entry_command"] = "ce-strategy"
        self.artifact("STRATEGY.md")
        self.worker_wrote("STRATEGY.md")
        self.records = [*self.stage("compound-engineering:ce-work"), *records_with_final("Strategy in STRATEGY.md.")]
        self.ops.prs = success([])
        self.assertEqual(self.verify()["state"], "ended_without_proof")

    def test_later_stage_reads_the_real_producer_shape(self):
        # A Skill call as norm #330's worker made it (Claude Code 2.1.304, CE 3.30.4).
        records, _ = transcript.read_records(FIXTURE)
        self.assertIsNone(finish.later_stage(records))
        self.assertEqual(finish.later_stage([*records, *self.stage("compound-engineering:ce-plan")]), "ce-plan")
        self.assertIsNone(finish.later_stage([dict(record, type="api-request-blob")
                                              for record in self.stage("compound-engineering:ce-plan")]))
        # A denied call, or one whose result has not arrived, has not moved the run on.
        self.assertIsNone(finish.later_stage(self.stage("compound-engineering:ce-work", failed=True)))
        self.assertIsNone(finish.later_stage(self.stage("compound-engineering:ce-work")[:1]))

    def test_brainstorm_that_changed_more_than_its_plan_needs_a_pr(self):
        # However the build started (a plain prompt, a subagent), changed code means it went on.
        self.worker["entry_command"] = "ce-brainstorm"
        self.artifact()
        self.records = records_with_final("Plan at docs/plans/x-requirements.md.")
        self.ops.prs = success([])
        for label, status, diff, expected in (
            ("plan only, uncommitted", "?? docs/plans/x-requirements.md\0", "", "done"),
            ("plan only, committed", "", "docs/plans/x-requirements.md\0", "done"),
            ("other case, same file", "?? DOCS/Plans/x-requirements.md\0", "", "done" if os.name == "nt"
             else "ended_without_proof"),
            ("untracked new code", "?? docs/plans/x-requirements.md\0?? src/new.py\0", "", "ended_without_proof"),
            ("renamed plan", "R  docs/plans/x-requirements.md\0docs/plans/old.md\0", "", "ended_without_proof"),
            ("diff path that looks like a status entry", "",
             "docs/plans/x-requirements.md\0ab docs/plans/x-requirements.md\0", "ended_without_proof"),
            ("diff path starting with ??", "", "?? docs/plans/x-requirements.md\0", "ended_without_proof"),
            ("committed code", "", "docs/plans/x-requirements.md\0scripts/alarm.py\0", "ended_without_proof"),
            ("modified tracked file", " M scripts/alarm.py\0?? docs/plans/x-requirements.md\0", "",
             "ended_without_proof"),
            ("renamed file", "R  scripts/new.py\0scripts/old.py\0", "docs/plans/x-requirements.md\0",
             "ended_without_proof"),
        ):
            with self.subTest(label):
                self.ops.calls.clear()
                self.ops.git_status = success()
                self.ops.git_status.stdout = status
                self.ops.git_diff = success()
                self.ops.git_diff.stdout = diff
                result = self.verify()
                self.assertEqual(result["state"], expected)
                self.assertEqual(bool([call for call in self.ops.calls if call[0] == "gh"]), expected != "done")
        # Git that cannot answer never lets the plan prove the run; the transcript still names the write.
        self.records = [*self.wrote(self.worktree / "docs/plans/x-requirements.md"),
                        *records_with_final("Plan at docs/plans/x-requirements.md.")]
        self.ops.git_status = failure("not a git repository")
        self.assertEqual(self.verify()["state"], "ended_without_proof")
        self.ops.git_status = success()
        self.ops.git_diff = failure("unknown revision origin/main")
        self.assertEqual(self.verify()["state"], "ended_without_proof")

    def test_brainstorm_plan_shapes(self):
        cases = (
            ("docs/plans/a.md", PLAN_TEXT, True),
            ("docs/plans/crlf.md", PLAN_TEXT.replace("\n", "\r\n"), True),
            ("docs/plans/bom.md", "\ufeff" + PLAN_TEXT, True),
            ("docs/plans/quoted.md", PLAN_TEXT.replace("ce-brainstorm", "'ce-brainstorm'"), True),
            ("docs/plans/comment.md", PLAN_TEXT.replace("ce-unified-plan/v1", "ce-unified-plan/v1  # v1"), True),
            ("docs/plans/glued.md", PLAN_TEXT.replace("ce-brainstorm", "ce-brainstorm#draft"), False),
            ("docs/plans/other-source.md", PLAN_TEXT.replace("ce-brainstorm", "ce-plan"), False),
            ("docs/plans/other-contract.md", PLAN_TEXT.replace("/v1", "/v2"), False),
            ("docs/plans/unclosed.md", PLAN_TEXT.replace("execution: code\n---", "execution: code"), False),
            ("docs/solutions/a.md", PLAN_TEXT, False),
            ("docs/plans/sub/a.md", PLAN_TEXT, False),
            ("docs/plans/a.html", "<header><dl><dt>artifact_contract</dt><dd>ce-unified-plan/v1</dd>"
             "<dt>product_contract_source</dt><dd>ce-brainstorm</dd></dl></header>", True),
            ("docs/plans/big.html", "<style>" + "x" * 200_000 + "</style><p>Artifact contract: ce-unified-plan/v1"
             " · Contract source: ce-brainstorm</p>", True),
            ("docs/plans/entities.html", "<p>Artifact&nbsp;contract &middot; ce-unified-plan/v1</p>"
             "<p>Product&nbsp;contract&nbsp;source &mdash; ce-brainstorm</p>", True),
            ("docs/plans/prose.html", "<p>artifact_contract: ce-unified-plan/v1</p><p>product_contract_source: "
             "ce-plan</p><p>Builds on the ce-brainstorm requirements.</p>", False),
            ("docs/plans/styled.html", "<style>.contract-source::after{content:'ce-brainstorm'}</style>"
             "<p>artifact_contract: ce-unified-plan/v1</p><p>product_contract_source: ce-plan</p>", False),
        )
        for name, content, expected in cases:
            with self.subTest(name):
                path = self.artifact(name)
                path.write_text(content, encoding="utf-8")
                self.assertEqual(finish._is_brainstorm_plan(path), expected)

    def test_unified_plan_shapes(self):
        for name, content, expected in (
            ("docs/plans/bootstrap.md", PLAN_TEXT.replace("ce-brainstorm", "ce-plan-bootstrap"), True),
            ("docs/plans/brainstorm.md", PLAN_TEXT, True),
            ("docs/plans/other-source.md", PLAN_TEXT.replace("ce-brainstorm", "other"), True),
            ("docs/plans/a.html", "<header><p>Artifact contract: ce-unified-plan/v1</p>"
             "<p>Product contract source: ce-plan-bootstrap</p></header>", True),
            ("docs/plans/entities.html", "<p>Artifact&nbsp;contract &mdash; ce-unified-plan/v1</p>"
             "<p>Contract source: ce-brainstorm</p>", True),
            ("docs/x-plan.md", PLAN_TEXT, False),
            ("docs/solutions/x-note.md", PLAN_TEXT, False),
            ("docs/plans/no-contract.md", "---\ntitle: Plan\n---\n# Plan\n", False),
            ("docs/plans/body-only.md", "# Plan\n\nartifact_contract: ce-unified-plan/v1\n", False),
            ("docs/plans/other-contract.md", PLAN_TEXT.replace("/v1", "/v2"), False),
            ("docs/plans/hidden.html", "<style>artifact_contract: ce-unified-plan/v1</style>"
             "<script>artifact_contract: ce-unified-plan/v1</script><p>Plan</p>", False),
        ):
            with self.subTest(name=name):
                path = self.artifact(name)
                path.write_text(content, encoding="utf-8")
                self.assertEqual(finish._is_unified_plan(path), expected)

    def test_brainstorm_missing_outside_and_non_artifact_paths(self):
        self.worker["entry_command"] = "ce-brainstorm"
        outside = self.root / "outside-requirements.md"
        outside.write_text("# Outside", encoding="utf-8")
        other = self.artifact("docs/requirements.txt")
        directory = self.worktree / "directory.md"
        directory.mkdir()
        self.worker_wrote("docs/plans/missing-requirements.md", "docs/requirements.txt", "directory.md")
        for named in ("docs/plans/missing-requirements.md", str(outside), "../outside-requirements.md", str(other), str(directory)):
            with self.subTest(named=named):
                text = f"Saved `{named}`."
                self.records = records_with_final(text)
                result = self.verify()
                self.assertEqual(result["state"], "ended_without_proof")
                self.assertEqual(result["final_message"], text)
                self.assertFalse([call for call in self.ops.calls if call[0] == "gh"])

    def test_artifact_url_is_not_a_worktree_path(self):
        self.worker["entry_command"] = "ce-brainstorm"
        self.artifact()
        self.worker_wrote("docs/plans/x-requirements.md")
        self.records = records_with_final("See https://example.test/docs/plans/x-requirements.md")
        self.assertEqual(self.verify()["state"], "ended_without_proof")

    def test_artifact_extension_must_be_the_filename_extension(self):
        self.worker["entry_command"] = "ce-brainstorm"
        self.artifact()
        self.worker_wrote("docs/plans/x-requirements.md")
        self.records = records_with_final("Saved docs/plans/x-requirements.md.bak")
        self.assertEqual(self.verify()["state"], "ended_without_proof")

    def test_no_pr_returns_last_main_thread_assistant_text(self):
        self.ops.prs = success([])
        result = self.verify()
        self.assertEqual(result["state"], "ended_without_proof")
        self.assertEqual(result["final_message"], self.final)
        self.assertIsNone(result["pr"])
        self.assertEqual(len(self.ops.calls), 1)

    def test_closed_pr_is_not_done_proof(self):
        self.ops.prs = success([pr(state="CLOSED")])
        self.assertEqual(self.verify()["state"], "ended_without_proof")

    def test_merged_pr_is_done_and_records_proof_for_cleanup(self):
        self.ops.prs = success([pr(state="MERGED", number=40, age=200), pr(state="MERGED")])
        self.ops.checks = AssertionError("merged proof does not need check lookup")
        result = self.verify()
        self.assertEqual(result["state"], "done")
        self.assertEqual(result["pr"], 42)
        self.assertEqual(result["url"], "https://example.test/pull/42")
        self.assertIn("merged", result["detail"])
        self.assertEqual(len(self.ops.calls), 1)
        self.worker.update(result)
        self.assertTrue(finish.cleanup(self.worker, ops=self.ops)["cleaned"])

    def test_selects_latest_open_pr_on_branch(self):
        self.ops.prs = success([pr(age=200, number=40), pr(age=120, number=42), pr(age=60, state="MERGED", number=43)])
        self.assertEqual(self.verify()["pr"], 42)

    def test_pr_lookup_failure_is_retried_without_claiming_proof(self):
        self.ops.prs = failure("HTTP 503")
        result = self.verify()
        self.assertEqual(result["state"], "awaiting_checks")
        self.assertIn("HTTP 503", result["detail"])
        self.assertEqual(len(self.ops.calls), 1)

    def test_cleanup_open_or_closed_pr_does_not_touch_workspace(self):
        for state in ("OPEN", "CLOSED"):
            with self.subTest(state=state):
                self.ops.prs = success([pr(state=state)])
                self.ops.calls.clear()
                result = finish.cleanup(self.worker, ops=self.ops)
                self.assertFalse(result["cleaned"])
                self.assertIn("not merged", result["reason"])
                self.assertEqual([call[0] for call in self.ops.calls], ["gh"])

    def test_cleanup_successful_agent_get_means_process_still_alive(self):
        self.ops.prs = success([pr(state="MERGED")])
        for status in ("working", "idle", "done"):
            with self.subTest(status=status):
                self.ops.calls.clear()
                self.ops.agent = success({"result": {"agent": {"status": status}}})
                result = finish.cleanup(self.worker, ops=self.ops)
                self.assertFalse(result["cleaned"])
                self.assertIn("still alive", result["reason"])
                self.assertEqual(len(self.ops.calls), 2)

    def test_cleanup_merged_exited_worker_closes_and_retains_worktree(self):
        self.ops.prs = success([pr(state="MERGED")])
        before = copy.deepcopy(self.worker)
        result = finish.cleanup(self.worker, ops=self.ops)
        self.assertTrue(result["cleaned"])
        self.assertEqual(self.worker, before)
        self.assertEqual([(call[0], call[1]) for call in self.ops.calls[1:]], [
            ("herdr", ("agent", "get", "issue-7-probe")),
            ("herdr", ("workspace", "get", "workspace-7")),
            ("herdr", ("workspace", "close", "workspace-7")),
        ])
        self.assertTrue(self.worktree.exists())
        self.assertTrue(all("--force" not in call[1] and "branch" not in call[1] for call in self.ops.calls))

    def test_cleanup_tabbed_issue_closes_only_its_pane(self):
        self.worker.update(state="done", workspace_id="w17", tab_id="w17:t2", pane_id="w17:p2")
        self.ops.prs = success([pr(state="MERGED")])
        workspace = self.ops.workspace
        for linked in (False, True, None):
            workspace.data["result"]["workspace"]["worktree"] = {
                "checkout_path": str(self.repo), "is_linked_worktree": linked,
            }
            self.ops.workspace = workspace if linked is not None else failure("Workspace not found", "workspace_not_found")
            for agent in (failure("No agent occupies the pane", "agent_not_found"), self.alive("idle")):
                with self.subTest(linked=linked, agent_present=agent.ok):
                    self.ops.calls.clear()
                    self.ops.agent = agent

                    self.assertTrue(finish.cleanup(self.worker, ops=self.ops)["cleaned"])

                    calls = [args for kind, args, _ in self.ops.calls if kind == "herdr"]
                    self.assertIn(("workspace", "get", "w17"), calls)
                    self.assertIn(("pane", "close", "w17:p2"), calls)
                    self.assertFalse(any(args[:2] == ("workspace", "close") for args in calls))
                    self.assertTrue(self.worktree.is_dir())

    def test_cleanup_abandoned_worker_needs_no_pr_but_still_requires_exit(self):
        self.worker["abandoned"] = True
        self.ops.prs = AssertionError("abandoned worker must not query GitHub")
        self.ops.agent = success({"result": {"agent": {}}})
        self.assertFalse(finish.cleanup(self.worker, ops=self.ops)["cleaned"])
        self.ops.agent = failure("No agent occupies the pane", "agent_not_found")
        self.assertTrue(finish.cleanup(self.worker, ops=self.ops)["cleaned"])
        self.assertTrue(all(call[0] != "gh" for call in self.ops.calls))

    def test_cleanup_without_an_agent_retains_worktree_and_branch(self):
        self.worker.pop("agent_name")
        self.worker.update(state="start_failed", abandoned=True)
        self.ops.agent = AssertionError("no agent was ever started")
        self.ops.prs = AssertionError("abandoned worker must not query GitHub")
        for workspace in (None, "workspace-7"):
            with self.subTest(workspace=workspace):
                self.worker["workspace_id"] = workspace
                before = copy.deepcopy(self.worker)
                self.ops.calls.clear()

                result = finish.cleanup(self.worker, ops=self.ops)

                self.assertTrue(result["cleaned"])
                self.assertIn("branch retained", result["reason"])
                expected = [("herdr", ("workspace", "get", workspace)),
                            ("herdr", ("workspace", "close", workspace))] if workspace else []
                self.assertEqual([(kind, args) for kind, args, _ in self.ops.calls], expected)
                self.assertEqual(self.worker, before)

    def test_cleanup_without_an_agent_retains_dirty_worktree(self):
        self.worker.pop("agent_name")
        self.worker.pop("workspace_id")
        self.worker.update(state="start_failed", abandoned=True)
        marker = self.worktree / "notes.md"
        marker.write_text("keep", encoding="utf-8")
        result = finish.cleanup(self.worker, ops=self.ops)
        self.assertTrue(result["cleaned"])
        self.assertEqual(marker.read_text(encoding="utf-8"), "keep")
        self.assertEqual(self.ops.calls, [])
        self.assertEqual(self.worker["branch"], "issue/7")

    def test_cleanup_without_an_agent_still_requires_repository_and_worktree_identity(self):
        self.worker.pop("agent_name")
        self.worker.update(state="start_failed", abandoned=True)
        for missing in ("repo_path", "worktree_path"):
            with self.subTest(missing=missing):
                worker = {**self.worker, missing: None}
                result = finish.cleanup(worker, ops=self.ops)
                self.assertFalse(result["cleaned"])
                self.assertIn("identity", result["reason"])
                self.assertEqual(self.ops.calls, [])

    def test_cleanup_workspace_already_gone_retains_worktree(self):
        self.ops.prs = success([pr(state="MERGED")])
        self.ops.close = failure("Workspace not found", "workspace_not_found")
        self.assertTrue(finish.cleanup(self.worker, ops=self.ops)["cleaned"])
        self.assertTrue(self.worktree.is_dir())
        self.assertFalse(any(kind == "git" for kind, _, _ in self.ops.calls))

    def junction(self, link, target):
        if os.name != "nt":
            self.skipTest("directory junctions are a Windows feature")
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)
        self.assertTrue(os.path.isjunction(link))

    def test_brainstorm_artifact_still_proves_the_run_after_its_commit_merges(self):
        # Review 2026-10-19: once the worker's commit is merged and fetched, origin/main contains it,
        # so status and the three-dot diff are both empty.
        def git(*args, cwd):
            subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                           check=True, capture_output=True)
        origin, repo = self.root / "origin.git", self.root / "main checkout"
        git("init", "-q", "--bare", "-b", "main", str(origin), cwd=self.root)
        git("clone", "-q", str(origin), str(repo), cwd=self.root)
        (repo / "README.md").write_text("readme", encoding="utf-8")
        git("add", "README.md", cwd=repo)
        git("commit", "-qm", "init", cwd=repo)
        git("push", "-q", "origin", "HEAD:main", cwd=repo)
        git("fetch", "-q", "origin", cwd=repo)
        tree = self.root / "real tree"
        git("worktree", "add", "-q", "-b", "issue/7", str(tree), "origin/main", cwd=repo)
        doc = tree / "docs" / "plans" / "x-requirements.md"
        doc.parent.mkdir(parents=True)
        doc.write_text(PLAN_TEXT, encoding="utf-8")
        git("add", ".", cwd=tree)
        git("commit", "-qm", "requirements", cwd=tree)
        self.worker.update(entry_command="ce-brainstorm", worktree_path=str(tree), branch="issue/7")
        self.ops.git = adapters.git
        final = "Saved docs/plans/x-requirements.md."
        self.records = records_with_final(final)
        self.assertEqual(self.verify()["state"], "done")  # git shows the branch's commit
        git("push", "-q", "origin", "HEAD:main", cwd=tree)  # merged
        git("fetch", "-q", "origin", cwd=tree)
        self.assertEqual(self.verify()["state"], "ended_without_proof")  # git alone no longer can
        # The run's transcript shows the write (producer shape: norm #330, Claude Code 2.1.304).
        self.records = [*self.wrote(doc), *records_with_final(final)]
        self.assertEqual(self.verify()["state"], "done")
        # Rebased onto a main that changed another file: that file is not the worker's.
        (repo / "upstream.md").write_text("upstream", encoding="utf-8")
        git("pull", "-q", "--ff-only", "origin", "main", cwd=repo)
        git("add", "upstream.md", cwd=repo)
        git("commit", "-qm", "upstream", cwd=repo)
        git("push", "-q", "origin", "HEAD:main", cwd=repo)
        git("fetch", "-q", "origin", cwd=tree)
        git("rebase", "-q", "origin/main", cwd=tree)
        self.records = [*self.wrote(doc), *records_with_final("Followed upstream.md.")]
        self.assertEqual(self.verify()["state"], "ended_without_proof")

    def wrote(self, path, *, failed=False, tool="Write", wire=False):
        use = {"type": "assistant", "isSidechain": False, "message": {"role": "assistant", "content": [
            {"type": "tool_use", "id": "toolu_write", "name": tool,
             "input": {"notebook_path" if tool == "NotebookEdit" else "file_path": str(path), "content": "x"}}]}}
        result = {"type": "user", "isSidechain": False, "message": {"role": "user", "content": [
            {"tool_use_id": "toolu_write", "type": "tool_result",
             "content": f"File created successfully at: {path}"} | ({"is_error": True} if failed else {})]}}
        if wire:
            use, result = dict(use, type="api-request-blob"), dict(result, type="api-request-blob")
        return [use, result]

    def unidentified(self, path):
        use, result = self.wrote(path)
        del use["message"]["content"][0]["id"]
        del result["message"]["content"][0]["tool_use_id"]
        return [use, result]

    def test_brainstorm_transcript_write_decision_table(self):
        self.worker["entry_command"] = "ce-brainstorm"
        doc = self.artifact()
        other = self.artifact("docs/plans/other-requirements.md")
        self.worker_wrote()  # git shows nothing, so only the transcript can prove it
        final = records_with_final("Saved docs/plans/x-requirements.md.")
        for records, expected in (
            ([*self.wrote(doc), *final], "done"),
            ([*self.wrote(doc, tool="Edit"), *final], "done"),
            ([*self.wrote(doc, tool="MultiEdit"), *final], "done"),
            ([*self.wrote("docs/plans/x-requirements.md"), *final], "done"),  # relative path
            ([*self.wrote(doc, failed=True), *final], "ended_without_proof"),
            ([*self.wrote(doc, tool="Read"), *final], "ended_without_proof"),      # read, not written
            ([*self.unidentified(doc), *final], "ended_without_proof"),           # no ids to pair
            ([*self.wrote(other), *final], "ended_without_proof"),                 # a different file
            ([*self.wrote(doc, wire=True), *final], "ended_without_proof"),        # wire copies only
            ([self.wrote(doc)[0], *final], "ended_without_proof"),                 # no result yet
            (final, "ended_without_proof"),
        ):
            with self.subTest(index=len(records), first=records[0].get("type"), expected=expected):
                self.records = records
                self.assertEqual(self.verify()["state"], expected)

    def test_cleanup_leaves_node_modules_junctions_and_their_targets_untouched(self):
        # Live 2026-10-15 (example-repo #2411): the worktree's node_modules was a junction to the main
        # checkout's, and `git worktree remove` (no --force) emptied the main checkout's node_modules.
        def git(*args, cwd, **kwargs):
            subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)
        repo = self.root / "real repo"
        git("init", "-q", str(repo), cwd=self.root)
        (repo / ".gitignore").write_text("node_modules/\n", encoding="utf-8")
        git("add", ".gitignore", cwd=repo)
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init", cwd=repo)
        (repo / "node_modules" / "pkg").mkdir(parents=True)
        (repo / "node_modules" / "pkg" / "index.js").write_text("keep", encoding="utf-8")
        tree = self.root / "real tree"
        git("worktree", "add", "-q", "-b", "issue/7", str(tree), cwd=repo)
        self.junction(tree / "node_modules", repo / "node_modules")
        (tree / "packages" / "app").mkdir(parents=True)
        self.junction(tree / "packages" / "app" / "node_modules", repo / "node_modules")
        self.ops.git = adapters.git
        self.ops.prs = success([pr(state="MERGED")])
        self.worker.update(repo_path=str(repo), worktree_path=str(tree))
        self.assertEqual(finish.cleanup(self.worker, ops=self.ops),
                         {"cleaned": True, "reason": "worker finished; worktree left for the nightly sweep; branch retained"})
        self.assertTrue(tree.is_dir())
        self.assertTrue(os.path.isjunction(tree / "node_modules"))
        self.assertTrue(os.path.isjunction(tree / "packages" / "app" / "node_modules"))
        self.assertEqual((repo / "node_modules" / "pkg" / "index.js").read_text(encoding="utf-8"), "keep")

    def test_cleanup_retains_a_broken_directory_symlink(self):
        if os.name != "nt":
            self.skipTest("Windows directory symlinks")
        gone = self.root / "gone"
        gone.mkdir()
        made = subprocess.run(["cmd", "/c", "mklink", "/D", str(self.worktree / "cache"), str(gone)],
                              capture_output=True)
        if made.returncode:
            self.skipTest("creating a directory symlink needs Developer Mode or elevation")
        gone.rmdir()
        self.ops.prs = success([pr(state="MERGED")])
        self.assertTrue(finish.cleanup(self.worker, ops=self.ops)["cleaned"])
        self.assertTrue(os.path.lexists(self.worktree / "cache"))

    def test_cleanup_uncertain_agent_exit_and_close_failure_are_refusals(self):
        self.ops.prs = success([pr(state="MERGED")])
        for response in (failure("herdr unavailable", "connection_error"), TimeoutError("agent lookup timed out")):
            with self.subTest(response=response):
                self.ops.calls.clear()
                self.ops.agent = response
                result = finish.cleanup(self.worker, ops=self.ops)
                self.assertFalse(result["cleaned"])
                self.assertEqual(len(self.ops.calls), 2)
        self.ops.agent = failure("No agent occupies the pane", "agent_not_found")
        self.ops.close = failure("workspace close refused", "close_refused")
        self.ops.calls.clear()
        self.assertEqual(finish.cleanup(self.worker, ops=self.ops), {"cleaned": False, "reason": "workspace close refused"})
        self.assertEqual(len(self.ops.calls), 4)

    def test_cleanup_checks_recorded_pr_instead_of_an_older_merged_pr(self):
        self.worker["pr"] = 42
        self.ops.prs = success([pr(state="MERGED", number=41), pr(number=42)])
        self.assertFalse(finish.cleanup(self.worker, ops=self.ops)["cleaned"])
        self.assertEqual(len(self.ops.calls), 1)

    def alive(self, status):
        return success({"result": {"agent": {"agent_status": status}}})

    def test_cleanup_closes_an_idle_finished_worker_with_a_clean_worktree(self):
        # Drew, 2026-10-13: cleanup may close a finished worker's window itself.
        self.ops.prs = success([pr(state="MERGED")])
        for state in ("done", "awaiting_merge", "ended_without_proof", "quota_wait"):
            for status in ("idle", "done"):
                with self.subTest(state=state, status=status):
                    self.worker["state"] = state
                    self.ops.agent = self.alive(status)
                    self.ops.calls.clear()
                    self.assertTrue(finish.cleanup(self.worker, ops=self.ops)["cleaned"])
                    self.assertEqual([(call[0], call[1][:2]) for call in self.ops.calls[1:]], [
                        ("herdr", ("agent", "get")),
                        ("herdr", ("agent", "get")),  # still idle just before the close
                        ("herdr", ("workspace", "get")),
                        ("herdr", ("workspace", "close")),
                    ])

    def test_cleanup_abandon_closes_a_failed_starts_idle_session(self):
        # example-repo #2422: the session a failed start left open could not be closed by any command.
        self.worker.update(state="start_failed", abandoned=True)
        self.ops.prs = AssertionError("abandoned worker must not query GitHub")
        for status, cleaned in (("idle", True), ("working", False)):
            with self.subTest(status=status):
                self.ops.agent = self.alive(status)
                self.assertEqual(finish.cleanup(self.worker, ops=self.ops)["cleaned"], cleaned)
        self.ops.agent = self.alive("idle")
        self.ops.git_status = adapters.CommandResult(True, 0, " M notes.md\n", "")
        self.assertTrue(finish.cleanup(self.worker, ops=self.ops)["cleaned"])
        # Not abandoned: a failed start has no PR, so a merged PR never closes its session.
        self.ops.git_status = success()
        self.worker.update(abandoned=False, pr=12, merged_pr_named=True)
        self.ops.pr_view = success(pr(state="MERGED", number=12))
        self.assertIn("abandons", finish.cleanup(self.worker, ops=self.ops)["reason"])
        self.assertNotIn("start_failed", finish.MERGE_MARKABLE_STATES)

    def test_cleanup_refuses_an_agent_that_starts_working_during_the_checks(self):
        # Codex review, 2026-10-20: a failed start's delayed entry can arrive while the worktree is
        # checked; closing on the earlier idle reading would end a working session.
        self.worker.update(state="start_failed", abandoned=True)
        readings = [self.alive("idle"), self.alive("working")]
        herdr = self.ops.herdr

        def changing(*args, **kwargs):
            if args[:2] == ("agent", "get"):
                self.ops.agent = readings.pop(0)
            return herdr(*args, **kwargs)

        self.ops.herdr = changing
        result = finish.cleanup(self.worker, ops=self.ops)
        self.assertFalse(result["cleaned"])
        self.assertIn("became working", result["reason"])
        self.assertFalse([c for c in self.ops.calls if c[1][:2] in {("workspace", "close"), ("worktree", "remove")}])

    def test_cleanup_never_closes_a_busy_or_unfinished_worker(self):
        self.ops.prs = success([pr(state="MERGED")])
        cases = (
            ("done", "working", success(), "agent is working"),
            ("done", "blocked", success(), "agent is blocked"),
            ("done", None, success(), "unknown state"),
            ("running", "idle", success(), "still alive"),
            ("lost", "idle", success(), "still alive"),
        )
        for state, status, git_status, reason in cases:
            with self.subTest(state=state, status=status, reason=reason):
                self.worker["state"] = state
                self.ops.agent = self.alive(status)
                self.ops.git_status = git_status
                self.ops.calls.clear()
                result = finish.cleanup(self.worker, ops=self.ops)
                self.assertFalse(result["cleaned"])
                self.assertIn(reason, result["reason"])
                self.assertFalse([c for c in self.ops.calls
                                  if c[1][:2] in {("workspace", "close"), ("worktree", "remove")}])
        self.ops.git_status = success()
        self.worker.update(state="done", workspace_id=None)
        self.ops.agent = self.alive("idle")
        self.assertIn("no workspace", finish.cleanup(self.worker, ops=self.ops)["reason"])

    def test_cleanup_with_a_named_merged_pr_skips_the_branch_lookup(self):
        self.worker.update(state="ended_without_proof", pr=309, merged_pr_named=True)
        self.ops.prs = AssertionError("a named PR replaces the branch lookup")
        self.assertTrue(finish.cleanup(self.worker, ops=self.ops)["cleaned"])
        self.assertEqual(self.ops.calls[0][1][:3], ("pr", "view", "309"))
        for reply, reason in ((success(pr(state="OPEN", number=309)), "not merged"),
                              (success(pr(state="MERGED", number=310)), "invalid PR data"),
                              (failure("HTTP 503"), "HTTP 503")):
            with self.subTest(reason=reason):
                self.ops.pr_view = reply
                self.ops.calls.clear()
                result = finish.cleanup(self.worker, ops=self.ops)
                self.assertFalse(result["cleaned"])
                self.assertIn(reason, result["reason"])
                self.assertEqual(len(self.ops.calls), 1)

    def test_cleanup_failed_pr_lookup_does_not_touch_workspace(self):
        self.ops.prs = failure("HTTP 503")
        result = finish.cleanup(self.worker, ops=self.ops)
        self.assertFalse(result["cleaned"])
        self.assertIn("HTTP 503", result["reason"])
        self.assertEqual(len(self.ops.calls), 1)


class FollowupReasonsTest(unittest.TestCase):
    def setUp(self):
        self.worker = {"worker_id": "repo#7", "issue": 7, "pr": 42, "state": "done",
                       "repo_path": "/repo", "last_change": NOW, "final_message": "Delivered."}
        self.doc = {"actions": {}}
        self.ops = FakeOps()
        self.ops.pr_view = success({"state": "MERGED", "body": "## Decisions and open uncertainty\nNone.\n",
                                    "closingIssuesReferences": [{"number": 7}]})

    def reasons(self):
        before = copy.deepcopy((self.worker, self.doc))
        result = finish.followup_reasons(self.worker, self.doc, self.ops)
        self.assertEqual((self.worker, self.doc), before)
        return result

    def test_closeout_clear_merged_pr_uses_real_gh_fields(self):
        self.assertEqual(self.reasons(), [])
        self.assertEqual(self.ops.calls, [
            ("gh", ("pr", "view", "42", "--json", "state,body,closingIssuesReferences,mergedAt,headRefOid"),
             {"cwd": "/repo", "timeout": finish.COMMAND_TIMEOUT}),
        ])

    def test_closeout_skips_no_pr_and_unmerged_pr(self):
        for state in ("OPEN", "CLOSED", None):
            with self.subTest(state=state):
                self.ops.calls.clear()
                self.worker["pr"] = 42 if state else None
                self.ops.pr_view.data["state"] = state
                self.assertIsNone(self.reasons())
                self.assertEqual(len(self.ops.calls), 1 if state else 0)

    def test_closeout_ignores_open_issue_pr_body_notes_and_final_message_words(self):
        # Bundle child PRs do not close their issue until the bundle lands on main; PR notes and
        # final-message wording no longer hold clean, merged tabs open.
        self.ops.pr_view.data["closingIssuesReferences"] = [{"number": 70}]
        self.ops.issue_view = success({"state": "OPEN"})
        self.ops.pr_view.data["body"] = (
            "## Summary\nPLAN-GAP: more work is needed.\n"
            "## Decisions and open uncertainty\nTODO: follow-up remaining.\n")
        self.worker["final_message"] = "Merged; remaining follow-up TODO."
        self.assertEqual(self.reasons(), [])

    def test_closeout_holds_dirty_or_unpushed_worktree(self):
        tree = tempfile.TemporaryDirectory(dir=os.path.realpath(tempfile.gettempdir()))
        self.addCleanup(tree.cleanup)
        self.worker["worktree_path"] = tree.name
        self.ops.pr_view.data["headRefOid"] = "abc123"

        def mock_git(status_out="", head_out="abc123\n", ahead_res=None):
            def git(*args, **kwargs):
                if args == ("status", "--porcelain"):
                    return adapters.CommandResult(True, 0, status_out, "")
                if args == ("rev-parse", "HEAD"):
                    return adapters.CommandResult(True, 0, head_out, "")
                if args == ("rev-list", "--count", "@{u}..HEAD"):
                    return ahead_res if ahead_res is not None else adapters.CommandResult(True, 0, "0\n", "")
                raise AssertionError(f"unexpected git: {args}")
            self.ops.git = git

        # Clean & HEAD matches merged PR headRefOid (even with upstream gone): closes immediately.
        mock_git(status_out="", head_out="abc123\n", ahead_res=failure("no upstream"))
        self.assertEqual(self.reasons(), [])

        # Dirty worktree holds open.
        mock_git(status_out=" M src/app.ts\n", head_out="abc123\n")
        self.assertEqual(self.reasons(), ["worktree has uncommitted changes"])

        # Unpushed local commit (HEAD differs from merged PR tip and upstream is ahead or gone) holds open.
        mock_git(status_out="", head_out="def456\n", ahead_res=adapters.CommandResult(True, 0, "1\n", ""))
        self.assertEqual(self.reasons(), ["worktree has unpushed commits"])
        mock_git(status_out="", head_out="def456\n", ahead_res=failure("no upstream"))
        self.assertEqual(self.reasons(), ["worktree has unpushed commits"])

    def test_closeout_only_a_relay_after_done_or_a_typed_turn_is_a_signal(self):
        for kind, worker_id, when, expected in (
                ("relay", "repo#7", NOW - 1, []), ("relay", "repo#7", NOW, []),
                ("relay", "repo#8", NOW + 1, []), ("nudge", "repo#7", NOW + 1, []),
                ("relay", "repo#7", NOW + 1, ["more was asked of it after it finished"])):
            with self.subTest(kind=kind, worker_id=worker_id, when=when):
                self.doc["actions"] = {"a": {"kind": kind, "worker_id": worker_id, "created_at": when}}
                self.assertEqual(self.reasons(), expected)
        self.doc["actions"] = {}
        self.worker["typed_turn"] = {"at": NOW + 1}
        self.assertEqual(self.reasons(), ["more was asked of it after it finished"])

    def test_closeout_merge_housekeeping_after_finishing_is_not_follow_up(self):
        # Drew's own turns into the fixer workers (2026-11-19), typo included.
        for text in ("Okay, mark ready and auto merge.", "ok, mark ready adn auto merge",
                     "So I'm confused. Did it merge or did it not?", "Update the branch from main, then auto-merge #3003",
                     "mark it ready for review and auto merge"):
            with self.subTest(typed=text):
                self.worker.update(typed_turn=True, typed_prompts=[text])
                self.assertEqual(self.reasons(), [])
            with self.subTest(relayed=text):
                self.worker.pop("typed_turn"), self.worker.pop("typed_prompts")
                self.doc["actions"] = {"a": {"kind": "relay", "worker_id": "repo#7", "created_at": NOW + 1,
                                             "text": text}}
                self.assertEqual(self.reasons(), [])
                self.doc["actions"] = {}

    def test_closeout_a_real_request_after_finishing_still_holds_it_open(self):
        for text in ("Mark ready, but first fix the typo in the heading", "also add a test, then auto merge",
                     "Just to check, you just filed the issue for 3005, and so we can deal with that later. But "
                     "the rest of it, let's mark it ready and auto-merge.", "add the missing check",
                     "Looks wrong to me", "Please review it then merge", "update it then merge"):
            with self.subTest(text=text):
                self.worker.update(typed_turn=True, typed_prompts=["ok, mark ready and auto merge", text])
                self.assertEqual(self.reasons(), ["more was asked of it after it finished"])
        # A typed turn recorded before its text was kept is unknown, so it holds.
        self.worker.pop("typed_prompts")
        self.assertEqual(self.reasons(), ["more was asked of it after it finished"])

    def test_closeout_a_request_relayed_after_the_pr_merged_holds_it_even_after_it_settles_again(self):
        merged = datetime.fromtimestamp(NOW - 50, timezone.utc).isoformat().replace("+00:00", "Z")
        self.ops.pr_view.data["mergedAt"] = merged
        for text, expected in (("fix the heading", ["more was asked of it after it finished"]),
                               ("ok, auto merge", [])):
            with self.subTest(text=text):
                # Relayed after the merge, before the worker settled again at NOW.
                self.doc["actions"] = {"a": {"kind": "relay", "worker_id": "repo#7", "created_at": NOW - 10,
                                             "text": text}}
                self.assertEqual(self.reasons(), expected)
        # A relay before the PR merged was part of the work the PR delivered.
        self.doc["actions"]["a"].update(created_at=NOW - 60, text="fix the heading")
        self.assertEqual(self.reasons(), [])

    def test_closeout_ended_worker_without_a_recorded_pr_uses_its_branchs_latest_pr(self):
        self.worker.update(state="ended_without_proof", pr=None, branch="issue-7")
        self.ops.prs = success([pr(number=41, state="CLOSED", age=300), pr(number=42, state="MERGED")])
        self.assertEqual(self.reasons(), [])
        self.assertEqual(self.ops.calls[1][1][:3], ("pr", "view", "42"))
        self.ops.prs = success([])
        self.assertIsNone(self.reasons())
        self.ops.prs = failure("HTTP 503")
        self.assertEqual(self.reasons(), ["could not check: HTTP 503"])

    def test_closeout_lookup_failures_and_unreadable_data_leave_it_open(self):
        original = copy.deepcopy(self.ops.pr_view)
        for target, reply, reason in (
                ("pr_view", failure("HTTP 503"), "HTTP 503"),
                ("pr_view", TimeoutError("slow"), "slow"),
                ("pr_view", success({"state": "unknown"}), "invalid PR data")):
            with self.subTest(target=target, reply=reply):
                self.ops.pr_view = copy.deepcopy(original)
                setattr(self.ops, target, reply)
                self.assertEqual(self.reasons(), [f"could not check: {reason}"])

    def test_closeout_collects_every_signal_once(self):
        tree = tempfile.TemporaryDirectory(dir=os.path.realpath(tempfile.gettempdir()))
        self.addCleanup(tree.cleanup)
        self.worker["worktree_path"] = tree.name
        self.ops.pr_view.data["headRefOid"] = "abc123"
        def dirty_unpushed(*args, **kwargs):
            if args == ("status", "--porcelain"):
                return adapters.CommandResult(True, 0, " M dirty.py\n", "")
            if args == ("rev-parse", "HEAD"):
                return adapters.CommandResult(True, 0, "def456\n", "")
            return adapters.CommandResult(True, 0, "2\n", "")
        self.ops.git = dirty_unpushed
        self.worker.update(typed_turn={"at": NOW + 1})
        self.doc["actions"] = {"a": {"kind": "relay", "worker_id": "repo#7", "created_at": NOW + 1}}
        self.assertEqual(self.reasons(), ["worktree has uncommitted changes",
                                         "worktree has unpushed commits",
                                         "more was asked of it after it finished"])


if __name__ == "__main__":
    unittest.main()
