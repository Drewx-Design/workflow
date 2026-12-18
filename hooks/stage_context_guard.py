"""Prompt for a fresh session at Claude Code stage boundaries."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

# Tuned from hook decision logs: 400K balances session freshness against premature rotation.
THRESHOLD_TOKENS = 400_000
SCAN_BYTES = 8 * 1024 * 1024
STAGE_SKILLS = {
    "ce-brainstorm", "ce-plan", "ce-work", "ce-debug", "ce-code-review",
    "ce-commit-push-pr", "lfg",
}
HEADINGS = (
    "Decisions", "Operator's answers", "Tried and failed", "Open questions",
    "Verification state", "Pending stage", "Next check",
)
# Only these two are required; ce-handoff chooses its other sections.
REQUIRED_HEADINGS = ("Verification state", "Pending stage")
MARKDOWN_HEADING = re.compile(
    r"^[ \t]{0,3}#{1,6}[ \t]+([^\r\n]+)"
    r"|^[ \t]{0,3}(\S[^\r\n]*)\r?\n[ \t]{0,3}(?:=+|-+)[ \t]*\r?$",
    re.MULTILINE,
)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def log_decision(session, event, skill, tokens, measurement, decision, reason) -> None:
    try:
        path = Path.home() / ".claude" / "logs" / "stage-context.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        fields = (utc_now().isoformat(timespec="seconds"), session, event, skill,
                  tokens if tokens is not None else "unknown", measurement, decision, reason)
        line = "\t".join(re.sub(r"[\t\r\n]", " ", str(field)) for field in fields)
        with path.open("a", encoding="utf-8", newline="\n") as log:
            if os.name == "nt":
                import msvcrt
            else:
                import fcntl
            for attempt in range(6):
                try:
                    if os.name == "nt":
                        log.seek(0)
                        msvcrt.locking(log.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        fcntl.flock(log.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if attempt == 5:
                        raise
                    time.sleep(0.02)
            try:
                log.write(line + "\n")
                log.flush()
            finally:
                if os.name == "nt":
                    log.seek(0)
                    msvcrt.locking(log.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(log.fileno(), fcntl.LOCK_UN)
    except Exception:
        pass


def stage_skill(payload: dict, event: str) -> str:
    if event == "PreToolUse" and payload.get("tool_name") == "Skill":
        tool_input = payload.get("tool_input")
        name = tool_input.get("skill") if isinstance(tool_input, dict) else None
    elif event == "UserPromptExpansion" and payload.get("expansion_type") == "slash_command":
        name = payload.get("command_name")
    else:
        return ""
    return name.rsplit(":", 1)[-1] if isinstance(name, str) else ""


def scan_transcript(path: Path, allowed_offset: int) -> tuple[int, int | None, str, bool]:
    """Return transcript size, estimated tokens, measurement and compaction flag."""
    try:
        with path.open("rb") as transcript:
            size = transcript.seek(0, os.SEEK_END)
            start = max(0, size - SCAN_BYTES)
            transcript.seek(start)
            tail = transcript.read(size - start)
    except FileNotFoundError:
        return 0, None, "none", False

    tokens = None
    measurement = "none"
    parsed = compacted = False
    end = len(tail)
    while end:
        line_end = end - 1 if tail.endswith(b"\n", 0, end) else end
        previous_newline = tail.rfind(b"\n", 0, line_end)
        if start and previous_newline == -1:
            break  # The scan can start in the middle of a record.
        line_start = previous_newline + 1
        try:
            record = json.loads(tail[line_start:line_end])
            parsed = True
        except ValueError:
            record = None

        if isinstance(record, dict):
            # The last allowed offset was EOF. The next record can start there.
            if (start + line_start >= allowed_offset and record.get("type") == "system"
                    and record.get("subtype") == "compact_boundary"):
                compacted = True
            if (tokens is None and record.get("type") == "assistant"
                    and not record.get("isSidechain") and not record.get("isApiErrorMessage")):
                message = record.get("message")
                if isinstance(message, dict) and message.get("model") != "<synthetic>":
                    usage = message.get("usage")
                    if isinstance(usage, dict):
                        trailing_bytes = size - (start + end)
                        tokens = sum(usage.get(key, 0) for key in (
                            "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens",
                        )) + trailing_bytes // 4
                        measurement = "usage+tail" if trailing_bytes else "usage"

        if tokens is not None and (compacted or start + line_start <= allowed_offset):
            break
        end = line_start

    if tokens is None and ((tail and not parsed) or size >= 4 * THRESHOLD_TOKENS):
        measurement = "unreadable"
    return size, tokens, measurement, compacted


def read_state(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def write_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    try:
        with temp:
            json.dump(state, temp)
        os.replace(temp.name, path)
    finally:
        Path(temp.name).unlink(missing_ok=True)


def git_value(cwd: str, flag: str, *args: str) -> str:
    try:
        result = subprocess.run(["git", "-C", cwd, "rev-parse", flag, *args],
                                capture_output=True, text=True, timeout=2, check=True)
        return result.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def new_note_path(handoffs: Path, state_path: Path, cwd: str, session: str,
                  now: datetime) -> Path:
    repo = Path(git_value(cwd, "--show-toplevel") or cwd).name
    branch = git_value(cwd, "--abbrev-ref", "HEAD")
    slug = re.sub(r"[^a-z0-9]+", "-", branch.lower()).strip("-") or "nobranch"
    directory = handoffs / repo
    directory.mkdir(parents=True, exist_ok=True)
    prefix = session[:8]
    stem = f"{slug}-{prefix}-{now:%Y%m%dT%H%M%SZ}"
    reserved = set()
    for other in state_path.parent.glob(f"{prefix}*.json"):
        pending = read_state(other).get("pending")
        if pending:
            reserved.add(pending["note_path"])
    note = directory / f"{stem}.md"
    suffix = 2
    while note.exists() or note.is_symlink() or str(note) in reserved:
        note = directory / f"{stem}-{suffix}.md"
        suffix += 1
    return note


def is_coordinator_worker(session: str) -> bool:
    override = os.environ.get("HERDR_COORD_BASE")
    if override is not None:
        base = Path(override)
    else:
        if sys.platform == "win32":
            local = os.environ.get("LOCALAPPDATA")
            state_base = Path(local) if local else Path.home() / "AppData" / "Local"
        elif sys.platform == "darwin":
            state_base = Path.home() / "AppData" / "Local"
        else:
            state_home = os.environ.get("XDG_STATE_HOME")
            state_base = Path(state_home) if state_home else Path.home() / ".local" / "state"
        base = state_base / "herdr-coordinator"

    for path in (base / "repos").glob("*/registry.json"):
        registry = read_state(path)
        entries = (*registry.get("workers", {}).values(), *registry.get("queue", []))
        for entry in entries:
            if entry.get("state") != "cleaned" and (
                entry.get("session_id") == session or session in (entry.get("session_history") or [])
            ):
                return True
    return False


def note_is_complete(path: Path) -> bool:
    try:
        text = path.read_text(encoding="utf-8").replace("\u2019", "'")
    except FileNotFoundError:
        return False
    headings = [next(part for part in match.groups() if part is not None).casefold()
                for match in MARKDOWN_HEADING.finditer(text)]
    return all(any(phrase.casefold() in heading for heading in headings) for phrase in REQUIRED_HEADINGS)


def refusal_text(note: str, skill: str, tokens: int | None, measurement: str, reason: str) -> str:
    detail = {
        "over": "over threshold", "compacted": "compacted since last stage launch",
        "unreadable": "usage unreadable",
    }[reason]
    method = {"usage": "usage", "usage+tail": "usage+tail estimate",
              "none": "no usage recorded", "unreadable": "unreadable"}[measurement]
    size = f"{tokens:,} tokens" if tokens is not None else "unknown token count"
    push_only = ""
    if skill == "ce-commit-push-pr":
        push_only = " At ce-commit-push-pr, push the branch without opening the PR."
    return (
        "Rotate now: commit and push, write the handoff note, and end your turn with the resume line below.\n"
        f"Stage {skill} paused with {size} ({method}). "
        f"Threshold {THRESHOLD_TOKENS:,} tokens. Reason: {detail}.\n"
        f"First commit and push this session's work through the ordinary pre-push check.{push_only}\n"
        f"Then run ce-handoff create. Write the note to {note} with these headings (Verification state and Pending stage are required):\n"
        "- Decisions (current, provisional or superseded, with rejected alternatives)\n"
        "- Operator's answers\n"
        "- Tried and failed\n"
        "- Open questions\n"
        "- Verification state (tied to a commit, including any check skipped or bypassed)\n"
        "- Pending stage\n"
        "- Next check\n"
        f"A coordinator worker ends its turn with the `/ce-handoff resume {note}` block. "
        "The coordinator starts a fresh session.\n"
        f"In an attended session, start fresh with `/ce-handoff resume {note}` "
        f"or relaunch {skill} once to continue here.\n"
        "This hook prompts rather than enforces."
    )


def main() -> int:
    session = event = skill = "unknown"
    tokens = None
    measurement = "none"
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            raise TypeError("Hook input must be a JSON object")
        if "agent_id" in payload:
            return 0
        event = payload.get("hook_event_name", "unknown")
        skill = stage_skill(payload, event)
        if skill not in STAGE_SKILLS:
            return 0
        session = payload["session_id"]
        if not re.fullmatch(r"[A-Za-z0-9_-]+", session):
            raise ValueError("Invalid session ID")

        handoffs = Path.home() / ".claude" / "handoffs"
        state_path = handoffs / ".state" / f"{session}.json"
        state = read_state(state_path)
        last_allowed = state.setdefault("last_allowed", None)
        pending = state.setdefault("pending", None)
        offset = last_allowed["offset"] if last_allowed else 0
        size, tokens, measurement, compacted = scan_transcript(Path(payload["transcript_path"]), offset)

        if compacted:
            reason = "compacted"
        elif measurement == "unreadable":
            reason = "unreadable"
        elif tokens is None:
            reason = "cold-start"
        else:
            reason = "over" if tokens >= THRESHOLD_TOKENS else "under"

        now = utc_now()
        at = now.isoformat(timespec="seconds")
        release = (pending and pending["skill"] == skill
                   and note_is_complete(Path(pending["note_path"])) and not is_coordinator_worker(session))
        if release or reason in {"cold-start", "under"}:
            decision = "release" if release else "allow"
            if release:
                state["pending"] = None
            state["last_allowed"] = {"offset": size, "skill": skill, "at": at,
                                     "tool_use_id": payload.get("tool_use_id")}
            write_state(state_path, state)
        else:
            decision = "prompt"
            # A retry keeps the session's note; the release binds to the latest refused skill.
            note = pending["note_path"] if pending else str(
                new_note_path(handoffs, state_path, payload["cwd"], session, now))
            pending = {"skill": skill, "note_path": note, "refused_at": at}
            state["pending"] = pending
            write_state(state_path, state)
            message = refusal_text(pending["note_path"], skill, tokens, measurement, reason)
            if event == "PreToolUse":
                output = {"hookSpecificOutput": {"hookEventName": event, "permissionDecision": "deny",
                                                 "permissionDecisionReason": message}}
            else:
                output = {"decision": "block", "reason": message}
            print(json.dumps(output))
        log_decision(session, event, skill, tokens, measurement, decision, reason)
    except Exception as exc:
        log_decision(session, event, skill, tokens, measurement, "crash-allow", type(exc).__name__)
    return 0


if __name__ == "__main__":
    sys.exit(main())
