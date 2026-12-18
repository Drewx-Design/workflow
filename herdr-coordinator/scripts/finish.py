"""Verify worker completion and close eligible sessions, retaining their worktrees."""

from __future__ import annotations

import html
import os
import re
import shutil
from datetime import datetime
from pathlib import Path


COMMAND_TIMEOUT = 60
NO_CI_GRACE = 600
CHECKS_OVERDUE = 3600
PR_FIELDS = "number,state,url,createdAt,mergedAt,isDraft,headRefOid"
# Cleanup may close an idle finished worker's workspace, which ends its agent.
# Worktrees, including dirty ones, are marked done and left for the nightly sweep,
# which salvages any unmerged work to a branch before it removes the tree.
# A start_failed worker's session can outlive the failed entry, idle for days (example-repo #2422,
# 2026-10-15): --abandon may close it under the same idle-worker rule.
# Only an abandoned one: it has no PR to merge.
CLOSABLE_STATES = frozenset({"done", "awaiting_merge", "ended_without_proof", "quota_wait", "start_failed"})
# A lost worker's agent is gone (a reboot or herdr restart), so --merged-pr may clean it; if herdr
# brought its agent back, _close_refusal still refuses to close it.
MERGE_MARKABLE_STATES = (CLOSABLE_STATES - {"start_failed"}) | {"lost"}
IDLE_AGENT_STATUSES = frozenset({"idle", "done"})
_QUOTED_ARTIFACT = re.compile(r"[`\"']([^`\"'\r\n]+\.(?:md|html))[`\"']", re.IGNORECASE)
_BARE_ARTIFACT = re.compile(
    r"(?<![\w.:/\\])(?:[A-Za-z]:[/\\]|[/\\]{1,2}|\.{1,2}[/\\])?"
    r"[\w.-]+(?:[/\\][\w .-]+?)*\.(?:md|html)(?!\.[\w])"
    r"(?=$|[\s`'\")\],.;:!?])", re.IGNORECASE,
)


def _decision(state, detail, *, pr=None, no_ci=False, overdue=False, final_message=None, handoff_note=None):
    decision = {
        "state": state,
        "pr": pr["number"] if pr else None,
        "url": pr.get("url") if pr else None,
        "no_ci": no_ci,
        "overdue": overdue,
        "detail": detail,
        "final_message": final_message,
    }
    if handoff_note is not None:
        decision["handoff_note"] = handoff_note
    return decision


def _last_assistant_text(records):
    for record in reversed(records):
        if (
            record.get("type") != "assistant"
            or record.get("isSidechain", False) is not False
            or record.get("isApiErrorMessage")
        ):
            continue
        message = record.get("message") or {}
        if message.get("role") != "assistant":
            continue
        content = message.get("content")
        if isinstance(content, str):
            return content
        texts = [
            block["text"] for block in content or []
            if isinstance(block, dict) and block.get("type") == "text"
            and isinstance(block.get("text"), str)
        ]
        if texts:
            return "\n".join(texts)
    return None


def _artifact(text, worktree_path, *, ops, worker, records, accept=None):
    """The first file the final text names that this worker added or changed in its worktree.

    A final message often mentions existing repo files (AGENTS.md, a source file it read);
    naming one is no proof the run produced it. `accept`, when given, must also pass for the file.
    """
    if not text or not worktree_path:
        return None
    paths = [match.group(1) for match in _QUOTED_ARTIFACT.finditer(text)]
    paths.extend(match.group(0) for match in _BARE_ARTIFACT.finditer(_QUOTED_ARTIFACT.sub(" ", text)))
    try:
        root = Path(worktree_path).resolve()
        for name in paths:
            candidate = (root / name).resolve()
            if (candidate.is_relative_to(root) and candidate.is_file()
                    and (accept is None or accept(candidate))
                    and (_written_in_transcript(candidate, root, records)
                         or _changed_by_worker(candidate, worker, ops))):
                return candidate
    except (OSError, ValueError):
        return None
    return None


def _changed_by_worker(artifact, worker, ops):
    """True when git shows the artifact added or changed in the worktree since origin/main."""
    worktree = worker.get("worktree_path")
    if not worktree:
        return False
    try:
        relative = Path(artifact).resolve().relative_to(Path(worktree).resolve()).as_posix()
        status = ops.git("status", "--porcelain", "--", relative, cwd=worktree, timeout=COMMAND_TIMEOUT)
        # Three dots: only what this branch changed since it forked, so a moving main proves nothing.
        diff = ops.git("diff", "--name-only", "origin/main...HEAD", "--", relative,
                       cwd=worktree, timeout=COMMAND_TIMEOUT)
    except (OSError, TimeoutError, ValueError):
        return False
    if not (status.ok and diff.ok):
        return False  # an unreadable answer never proves the artifact changed
    return bool(status.stdout.strip()) or bool(diff.stdout.strip())


_FILE_TOOLS = {"Write": "file_path", "Edit": "file_path", "MultiEdit": "file_path", "NotebookEdit": "notebook_path"}


def _written_in_transcript(artifact, root, records):
    """True when this run's transcript shows a file tool writing the artifact successfully.

    Git history cannot show authorship once the worker's commit is merged and fetched (status
    and the three-dot diff are then empty), and a diff from the branch's creation also counts
    upstream changes a rebase brought in. The transcript is bound to this run.
    """
    writes = set()
    for record in records:
        if record.get("type") not in {"assistant", "user"}:
            continue  # only assistant and user records carry tool blocks
        content = (record.get("message") or {}).get("content")
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use" and block.get("name") in _FILE_TOOLS:
                tool_input = block.get("input")
                named = tool_input.get(_FILE_TOOLS[block["name"]]) if isinstance(tool_input, dict) else None
                tool_id = block.get("id")
                if isinstance(named, str) and named and isinstance(tool_id, str) and tool_id:
                    try:
                        if (root / named).resolve() == artifact:
                            writes.add(tool_id)  # a missing id must never pair with a missing tool_use_id
                    except (OSError, ValueError):
                        continue
            elif (block.get("type") == "tool_result" and block.get("tool_use_id") in writes
                    and block.get("is_error") is not True):
                return True
    return False


# YAML starts a comment only after whitespace; "ce-brainstorm#draft" is a different value.
_CONTRACT_LINE = re.compile(r"^artifact_contract:\s*['\"]?ce-unified-plan/v1['\"]?(?:\s+#.*)?\s*$", re.MULTILINE)
_SOURCE_LINE = re.compile(r"^product_contract_source:\s*['\"]?ce-brainstorm['\"]?(?:\s+#.*)?\s*$", re.MULTILINE)
# HTML plans show the metadata in a visible header; the value must follow its own label.
_HTML_CONTRACT = re.compile(r"artifact[_ ]contract\W{0,20}ce-unified-plan/v1\b", re.IGNORECASE)
_HTML_SOURCE = re.compile(r"(?:product[_ ])?contract[_ ]source\W{0,20}ce-brainstorm\b", re.IGNORECASE)
_PLAN_READ_LIMIT = 4 * 1024 * 1024  # an HTML plan may inline a large stylesheet before its header


def _has_plan_metadata(path, *, require_brainstorm_source=False):
    """Read the unified plan contract from frontmatter or visible HTML metadata."""
    if path.parent.name.lower() != "plans":
        return False
    try:
        with path.open(encoding="utf-8", errors="replace") as handle:
            text = handle.read(_PLAN_READ_LIMIT)
    except OSError:
        return False
    if path.suffix.lower() == ".md":
        lines = text.lstrip("﻿").splitlines()
        if not lines or lines[0].strip() != "---":
            return False
        end = next((index for index, line in enumerate(lines[1:], 1) if line.strip() == "---"), None)
        if end is None:
            return False
        text = "\n".join(lines[1:end])
        return bool(_CONTRACT_LINE.search(text)
                    and (not require_brainstorm_source or _SOURCE_LINE.search(text)))
    # The HTML rendering shows this metadata as visible text rather than frontmatter.
    visible = re.sub(r"\s+", " ", html.unescape(re.sub(r"<style\b.*?</style>|<script\b.*?</script>|<[^>]+>", " ",
                                                       text, flags=re.IGNORECASE | re.DOTALL)))
    return bool(_HTML_CONTRACT.search(visible)
                and (not require_brainstorm_source or _HTML_SOURCE.search(visible)))


def _is_brainstorm_plan(path):
    """A requirements plan under a plans directory, with the ce-brainstorm source contract."""
    return _has_plan_metadata(path, require_brainstorm_source=True)


def _is_unified_plan(path):
    """A unified plan under a plans directory, regardless of its product contract source."""
    return _has_plan_metadata(path)


LATER_STAGES = frozenset({"ce-plan", "ce-work", "ce-debug", "lfg"})
_COMMAND_NAME = re.compile(r"<command-name>\s*/?([^<\s]+)\s*</command-name>")


def _stage_name(name):
    return name.strip().lstrip("/").rsplit(":", 1)[-1] if isinstance(name, str) else None


def later_stage(records, *, exclude=()):
    """The first build stage (ce-plan, ce-work, ce-debug, lfg) this transcript started, or None.

    Exclude a plan worker's own entry stage. A brainstorm or strategy worker may carry on into
    planning and building in the same session; its requirements document then no longer proves the
    run finished. A Skill call counts once its
    result arrives without an error, so a denied call does not move the run on.
    """
    stages = LATER_STAGES.difference(exclude)
    calls = {}
    for record in records:
        if record.get("type") not in {"assistant", "user"} or record.get("isSidechain", False) is not False:
            continue
        content = (record.get("message") or {}).get("content")
        if record["type"] == "user":
            texts = [content] if isinstance(content, str) else [
                block.get("text") for block in content or []
                if isinstance(block, dict) and block.get("type") == "text"]
            for text in texts:
                # Only a slash-command record; a loaded skill body may quote command tags.
                if not isinstance(text, str) or not text.lstrip().startswith(("<command-message>", "<command-name>")):
                    continue
                match = _COMMAND_NAME.search(text)
                if match and _stage_name(match.group(1)) in stages:
                    return _stage_name(match.group(1))
            for block in content if isinstance(content, list) else []:
                if (isinstance(block, dict) and block.get("type") == "tool_result"
                        and block.get("tool_use_id") in calls and block.get("is_error") is not True):
                    return calls[block["tool_use_id"]]
            continue
        for block in content if isinstance(content, list) else []:
            if (isinstance(block, dict) and block.get("type") == "tool_use" and block.get("name") == "Skill"
                    and isinstance(block.get("input"), dict) and isinstance(block.get("id"), str) and block["id"]
                    and _stage_name(block["input"].get("skill")) in stages):
                calls[block["id"]] = _stage_name(block["input"]["skill"])
    return None


def _status_paths(output):
    """Every path in `git status --porcelain -z`: "XY path" entries, untracked ones included.

    A rename or copy entry is followed by a field holding its source path.
    """
    paths, fields = set(), iter(output.split("\0"))
    for entry in fields:
        if not entry.strip():
            continue
        paths.add(entry[3:])
        if "R" in entry[:2] or "C" in entry[:2]:
            paths.add(next(fields, ""))
    return paths - {""}


def _diff_paths(output):
    """Every path in `git diff --name-only -z`."""
    return {entry for entry in output.split("\0") if entry.strip()}


def _changed_beyond(artifact, worker, ops):
    """True when the branch or its tracked files changed anything but the artifact, or git cannot say.

    A brainstorm, strategy or plan run writes its document; code changes mean it went on to build,
    however that started.
    """
    worktree = worker.get("worktree_path")
    try:
        relative = Path(artifact).resolve().relative_to(Path(worktree).resolve()).as_posix()
        status = ops.git("status", "--porcelain", "-z", cwd=worktree, timeout=COMMAND_TIMEOUT)
        diff = ops.git("diff", "--name-only", "-z", "origin/main...HEAD", cwd=worktree, timeout=COMMAND_TIMEOUT)
    except (OSError, TimeoutError, ValueError, TypeError):
        return True
    if not (status.ok and diff.ok):
        return True  # unreadable: never let it prove the run stopped at its document
    changed = {os.path.normcase(path.rstrip("\r\n")) for path in _status_paths(status.stdout) | _diff_paths(diff.stdout)}
    return bool(changed - {os.path.normcase(relative)})


def _reason(result):
    return result.error_message or result.stderr.strip() or result.error_code or "command failed"


def _branch_prs(worker, ops):
    if not worker.get("branch") or not worker.get("repo_path"):
        return None, "worker has no branch or repository path"
    try:
        result = ops.gh(
            "pr", "list", "--head", worker["branch"], "--state", "all",
            "--json", PR_FIELDS, cwd=worker["repo_path"], timeout=COMMAND_TIMEOUT,
        )
    except (OSError, TimeoutError) as exc:
        return None, str(exc)
    if not result.ok:
        return None, _reason(result)
    if not isinstance(result.data, list) or any(
        not isinstance(pr, dict) or type(pr.get("number")) is not int
        or pr["number"] <= 0 or not isinstance(pr.get("state"), str)
        for pr in result.data
    ):
        return None, "gh returned invalid PR data"
    return result.data, ""


def _created_at(pr):
    try:
        created = datetime.fromisoformat(pr["createdAt"].replace("Z", "+00:00"))
        return created.timestamp() if created.tzinfo is not None else None
    except (KeyError, TypeError, AttributeError, ValueError, OverflowError, OSError):
        return None


def _latest(prs):
    return max(prs, key=lambda pr: (_created_at(pr) or float("-inf"), pr["number"]))


def _declared_no_ci(repo, config):
    declared = config.get("no_ci_repos", [])
    if not isinstance(declared, list):
        return False
    target = os.path.normcase(os.path.normpath(repo))
    return any(
        isinstance(path, str) and os.path.isabs(path)
        and os.path.normcase(os.path.normpath(path)) == target
        for path in declared
    )


def _handoff_note(final):
    if not final:
        return None
    lines = final.rstrip().splitlines()
    fence = None
    opening = None
    for index, line in enumerate(lines):
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
        if not marker:
            continue
        delimiter, info = marker.groups()
        if fence is None:
            if delimiter.startswith("~") or "`" not in info:
                fence, opening = delimiter, index
        elif delimiter.startswith(fence) and not info.strip():
            fence = None
            if index == len(lines) - 1 and index == opening + 2:
                command = re.fullmatch(r"/ce-handoff resume ((?:/|[A-Za-z]:[/\\]|\\\\).*\.md)", lines[index - 1])
                return command[1] if command else None
    return None


def verify_done(worker: dict, *, ops, config: dict, now: float, records: list[dict]) -> dict:
    """Return a decision using transcript/artifact evidence and GitHub reads only."""
    final = _last_assistant_text(records)
    if note := _handoff_note(final):
        return _decision("ended_without_proof", "handoff written: run fresh", final_message=final, handoff_note=note)
    if worker.get("adhoc") or worker.get("issue") is None:
        return _decision("ended_without_proof", "adhoc sessions have no done proof", final_message=final)
    command = worker.get("entry_command", "").lstrip("/").rsplit(":", 1)[-1]
    # The watcher records the stage from the whole transcript; these records may be trimmed.
    advanced = worker.get("advanced_stage") or later_stage(
        records, exclude={"ce-plan"} if command == "ce-plan" else (),
    )
    if command in {"ce-brainstorm", "ce-strategy", "ce-plan"} and advanced:
        command = "ce-work"  # the run went on to build, so only a PR proves it finished
    if command == "ce-brainstorm":
        artifact = _artifact(final, worker.get("worktree_path"), ops=ops, worker=worker, records=records,
                             accept=_is_brainstorm_plan)
        if artifact and _changed_beyond(artifact, worker, ops):
            command = "ce-work"  # it changed more than its plan, so it built something: needs a PR
        elif artifact:
            return _decision("done", f"requirements artifact written: {artifact}", final_message=final)
        else:
            return _decision(
                "ended_without_proof",
                "final message names no requirements plan this worker wrote under the plans directory",
                final_message=final,
            )
    if command == "ce-plan":
        artifact = _artifact(final, worker.get("worktree_path"), ops=ops, worker=worker, records=records,
                             accept=_is_unified_plan)
        if artifact and _changed_beyond(artifact, worker, ops):
            command = "ce-work"
        elif artifact:
            return _decision("done", f"plan artifact written: {artifact}", final_message=final)
        else:
            return _decision(
                "ended_without_proof",
                "final message names no plan this worker wrote under the plans directory",
                final_message=final,
            )
    if command == "ce-strategy":
        # A strategy run ends with a document such as STRATEGY.md, and sometimes a PR instead.
        # STRATEGY.md often already exists; only an artifact this worker added or changed proves the run.
        artifact = _artifact(final, worker.get("worktree_path"), ops=ops, worker=worker, records=records)
        if artifact and _changed_beyond(artifact, worker, ops):
            artifact = None  # it changed more than its document, so only a PR proves the run
        if artifact:
            return _decision("done", f"strategy artifact written: {artifact}", final_message=final)
    if command not in {"ce-work", "ce-debug", "lfg", "ce-strategy"}:
        return _decision("ended_without_proof", "unsupported entry command", final_message=final)

    prs, reason = _branch_prs(worker, ops)
    if prs is None:
        return _decision("awaiting_checks", f"PR lookup failed: {reason}")
    if (fresh_from_pr := worker.get("fresh_from_pr")) is not None:
        prs = [pr for pr in prs if not (
            pr["state"].upper() in {"OPEN", "MERGED"}
            and pr["number"] == fresh_from_pr["number"]
            and pr.get("headRefOid") == fresh_from_pr["head_sha"]
        )]
        if not prs:
            return _decision(
                "ended_without_proof", "no new PR or PR update since the fresh session",
                final_message=final,
            )
    if worker.get("reopened_at") is not None:
        prs = [pr for pr in prs if (created := _created_at(pr)) is not None
               and created >= worker["reopened_at"]]
        if not prs:
            return _decision(
                "ended_without_proof", "no new PR was opened since the follow-up",
                final_message=final,
            )
    open_prs = [pr for pr in prs if pr["state"].upper() == "OPEN"]
    if not open_prs:
        merged_prs = [pr for pr in prs if pr["state"].upper() == "MERGED"]
        if merged_prs:
            return _decision("done", "PR on the worker branch is merged", pr=_latest(merged_prs))
        return _decision("ended_without_proof", "no open PR on the worker branch", final_message=final)
    pr = _latest(open_prs)
    created = _created_at(pr)
    age = now - created if created is not None else None
    overdue = age is not None and age >= CHECKS_OVERDUE
    is_draft = pr.get("isDraft") is True
    if is_draft and (age is None or age < NO_CI_GRACE):
        return _decision("awaiting_checks", "draft PR is awaiting the CI grace period", pr=pr)
    try:
        result = ops.gh(
            "pr", "checks", str(pr["number"]), "--json", "name,state,bucket",
            cwd=worker["repo_path"], timeout=COMMAND_TIMEOUT,
        )
    except (OSError, TimeoutError) as exc:
        return _decision("awaiting_checks", f"check lookup failed: {exc}", pr=pr, overdue=overdue)
    no_checks = (
        not result.ok and result.returncode not in (None, 0)
        and re.search(r"\bno checks (?:were )?reported\b", result.stderr, re.IGNORECASE) is not None
    )
    # Only drafts use check data from a non-zero exit (a failing draft guard is expected).
    if is_draft and result.returncode not in (None, 0) and isinstance(result.data, list):
        checks = result.data
    elif not result.ok and not no_checks:
        return _decision("awaiting_checks", f"check lookup failed: {_reason(result)}", pr=pr, overdue=overdue)
    else:
        checks = [] if no_checks else result.data
    if not isinstance(checks, list) or any(
        not isinstance(check, dict)
        or check.get("bucket") not in {"pass", "fail", "pending", "skipping", "cancel"}
        for check in checks
    ):
        return _decision("awaiting_checks", "check lookup returned invalid data", pr=pr, overdue=overdue)
    if not checks and not is_draft:
        if _declared_no_ci(worker["repo_path"], config) and age is not None and age >= NO_CI_GRACE:
            return _decision("done", "no CI: declared repository reports no checks after the grace period", pr=pr, no_ci=True)
        return _decision("awaiting_checks", "no checks reported; awaiting CI evidence", pr=pr, overdue=overdue)
    draft_guard = config.get("draft_guard_check") if is_draft else None
    failed = [check for check in checks if check["bucket"] in {"fail", "cancel"}
              and (not draft_guard or check.get("name") != draft_guard)]
    if failed:
        names = ", ".join(f"{check.get('name') or 'unnamed check'} ({check['bucket']})" for check in failed)
        return _decision("ended_without_proof", f"checks failed: {names}", pr=pr, final_message=final)
    if any(check["bucket"] == "pending" for check in checks):
        return _decision("awaiting_checks", "checks pending", pr=pr)
    if is_draft:
        return _decision("done", "draft PR has no blocking checks after the grace period", pr=pr)
    if all(check["bucket"] == "pass" for check in checks):
        return _decision("done", "all PR checks passing", pr=pr)
    return _decision("ended_without_proof", "checks were skipped; not all checks passed", pr=pr, final_message=final)


def _missing(result, resource):
    """Only an explicit absence error proves an agent/workspace is gone."""
    if result.ok or result.returncode is None:
        return False
    code = (result.error_code or "").lower().replace("-", "_")
    if code in {f"{resource}_not_found", f"no_{resource}"}:
        return True
    if resource == "agent" and code in {"no_agent_in_pane", "agent_exited"}:
        return True
    reason = _reason(result).lower()
    return re.search(
        rf"\b{resource}\b[^\r\n]*\b(?:not found|does not exist|has exited)\b"
        rf"|\bno {resource}(?: is| was)? (?:found|in|occupies|occupying|running)\b", reason,
    ) is not None


def merged_pr_applies(worker):
    """Drew's named PR covers the settle it was named for, not a later reopen and finish."""
    return bool(worker.get("merged_pr_named")) and worker.get("merged_pr_token") == worker.get("state_token")


def named_pr_merged(worker, number, ops):
    """(True, "") when GitHub shows PR `number` merged in the worker's repository."""
    if worker.get("adhoc"):
        return False, "adhoc workers have no merged PR proof; use cleanup --abandon"
    if type(number) is not int or number <= 0 or not worker.get("repo_path"):
        return False, "no valid PR number or repository for the named PR"
    try:
        result = ops.gh("pr", "view", str(number), "--json", PR_FIELDS,
                        cwd=worker["repo_path"], timeout=COMMAND_TIMEOUT)
    except (OSError, TimeoutError) as exc:
        return False, f"PR lookup failed: {exc}"
    if not result.ok:
        return False, f"PR lookup failed: {_reason(result)}"
    data = result.data
    if not isinstance(data, dict) or data.get("number") != number or not isinstance(data.get("state"), str):
        return False, "gh returned invalid PR data"
    if data["state"].upper() != "MERGED":
        return False, f"PR #{number} is not merged"
    return True, ""


_FOLLOWUP_WORDS = re.compile(r"\b(?:follow[\s-]?up|unresolved|not\s+yet|remaining|still\s+need|todo|plan-gap)\b",
                             re.IGNORECASE)


def _worktree_reasons(worker, pr, ops) -> list[str]:
    """Hold a merged worker open only if its worktree still has uncommitted or unpushed work."""
    tree = worker.get("worktree_path")
    if not tree or not os.path.isdir(tree):
        return []
    try:
        status = ops.git("status", "--porcelain", cwd=tree, timeout=COMMAND_TIMEOUT)
    except (OSError, TimeoutError) as exc:
        return [f"could not check: {exc}"]
    if not status.ok:
        return [f"could not check: {_reason(status)}"]
    reasons = []
    if (status.stdout or "").strip():
        reasons.append("worktree has uncommitted changes")
    head_oid = pr.get("headRefOid") if isinstance(pr, dict) else None
    try:
        head = ops.git("rev-parse", "HEAD", cwd=tree, timeout=COMMAND_TIMEOUT)
    except (OSError, TimeoutError) as exc:
        return [*reasons, f"could not check: {exc}"]
    if not head.ok:
        return [*reasons, f"could not check: {_reason(head)}"]
    local_sha = (head.stdout or "").strip()
    if isinstance(head_oid, str) and head_oid and local_sha == head_oid:
        return reasons
    try:
        ahead = ops.git("rev-list", "--count", "@{u}..HEAD", cwd=tree, timeout=COMMAND_TIMEOUT)
    except (OSError, TimeoutError) as exc:
        return [*reasons, f"could not check: {exc}"]
    if ahead.ok:
        count_text = (ahead.stdout or "").strip()
        if count_text.isdigit() and int(count_text) > 0:
            reasons.append("worktree has unpushed commits")
    elif isinstance(head_oid, str) and head_oid:
        reasons.append("worktree has unpushed commits")
    return reasons


def followup_reasons(worker, doc, ops, checked=None) -> list[str] | None:
    """Check a merged issue or ad-hoc worker before auto-closeout.

    Once a PR is merged (into main or a lane bundle), close immediately when the worktree is clean
    and pushed and nothing new was asked after merge. PR body notes, final-message follow-up words,
    and still-open issues (e.g. bundle child PRs) do not hold the tab open.
    """
    number = worker.get("pr")
    if number is None and worker.get("state") == "ended_without_proof":
        # A worker that ended without proof may have no recorded PR; its branch's latest PR is its own,
        # as bare cleanup reads it.
        prs, reason = _branch_prs(worker, ops)
        if prs is None:
            return [f"could not check: {reason}"]
        number = _latest(prs)["number"] if prs else None
    if checked is not None:
        checked["pr"] = number
    if number is None:
        return None
    if not worker.get("repo_path"):
        return ["could not check: worker has no repository path"]
    try:
        result = ops.gh("pr", "view", str(number), "--json",
                        "state,body,closingIssuesReferences,mergedAt,headRefOid",
                        cwd=worker["repo_path"], timeout=COMMAND_TIMEOUT)
    except (OSError, TimeoutError) as exc:
        return [f"could not check: {exc}"]
    if not result.ok:
        return [f"could not check: {_reason(result)}"]
    pr = result.data
    if not isinstance(pr, dict) or pr.get("state") not in ("OPEN", "CLOSED", "MERGED"):
        return ["could not check: invalid PR data"]
    if pr["state"] != "MERGED":
        return None

    reasons = _worktree_reasons(worker, pr, ops)
    # A turn typed or relayed after the PR merged asks for more work unless it is only merge
    # housekeeping. A typed turn recorded before its text was kept is unknown, so it holds.
    typed = worker.get("typed_prompts") or []
    merged_at = _created_at({"createdAt": pr.get("mergedAt")})
    since = worker.get("last_change", 0) if merged_at is None else min(worker.get("last_change", 0), merged_at)
    unknown = "typed_turn" in worker and not typed
    if worker.get("adhoc"):
        # An ad-hoc session is talked to all its life, so only prompts after its PR merged count,
        # dated by its transcript, which also holds a prompt typed while it ran (that reopens nothing)
        # and one the watcher has not yet seen.
        since = (merged_at or 0) - CLOCK_MARGIN
        typed = _prompts_since(worker, since)
        if typed is None:
            return [*reasons, "could not check: no readable transcript"]
    relayed = [action.get("text") for action in doc.get("actions", {}).values()
               if action.get("kind") == "relay" and action.get("worker_id") == worker["worker_id"]
               and action.get("created_at", 0) > since]
    if unknown or not all(housekeeping_turn(text) for text in typed + relayed):
        reasons.append("more was asked of it after it finished")
    return reasons


# GitHub's merge time and the local transcript clock may differ; a prompt this close to the merge
# counts as after it.
CLOCK_MARGIN = 120


def _prompts_since(worker, since):
    """Every prompt typed or sent into the session after `since`, from its transcript, including one
    queued while it worked; None when the transcript cannot be read or a prompt has no time."""
    import transcript
    import watch  # watch imports this module

    path = worker.get("transcript_path")
    if not path or not os.path.isfile(path):
        return None
    texts = []
    try:
        records, _ = transcript.read_records(path, transcript.worker_start_offset(worker))
        for record in records:
            found = watch._prompt_texts([record], peers=True)
            if transcript._is_queued_prompt(record):
                found.append(record["attachment"]["prompt"])
            if not found:
                continue
            at = _created_at({"createdAt": record.get("timestamp")})
            if at is None:
                return None
            if at > since:
                texts += found
    except Exception:  # anything unreadable holds the worker open
        return None
    return texts


def _issue_reasons(worker, issue, closing, ops) -> list[str]:
    reasons = []
    if not any(reference["number"] == issue for reference in closing):
        reasons.append(f"PR does not close #{issue}")
    try:
        result = ops.gh("issue", "view", str(issue), "--json", "state",
                        cwd=worker["repo_path"], timeout=COMMAND_TIMEOUT)
        if not result.ok:
            reasons.append(f"could not check: {_reason(result)}")
        elif not isinstance(result.data, dict) or result.data.get("state") not in ("OPEN", "CLOSED"):
            reasons.append("could not check: invalid issue data")
        elif result.data["state"] == "OPEN":
            reasons.append(f"issue #{issue} is still open")
    except (OSError, TimeoutError) as exc:
        reasons.append(f"could not check: {exc}")
    return reasons


# A settled ad-hoc session with no merged PR closes after this long with nothing sent to it. Evidence
# (example-repo registry, 2026-11-30): of 589 times a settled ad-hoc session was taken up again, the
# longest wait was 49 hours; 72 hours also matches the nightly sweep's quiet window.
ADHOC_IDLE_CLOSE_SECONDS = 72 * 3600


def adhoc_closeout(worker, doc, ops, now):
    """Closeout for a settled ad-hoc worker. None leaves it open without a note (its PR is open, it
    has not been idle long enough, or it works in the repository's own checkout); otherwise
    (reasons, pr): no reasons closes it, any reason holds it open."""
    decision = worker.get("drew_decision")
    if decision and decision.get("state_token") == worker.get("state_token"):
        return ["a decision waits on Drew"], None
    tree, repo = worker.get("worktree_path"), worker.get("repo_path")
    if not tree or not repo:
        return None
    tree, repo = (os.path.normcase(os.path.realpath(path)) for path in (tree, repo))
    if os.path.commonpath([tree, repo]) in (tree, repo):
        return None  # the repository's own checkout, or inside it: only Drew's cleanup --abandon closes it
    try:
        result = ops.git("branch", "--show-current", cwd=tree, timeout=COMMAND_TIMEOUT)
    except (OSError, TimeoutError) as exc:
        return [f"could not check: {exc}"], None
    branch = (result.stdout or "").strip() if result.ok else ""
    if not branch:
        return [f"could not check: {_reason(result) if not result.ok else 'no branch checked out'}"], None
    prs, reason = _branch_prs({**worker, "branch": branch}, ops)
    if prs is None:
        return [f"could not check: {reason}"], None
    latest = _latest(prs) if prs else None
    state = latest["state"].upper() if latest else None
    if state == "OPEN":
        return None
    if state == "MERGED":
        reasons = followup_reasons({**worker, "pr": latest["number"]}, doc, ops)
        return None if reasons is None else (reasons, latest["number"])
    # No PR, or only a closed one: close once it has been idle long enough.
    if now - worker.get("last_change", now) < ADHOC_IDLE_CLOSE_SECONDS:
        return None
    return [], None


def adhoc_closeout_applies(worker):
    """Closeout's check covers the settle it was made for, like a merged-PR mark."""
    mark = worker.get("closeout")
    return (bool(worker.get("adhoc")) and isinstance(mark, dict)
            and mark.get("token") is not None and mark.get("token") == worker.get("state_token"))


_HOUSEKEEPING_KEYWORD = re.compile(r"\b(?:ready|auto[\s-]?merge|merge[sd]?|merging|rebase|update\s+(?:the\s+)?branch)\b",
                                   re.IGNORECASE)
# Words that are housekeeping only inside these phrases ("review" alone may ask for a review).
_HOUSEKEEPING_PHRASES = re.compile(r"\bready\s+for\s+review\b|\bupdate[sd]?\s+(?:the\s+|its\s+|this\s+)?branch\b"
                                   r"|\bup\s+to\s+date\b|\bpull\s+request\b|\bgo\s+ahead\b", re.IGNORECASE)
# Every other word of a housekeeping turn is one of these: marking the PR Ready, arming auto-merge,
# merging from main, asking whether it merged, and the small words around them (Drew's turns, 2026-11-19).
_HOUSEKEEPING_WORDS = frozenset("""
    ok okay yes yeah yep sure great cool good thanks thank you please pls now then and so just
    mark marked it its it's this that the a an pr ready
    arm armed enable enabled auto automerge merge merged merges merging queue
    rebase rebased from with on onto against origin main bring
    did does is has was or not i i'm im confused let's lets we can you
""".split())


def housekeeping_turn(text) -> bool:
    """True when a turn only marks the PR Ready, arms auto-merge, updates the branch from main, or asks
    whether it merged. Any other word (a request for more work, or anything unclear) answers False."""
    if not isinstance(text, str) or not _HOUSEKEEPING_KEYWORD.search(text):
        return False
    text = _HOUSEKEEPING_PHRASES.sub(" ", text.lower().replace("-", " ").replace("/", " "))
    words = re.findall(r"[a-z']+", re.sub(r"#\d+|\d+", " ", text))
    known = {"".join(sorted(word)): word for word in _HOUSEKEEPING_WORDS if len(word) >= 3}
    # A transposition typo of a known word ("adn" for "and") is that word.
    return all(word in _HOUSEKEEPING_WORDS or known.get("".join(sorted(word))) for word in words)


def _own_worktree_workspace(worker, ops) -> bool:
    """True only when herdr reports the worker's workspace as the linked-worktree workspace of the
    worker's own tree, decided now rather than recorded at adoption. Any doubt answers False, so
    cleanup closes the worker's pane and never a workspace other sessions may share."""
    if not worker.get("workspace_id") or not worker.get("worktree_path"):
        return False
    result = ops.herdr("workspace", "get", worker["workspace_id"], timeout=COMMAND_TIMEOUT)
    if not result.ok:
        return False
    tree = ((result.data or {}).get("result", {}).get("workspace") or {}).get("worktree") or {}
    checkout = tree.get("checkout_path")
    return (tree.get("is_linked_worktree") is True and isinstance(checkout, str)
            and os.path.normcase(os.path.realpath(checkout))
            == os.path.normcase(os.path.realpath(worker["worktree_path"])))


def _close_refusal(worker, agent, ops):
    """Why a live agent may not be closed by cleanup, or None when it may."""
    if (worker.get("state") not in CLOSABLE_STATES
            and not (worker.get("adhoc") and worker.get("abandoned") is True)):
        return "agent is still alive; its process must exit before cleanup"
    if worker.get("state") == "start_failed" and worker.get("abandoned") is not True:
        return "a failed start's open session is closed only when Drew abandons the worker"
    status = _agent_status(agent)
    if status not in IDLE_AGENT_STATUSES:
        return f"agent is {status or 'in an unknown state'}; cleanup closes only an idle finished worker"
    if not worker.get("workspace_id"):
        return "agent is still alive and the worker has no workspace to close"
    # Look again just before closing: a late entry (a failed start's delayed command) or Drew's own
    # typing can set the agent working between observations. This narrows the window;
    # herdr has no close-if-idle, so it cannot remove it.
    again = ops.herdr("agent", "get", worker["agent_name"], timeout=COMMAND_TIMEOUT)
    status = _agent_status(again) if again.ok else None
    if status not in IDLE_AGENT_STATUSES:
        return f"agent became {status or 'unreadable'} during cleanup; nothing was closed"
    return None


def _agent_status(agent):
    data = (agent.data or {}).get("result", {}).get("agent") if isinstance(agent.data, dict) else None
    return (data.get("agent_status") or data.get("status")) if isinstance(data, dict) else None


def _is_linked_worktree(tree: str, repo: str) -> bool:
    """True only when `tree` is an existing linked git worktree distinct from `repo`."""
    if not tree or not repo or not os.path.isdir(tree):
        return False
    dotgit = os.path.join(tree, ".git")
    if not os.path.isfile(dotgit) or os.path.islink(dotgit):
        return False
    return os.path.normcase(os.path.realpath(tree)) != os.path.normcase(os.path.realpath(repo))


def _pane_inside_worktree(tree: str, ops) -> bool | None:
    """True if any live Herdr pane has its cwd inside `tree`; None if pane list cannot be read."""
    try:
        listed = ops.herdr("pane", "list", timeout=5)
    except (OSError, TimeoutError):
        return None
    if not listed.ok or not isinstance(listed.data, dict):
        return None
    panes = (listed.data.get("result") or {}).get("panes")
    if not isinstance(panes, list):
        return None
    target = os.path.normcase(os.path.realpath(tree))
    for pane in panes:
        if not isinstance(pane, dict):
            continue
        for key in ("cwd", "foreground_cwd"):
            cwd = pane.get(key)
            if not isinstance(cwd, str) or not cwd:
                continue
            try:
                resolved = os.path.normcase(os.path.realpath(cwd))
                if os.path.commonpath([target, resolved]) == target:
                    return True
            except (OSError, ValueError):
                continue
    return False


def _has_nested_repo_or_foreign_link(tree: str) -> bool:
    """True if `tree` contains a nested git repo or any symlink/junction outside root caches
    that points outside `tree` (protects Windows junctions and nested worktrees)."""
    root = os.path.normcase(os.path.realpath(tree))
    root_caches = {"node_modules", ".next"}
    for dirpath, dirnames, filenames in os.walk(tree, followlinks=False):
        rel_dir = os.path.relpath(dirpath, tree)
        at_root = rel_dir == "."
        kept = []
        for name in dirnames:
            full = os.path.join(dirpath, name)
            if name == ".git":
                if not at_root:
                    return True
                continue
            if at_root and name in root_caches:
                continue
            if os.path.islink(full) or (hasattr(os.path, "isjunction") and os.path.isjunction(full)):
                try:
                    target = os.path.normcase(os.path.realpath(full))
                    if os.path.commonpath([root, target]) != root:
                        return True
                except (OSError, ValueError):
                    return True
                continue
            kept.append(name)
        dirnames[:] = kept
        for name in filenames:
            if name == ".git" and not at_root:
                return True
            full = os.path.join(dirpath, name)
            if os.path.islink(full):
                try:
                    target = os.path.normcase(os.path.realpath(full))
                    if os.path.commonpath([root, target]) != root:
                        return True
                except (OSError, ValueError):
                    return True
    return False


def _is_ignored_root_cache(tree: str, name: str, ops) -> bool:
    """True when `name` (`node_modules` or `.next`) is an untracked root cache directory or symlink
    (never tracked in git; real directories must also match gitignore)."""
    path = os.path.join(tree, name)
    is_link = os.path.islink(path) or (hasattr(os.path, "isjunction") and os.path.isjunction(path))
    tracked = ops.git("ls-files", "-z", "--", name, cwd=tree, timeout=COMMAND_TIMEOUT)
    if not tracked.ok or (tracked.stdout or ""):
        return False
    if is_link:
        return True
    ignored = ops.git("check-ignore", "--no-index", "--quiet", "--", name, cwd=tree, timeout=COMMAND_TIMEOUT)
    return bool(ignored.ok)


def _clear_root_caches(tree: str, ops) -> list[str]:
    """Safely remove ignored root `node_modules` and `.next` without following symlinks/junctions."""
    cleared = []
    for name in ("node_modules", ".next"):
        path = os.path.join(tree, name)
        if not os.path.lexists(path):
            continue
        is_link = os.path.islink(path) or (hasattr(os.path, "isjunction") and os.path.isjunction(path))
        try:
            if not _is_ignored_root_cache(tree, name, ops):
                continue
            if is_link:
                os.unlink(path) if os.path.islink(path) else os.rmdir(path)
            elif os.path.isdir(path):
                shutil.rmtree(path)
            else:
                continue
            cleared.append(name)
        except (OSError, TimeoutError):
            continue
    return cleared


def _try_remove_worktree(worker: dict, ops, *, merged_head_oid: str | None = None) -> str | None:
    """Remove a clean, merged linked worktree immediately after closing its session.
    Returns a reason string on removal, or None to fall back to marking done for the sweep."""
    tree = worker.get("worktree_path")
    repo = worker.get("repo_path")
    if worker.get("abandoned") is True or not _is_linked_worktree(tree, repo):
        return None
    if _pane_inside_worktree(tree, ops) is not False:
        return None
    if _has_nested_repo_or_foreign_link(tree):
        return None
    try:
        st = ops.git("status", "--porcelain", "--untracked-files=all", cwd=tree, timeout=COMMAND_TIMEOUT)
        if not st.ok:
            return None
        dirty_lines = [line for line in (st.stdout or "").splitlines() if line.strip()]
        # Ignore an untracked root symlink for `node_modules`/`.next` when gitignore has a trailing slash.
        remaining_dirty = []
        for line in dirty_lines:
            rel = line[3:].strip().rstrip("/")
            if line.startswith("?? ") and rel in {"node_modules", ".next"} and _is_ignored_root_cache(tree, rel, ops):
                continue
            remaining_dirty.append(line)
        if remaining_dirty:
            return None
        head = ops.git("rev-parse", "HEAD", cwd=tree, timeout=COMMAND_TIMEOUT)
        if not head.ok:
            return None
        local_sha = (head.stdout or "").strip()
        head_matches_pr = isinstance(merged_head_oid, str) and bool(merged_head_oid) and local_sha == merged_head_oid
        if not head_matches_pr:
            ahead = ops.git("rev-list", "--count", "origin/main..HEAD", cwd=tree, timeout=COMMAND_TIMEOUT)
            if not ahead.ok or (ahead.stdout or "").strip() != "0":
                return None
    except (OSError, TimeoutError):
        return None
    _clear_root_caches(tree, ops)
    try:
        removed = ops.git("worktree", "remove", tree, cwd=repo, timeout=COMMAND_TIMEOUT)
    except (OSError, TimeoutError):
        return None
    if removed.ok and not os.path.exists(tree):
        return "worker finished; worktree removed; branch retained"
    return None


def _mark_done(worker: dict, ops) -> str:
    """Mark the finished tree done so the nightly sweep salvages and removes it. A failed
    mark leaves the tree to the sweep's 14-day idle rule; cleanup still succeeds."""
    left = "worker finished; worktree left for the nightly sweep; branch retained"
    sweep = getattr(ops, "sweep", None)
    if sweep is None:
        return left
    note = "herdr cleanup: abandoned" if worker.get("abandoned") is True else (
        f"herdr cleanup: PR #{worker['pr']} merged" if worker.get("pr") else
        "herdr cleanup: ad-hoc session idle" if adhoc_closeout_applies(worker) else "herdr cleanup: PR merged")
    try:
        marked = sweep("mark-done.mjs", worker["worktree_path"], "--note", note, timeout=COMMAND_TIMEOUT)
    except (OSError, TimeoutError, ValueError) as exc:
        return f"worker finished; worktree left for the nightly sweep (mark done failed: {exc}); branch retained"
    if not marked.ok:
        return f"worker finished; worktree left for the nightly sweep (mark done failed: {_reason(marked)}); branch retained"
    return "worker finished; worktree marked done for the nightly sweep; branch retained"


def cleanup(worker: dict, *, ops) -> dict:
    """End an eligible session, remove its clean merged worktree (or mark done for sweep); keep branch."""
    if (worker.get("adhoc") and not adhoc_closeout_applies(worker)
            and (worker.get("abandoned") is not True or merged_pr_applies(worker))):
        return {"cleaned": False, "reason": "adhoc workers close only by closeout or cleanup --abandon"}
    merged_head_oid = None
    if adhoc_closeout_applies(worker):
        closeout_pr = (worker.get("closeout") or {}).get("pr")
        if closeout_pr is not None and worker.get("repo_path"):
            try:
                viewed = ops.gh("pr", "view", str(closeout_pr), "--json", PR_FIELDS,
                                cwd=worker["repo_path"], timeout=COMMAND_TIMEOUT)
                if viewed.ok and isinstance(viewed.data, dict) and viewed.data.get("state", "").upper() == "MERGED":
                    merged_head_oid = viewed.data.get("headRefOid")
            except (OSError, TimeoutError):
                pass
    elif merged_pr_applies(worker):
        # Drew named the PR that merged this work (it may come from another branch); re-check it.
        merged, reason = named_pr_merged(worker, worker.get("pr"), ops)
        if not merged:
            return {"cleaned": False, "reason": reason}
    elif worker.get("abandoned") is not True:
        prs, reason = _branch_prs(worker, ops)
        if prs is None:
            return {"cleaned": False, "reason": f"PR lookup failed: {reason}"}
        if worker.get("pr") is not None:
            prs = [pr for pr in prs if pr["number"] == worker["pr"]]
        if not prs or _latest(prs)["state"].upper() != "MERGED":
            return {"cleaned": False, "reason": "worker PR is not merged"}
        merged_head_oid = _latest(prs).get("headRefOid")
    if not worker.get("repo_path") or not worker.get("worktree_path"):
        return {"cleaned": False, "reason": "worker lacks repository or worktree identity"}
    try:
        if worker.get("agent_name"):
            agent = ops.herdr("agent", "get", worker["agent_name"], timeout=COMMAND_TIMEOUT)
            if agent.ok:
                refusal = _close_refusal(worker, agent, ops)
                if refusal:
                    return {"cleaned": False, "reason": refusal}
                # Closing the worker's workspace or pane below ends the idle agent.
            elif not _missing(agent, "agent"):
                return {"cleaned": False, "reason": f"cannot confirm agent exit: {_reason(agent)}"}
        workspace = worker.get("workspace_id")
        if _own_worktree_workspace(worker, ops):
            closed = ops.herdr("workspace", "close", workspace, timeout=COMMAND_TIMEOUT)
            if not closed.ok and not _missing(closed, "workspace"):
                return {"cleaned": False, "reason": _reason(closed)}
        elif worker.get("pane_id"):
            # Issue and ad-hoc workers can share their coordinator's workspace.
            closed = ops.herdr("pane", "close", worker["pane_id"], timeout=COMMAND_TIMEOUT)
            if not closed.ok and not _missing(closed, "pane"):
                return {"cleaned": False, "reason": _reason(closed)}
        removed = _try_remove_worktree(worker, ops, merged_head_oid=merged_head_oid)
        if removed is not None:
            return {"cleaned": True, "reason": removed}
        if (worker.get("abandoned") is True
                and _is_linked_worktree(worker["worktree_path"], worker["repo_path"])
                and _pane_inside_worktree(worker["worktree_path"], ops) is False):
            _clear_root_caches(worker["worktree_path"], ops)
        return {"cleaned": True, "reason": _mark_done(worker, ops)}
    except (OSError, TimeoutError) as exc:
        return {"cleaned": False, "reason": str(exc)}
