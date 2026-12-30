"""Durable worker sends. An existing action is reconciled, never sent again."""

from __future__ import annotations

import copy
import importlib.util
import json
import math
import os
import re
import subprocess
import time
import uuid
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import adapters
import finish
import lanes
import registry
import start
import transcript


NUDGE_TEXT = "Please continue the current task and report any blocker."
RESUME_TEXT = "Please resume the current task."


class ActionError(ValueError):
    """A refused action; no worker message was sent."""


class _CommandRejected(ActionError):
    """herdr explicitly rejected a command; that step was not applied."""


class _NotSent(_CommandRejected):
    """A later step of the action was never attempted; earlier ones may have been applied."""


_AWAIT_DISMISSAL = object()
DISMISS_TIMEOUT = 15.0


def worker_named(name, doc=None):
    doc = registry.load() if doc is None else doc
    matches = [w for key, w in doc["workers"].items()
               if name in (key, w.get("agent_name"))]
    live_matches = [worker for worker in matches if worker.get("state") != "cleaned"]
    if live_matches:
        matches = live_matches
    if len(matches) != 1:
        raise ActionError(f"Expected one registered worker named {name!r}")
    return matches[0]


def projects_root(ops):
    return Path(getattr(ops, "projects_root", start.PROJECTS_ROOT))


def records_for(worker, ops):
    path = transcript.find_transcript(worker.get("session_id"), projects_root(ops))
    return transcript.read_records(path, transcript.worker_start_offset(worker))[0] if path else []


DECISION_WAITING_STATES = frozenset({"question", "ended_without_proof"})
# A relay to a worker in mid-turn is kept on its record and sent at the next turn boundary
# (c5-planning, 2026-12-01: twelve of Drew's comments to a busy worker were refused, unread).
BUSY_STATES = frozenset({"running", "in_tool"})
# The turn boundaries where the watcher sends queued relays. A question waits: its form is
# answered first, and the queue goes in when the worker settles again.
QUEUE_DELIVERY_STATES = frozenset({"waiting_background", "ended_without_proof", "done", "awaiting_merge"})
QUEUE_SEPARATOR = "\n\n"
# The five kinds of decision that belong to Drew, and the label each shows as.
DECISION_KINDS = {"product": "Product decision", "merge": "Approve merge",
                  "credentials": "Blocked: credentials", "facts": "Your facts needed",
                  "plan": "Approve plan"}
# Standalone decision-queue items also support external outreach approvals.
QUEUE_DECISION_KINDS = {**DECISION_KINDS, "outreach": "Approve outreach"}


def change_worker(worker_id, state, *, now=None, expected=None, expected_token=None, drop=(), **fields):
    """One state change, one event, with no nested registry locks; drop names fields to remove."""
    timestamp = time.time() if now is None else now

    def change(doc, events):
        worker = doc["workers"][worker_id]
        if worker.get("forgotten"):
            return  # a send that was still returning must not track it again
        if expected is not None and worker["state"] != expected:
            return
        if expected_token is not None and worker.get("state_token") != expected_token:
            return
        changed = worker["state"] != state
        if changed:
            worker.update(state=state, last_change=timestamp, state_token=uuid.uuid4().hex)
        worker.update(fields)
        for field in drop:
            worker.pop(field, None)
        if state != "question":
            worker.pop("question_text", None)
        if changed:
            worker.pop("drew_decision", None)
        if changed:
            events.append(("worker_state", dict(worker)))

    doc = registry.update_with_events(change)
    return doc["workers"][worker_id]


def forget(name, *, lane=None):
    """Stop tracking an adopted session without touching it: no herdr call, no worktree mark.

    For a duplicate or mistaken registration. `cleanup --abandon` instead ends the session by
    closing its pane or workspace, which would end a session still in use elsewhere.
    """
    worker = worker_named(name)
    if not worker.get("adhoc"):
        raise ActionError("forget is for adopted sessions; an issue worker is cleaned up with cleanup")
    if worker["state"] == "cleaned":
        raise ActionError(f"Worker {name} is already cleaned")
    timestamp = time.time()

    def drop(doc, events):
        current = doc["workers"][worker["worker_id"]]
        lanes.check_worker_lane(current, lane, error=ActionError)
        if (current["state"], current.get("state_token")) != (worker["state"], worker.get("state_token")):
            raise ActionError("worker changed while being forgotten; run forget again")
        if current["state"] == "cleaning":
            raise ActionError("cleanup is closing this worker; let it finish")
        pending = doc["actions"].get(current.get("pending_action_id"), {})
        if pending.get("status") == "delivery_unknown" and not pending.get("reason"):
            # Still sending: it would finish into a session no longer tracked, and track it again.
            raise ActionError("a send to this worker is still in progress; run forget again when it ends")
        current.update(state="cleaned", forgotten=True, last_change=timestamp, state_token=uuid.uuid4().hex,
                       reason="forgotten: tracking dropped; the session, its pane and its worktree were left alone")
        current.pop("pending_action_id", None)
        dropped.extend(drop_queue(current, events, reason="forget"))
        events.append(("worker_forgotten", {"worker_id": current["worker_id"],
                                            "agent_name": current.get("agent_name"),
                                            "session_id": current.get("session_id"),
                                            "pane_id": current.get("pane_id")}))

    dropped = []
    doc = registry.update_with_events(drop, caller_lane=lane)
    current = doc["workers"][worker["worker_id"]]
    result = {"state": "forgotten", "worker_id": current["worker_id"], "agent_name": current.get("agent_name"),
              "registry": str(registry._home())}
    if dropped:
        result["dropped_relays"] = dropped
    return result


def drop_queue(worker, events, *, reason):
    """Drop a worker's queued relays as it stops being tracked, never silently: the texts go in
    an actionable relay_queue_dropped event and back to the caller."""
    texts = [part["text"] for part in queued_parts(worker)]
    if texts:
        worker.pop("queued_relay")
        events.append(("relay_queue_dropped", {"worker_id": worker["worker_id"],
                                               "agent_name": worker.get("agent_name"),
                                               "texts": texts, "reason": reason}))
    return texts


def _call(ops, *args, timeout=None):
    result = ops.herdr(*args, timeout=start.COMMAND_TIMEOUT if timeout is None else timeout)
    if not result.ok:
        reason = f"{result.error_code}: {result.error_message or result.stderr}"
        # These codes come from the adapter, rather than a herdr rejection.
        if ((result.error_code and result.error_code not in {"timeout", "command_not_found", "command_failed"})
                or _legacy_rejection(reason)):
            raise _CommandRejected(reason)
        raise ActionError(reason)
    return result


def _legacy_rejection(reason):
    prefix = "command_failed: "
    if not isinstance(reason, str) or not reason.startswith(prefix):
        return False
    try:
        payload = json.loads(reason[len(prefix):])
    except ValueError:
        return False
    error = payload.get("error") if isinstance(payload, dict) else None
    return isinstance(error, dict) and bool(error.get("code"))


def agent_info(worker, ops, *, timeout=None):
    result = _call(ops, "agent", "get", worker["agent_name"], timeout=timeout)
    agent = (result.data or {}).get("result", {}).get("agent")
    if not isinstance(agent, dict):
        raise ActionError("herdr returned no agent object")
    session = agent.get("agent_session")
    if isinstance(session, dict) and isinstance(session.get("value"), str) and session["value"]:
        resolved = _continued(session["value"], worker, ops)
        if resolved != session["value"]:
            agent = {**agent, "agent_session": {**session, "value": resolved}}
    return agent


# A handoff, once written, never changes; remembering it saves a projects scan on every poll.
_CONTINUATIONS: dict[tuple[str, str], str] = {}


def _continued(session, worker, ops):
    """Follow continued-in handoffs from the session herdr reports to the one that is live."""
    root = projects_root(ops)
    for _ in range(8):
        key = (str(root), session)
        if key not in _CONTINUATIONS:
            known = worker.get("transcript_path")
            path = (Path(known) if known and Path(known).name == f"{session}.jsonl"
                    else transcript.find_transcript(session, root))
            following = transcript.continued_session(path) if path else None
            if following is None:
                return session
            _CONTINUATIONS[key] = following
        session = _CONTINUATIONS[key]
    return session


def agent_status(agent):
    """Read herdr's current state field, with legacy payload compatibility."""
    return agent.get("agent_status", agent.get("status", "unknown"))


def visible_text(worker, ops, default="", timeout=None):
    result = ops.herdr("agent", "read", worker["agent_name"], "--source", "visible",
                       timeout=start.COMMAND_TIMEOUT if timeout is None else timeout)
    if not result.ok:
        return default
    text = result.stdout
    # herdr 0.9.0 prints the pane directly; retain legacy JSON compatibility.
    payload = result.data.get("result") if isinstance(result.data, dict) else None
    if isinstance(payload, dict) and "text" in payload:
        text = payload["text"]
    return (text.rstrip() or default) if isinstance(text, str) else default


def question_text(worker, ops, records, default="Question text unavailable"):
    """The open form from the transcript first, then the pane as herdr shows it.

    The pane often starts with earlier output (such as a message the coordinator sent), which
    reads like the question itself; the form's own wording leads so the coordinator sees it first.
    """
    screen = visible_text(worker, ops, default="")
    form = transcript.open_form_questions(records)
    if not form:
        # Claude Code 2.1.327 records no AskUserQuestion until it is answered; read the form off
        # the screen so its wording, not the pane's earlier output, leads.
        on_screen = screen_form_lines(screen)
        if on_screen:
            return "\n".join(on_screen + ["", "Worker screen (lines above the form can be earlier output):", screen])
        return screen or default
    lines = form_lines(form, "Form (from the worker's transcript):")
    if screen:
        lines += ["", "Worker screen (lines above the form can be earlier output):", screen]
    return "\n".join(lines)


SCREEN_FORM_EXTRAS = {"Type something", "Type something.", "Type something else", "Chat about this"}
SCREEN_OPTION = re.compile(r"^\s{0,4}(?:❯\s*)?(\d+)\.\s+(?:\[[ ✔x]\]\s+)?(.+)$")
# Claude Code 2.1.333 draws a side panel at the pane's right edge, behind a │ column (C15 worker,
# 2026-11-30). A leading │ is the form's own question box and stays.
SCREEN_PANEL_EDGE = re.compile(r"(?<=\S)\s+│[^│]*$")
# The live form's footer is the last thing Claude Code draws; herdr may add frame lines below.
FORM_FOOTER_TAIL = 4
# Claude Code 2.1.337 draws a single-question form under 'Ask · <header>' with no ☐ tab, and its
# footer leads with '↑/↓ to navigate · Enter to select' (C21 worker, 2026-12-08: a relay refused).
# One question: "Ask · <header>". Several: "Ask  <tab>   <tab>   Submit", tabs set apart by spaces.
ASK_HEADER = re.compile(r"^\s*Ask(?: · |\s{2,})(.+)$")


def _is_form_footer(line):
    text = line.strip()
    # Newer layouts lead with navigation and may add "←/→ to switch" or, while an answer is being
    # typed, "Enter to submit"; every variant ends on "Esc to cancel". Case varies by build ("enter to
    # select · esc to cancel", c11 workers 2026-12-10: four open forms raised no question event).
    text = text.casefold()
    return text.startswith("enter to select") or (text.startswith("↑/↓ to navigate") and "esc to cancel" in text)


def _screen_lines(screen):
    return [SCREEN_PANEL_EDGE.sub("", line) for line in screen.splitlines()]


def screen_shows_form(screen):
    """True when a question form is open at the bottom of the screen, not merely in scrollback."""
    tail = [line.strip() for line in _screen_lines(screen) if line.strip()][-FORM_FOOTER_TAIL:]
    return any(_is_form_footer(line) for line in tail) and bool(screen_form_lines(screen))


def form_open(worker, status, ops, timeout=None, unreadable=False):
    """herdr's blocked status, or a form drawn on a pane herdr reads as idle.

    herdr 0.9.5 with detection manifest 2026.10.11.1 ranks its osc_title_idle rule (title starts
    with ✳) above its form rule, so an open AskUserQuestion form reads idle or done (C15 worker,
    2026-11-30). Claude Code writes the form to the transcript only once answered, so the screen
    is the only other view of it. An unreadable screen is `unreadable`: no form for the watcher,
    still open for a relay waiting to type into the pane.
    """
    if status == "blocked":
        return True
    if status not in {"idle", "done"}:
        return False
    try:
        screen = visible_text(worker, ops, default=None, timeout=timeout)
    except (OSError, TimeoutError):
        return unreadable
    return unreadable if screen is None else screen_shows_form(screen)


def screen_form_lines(screen):
    """The last question form drawn on a Claude Code screen, as form lines; [] when none.

    The form runs from its header (a line with a ☐ or ☒ tab, or an 'Ask · <header>' line) to its
    'Enter to select' footer, and never reaches back past an earlier form's footer. An option label
    sits at most four columns in (after an optional ❯); its description is indented further.
    """
    lines = _screen_lines(screen)
    footers = [i for i, line in enumerate(lines) if _is_form_footer(line)]
    if not footers:
        return []
    footer = footers[-1]
    floor = footers[-2] + 1 if len(footers) > 1 else 0
    head = max((i for i in range(floor, footer)
                if "☐" in lines[i] or "☒" in lines[i] or ASK_HEADER.match(lines[i])), default=None)
    if head is None:
        return []
    ask = ASK_HEADER.match(lines[head])
    header = " / ".join(tab for tab in re.split(r"\s{2,}", ask.group(1).strip()) if tab != "Submit") if ask else " ".join(
        lines[head].replace("←", " ").replace("→", " ").replace("✔ Submit", " ")
        .replace("☐", " ").replace("☒", " ").split())
    question, options = [], []
    for line in lines[head + 1:footer]:
        text = line.strip()
        if not text.strip("│ ") or set(text.strip("│ ")) <= set("─") or text.lstrip("❯ ") == "Submit":
            continue
        match = SCREEN_OPTION.match(line)
        if match:
            options.append([match.group(2).strip(), []])
        elif options:
            options[-1][1].append(text)
        else:  # Claude Code draws the question with or without a leading │.
            question.append(text.lstrip("│").strip())
    if not question:
        return []
    out = ["Form (from the worker's screen):", (f"[{header}] " if header else "") + " ".join(question)]
    number = 0
    for label, description in options:
        if label in SCREEN_FORM_EXTRAS:
            continue
        number += 1
        detail = " ".join(description)
        out.append(f"  {number}. {label}" + (f": {detail}" if detail else ""))
    return out


def form_lines(form, title):
    lines = [title]
    for question in form:
        header = question.get("header")
        lines.append(f"[{header}] {question.get('question')}" if header else str(question.get("question")))
        if question.get("multiSelect"):
            lines.append("(multi-select)")
        options = question.get("options")
        for number, option in enumerate(options if isinstance(options, list) else [], 1):
            if isinstance(option, dict):
                description = option.get("description")
                lines.append(f"  {number}. {option.get('label')}" + (f": {description}" if description else ""))
    return lines


def _record_session(current, session, now):
    history = current.setdefault("session_history", [])
    for value in (current.get("session_id"), session):
        if value and (not history or history[-1] != value):
            history.append(value)
    current.update(session_id=session, transcript_offset=0, transcript_path=None,
                   last_growth_at=now)
    current.pop("typed_turn", None)


def refresh_session(worker, agent, *, now=None, lane=None, ops=None):
    session = (agent.get("agent_session") or {}).get("value")
    if isinstance(session, str) and session:
        # The watcher reads herdr's agent record directly, so resolve a handoff here too.
        session = _continued(session, worker, ops)
    ids = {key: agent[key] for key in ("workspace_id", "pane_id")
           if isinstance(agent.get(key), str) and agent[key]}
    if (not isinstance(session, str) or not session or session == worker.get("session_id")) and all(
            worker.get(key) == value for key, value in ids.items()):
        return worker
    def refresh(doc, events):
        current = doc["workers"][worker["worker_id"]]
        lanes.check_worker_lane(current, lane, error=ActionError)
        current.update(ids)
        if not isinstance(session, str) or not session or current.get("session_id") == session:
            return
        _record_session(current, session, time.time() if now is None else now)
        pending_id = current.get("pending_action_id")
        pending = doc["actions"].get(pending_id, {})
        if pending.get("status") == "delivery_unknown" and pending.get("session_id") != session:
            pending.update(status="superseded", reason="Worker session rotated before delivery confirmation")
            current.pop("pending_action_id")
            if current.get("relay_request", {}).get("action_id") == pending_id:
                current.pop("relay_request")
            events.append(("action_superseded", {"action_id": pending_id,
                           "worker_id": worker["worker_id"], "agent_name": current.get("agent_name"),
                           # Entry and resume actions carry no text; never fail the rotation over it.
                           "kind": pending.get("kind"), "text": pending.get("text"), "session_id": session,
                           "previous_session_id": pending.get("session_id"), "reason": pending["reason"]}))
        events.append(("session_changed", {"worker_id": worker["worker_id"], "session_id": session,
                                          "session_history": list(current["session_history"])}))

    doc = registry.update_with_events(refresh)
    if not isinstance(session, str) or not session or session == worker.get("session_id"):
        # Refreshing ids must not adopt a concurrent question's state token during preflight.
        return {**worker, **ids}
    return doc["workers"][worker["worker_id"]]


_PASTED = re.compile(r"<pasted_content\b[^>]*>\s*(.*?)(?:</pasted_content\b[^>]*>|$)", re.DOTALL)


_PASTED_BLOCK = re.compile(r"<pasted_content\b[^>]*>\s*(.*?)</pasted_content\b[^>]*>", re.DOTALL)


_COMMAND = re.compile(r"\s*(?:<command-message>.*?</command-message>\s*)?<command-name>/?(.*?)</command-name>"
                      r"\s*<command-args>(.*?)</command-args>\s*", re.DOTALL)


def _prompt_matches(content, text):
    """A typed prompt matches exactly; a long one arrives wrapped in <pasted_content>.

    A typed skill /command is recorded as its command tags, with the name Claude Code resolved
    (`/ce-brainstorm` becomes `/compound-engineering:ce-brainstorm`) and the rest as arguments
    (c11-idea1, 2026-11-25: such a relay stayed delivery_unknown).
    """
    if content == text:
        return True
    command = _COMMAND.fullmatch(content)
    typed = re.fullmatch(r"/(\S+)(?:\s+(.*))?", text.strip(), re.DOTALL)
    if command is not None and typed is not None:
        recorded, sent = command.group(1), typed.group(1)
        # A qualified name must match in full; only a bare one resolves to some plugin's skill.
        same = recorded == sent if ":" in sent else recorded.rsplit(":", 1)[-1] == sent
        return same and command.group(2).strip() == (typed.group(2) or "").strip()
    # The paste must be the whole prompt, not text quoted inside a longer one.
    pasted = _PASTED.fullmatch(content.strip())
    if pasted is not None and pasted.group(1).strip() == text.strip():
        return True
    # Drew's unsent draft in the pane goes out ahead of the paste (norm-308, 2026-10-09);
    # the paste lands at the cursor, so it closes the prompt. Text after it is a quote.
    # Try each opening tag, since the relay text itself may mention one.
    tail = content.rstrip()
    start = tail.rfind("<pasted_content")
    while start != -1:
        trailing = _PASTED_BLOCK.fullmatch(tail[start:])
        if trailing is not None and trailing.group(1).strip() == text.strip():
            return True
        start = tail.rfind("<pasted_content", 0, start)
    return False


# A typed relay behind an unsent draft is recognised by its ending. A short ending ("yes", "1")
# also ends unrelated prompts ("...eyes"), so a short relay counts only when the prompt was written
# within seconds of the send; the live #2458 prompt landed 0.6 s after it.
DRAFT_SUFFIX_MIN = 12
DRAFT_SEND_WINDOW = 30


def _typed_behind_draft(texts, text, *, record, sent_at):
    """Drew's unsent draft went out ahead of a typed relay (example-repo #2458, 2026-10-20), so the
    prompt is draft + relay with no separator. Typed text lands at the cursor, closing the prompt."""
    wanted = text.strip()
    if not wanted or not any(candidate.rstrip().endswith(wanted) and not candidate.lstrip().startswith("<")
                             for candidate in texts):
        return False
    if len(wanted) >= DRAFT_SUFFIX_MIN:
        return True
    written = _record_time(record)
    return (written is not None and isinstance(sent_at, (int, float))
            and 0 <= written - sent_at <= DRAFT_SEND_WINDOW)


def _record_time(record):
    try:
        return datetime.fromisoformat(str(record["timestamp"]).replace("Z", "+00:00")).timestamp()
    except (KeyError, TypeError, ValueError):
        return None


def _to_whole_millisecond(seconds):
    """Seconds cut down to the whole millisecond, exactly: Decimal reads the float's true value, so
    a reading just past a millisecond boundary never rounds up into the next one."""
    return math.floor(Decimal(seconds) * 1000) / 1000


def _prompt_texts(record):
    """The texts a record can carry as a typed prompt, or None when it is no prompt at all."""
    if transcript._is_queued_prompt(record):
        # A prompt typed while the worker was busy is held as an attachment.
        return [record["attachment"]["prompt"]]
    message = record.get("message", {})
    # A compaction summary can quote an earlier relay; it never delivers one.
    if record.get("isSidechain") or record.get("isCompactSummary") or message.get("role") != "user":
        return None
    content = message.get("content")
    if isinstance(content, str):
        return [content]
    if isinstance(content, list) and not any(b.get("type") == "tool_result" for b in content):
        return [b["text"] for b in content if b.get("type") == "text" and isinstance(b.get("text"), str)]
    return None


def _confirmed(action, records):
    position = action["transcript_position"]
    if action.get("transport") != "form":
        first_prompt = True
        for record in records[position:]:
            texts = _prompt_texts(record)
            if texts is None:
                continue
            if any(_prompt_matches(candidate, action["text"]) for candidate in texts):
                return True
            if not transcript._is_queued_prompt(record) and (
                    record.get("isMeta") or transcript._is_notice(record) or transcript._is_interrupt(record)
                    or not texts):
                # A command expansion, background notice or Esc marker is nobody's typed prompt; a
                # --dismiss-form relay's own Esc writes the marker just before the relay (c23, 2026-12-09).
                continue
            # Only the prompt the send produced can carry the draft; a later one is Drew's own.
            if first_prompt and _typed_behind_draft(texts, action["text"], record=record,
                                                    sent_at=action.get("created_at")):
                return True
            first_prompt = False
        return _typed_into_form(action, records, position)
    return _form_answered(action, records, start=position) or _permission_answered(records, position)


def _tool_blocks(record, kind):
    content = record.get("message", {}).get("content")
    if record.get("isSidechain") or not isinstance(content, list):
        return []
    return [block for block in content if isinstance(block, dict) and block.get("type") == kind]


def _permission_answered(records, start):
    """A permission prompt's answer is written only as the waiting tool's result, so the one tool
    call open at the send that gets its result afterwards was answered (c10-cli-pr6-approvals,
    2026-11-25: a relayed "1" to a Bash prompt stayed delivery_unknown). With several open, any of
    them can finish while the form still waits, so nothing is proven. A question form may not be
    written until it is answered (see _send), so the result alone proves nothing either: a newer
    assistant message does, because Claude Code starts one only when every call of the last has its
    result. AskUserQuestion is left to _form_answered, which checks the answer itself."""
    waiting = {}
    message = None
    for record in records[:start]:
        current = record.get("message", {}).get("id")
        if record.get("type") == "assistant" and not record.get("isSidechain") and current not in (None, message):
            # Only the newest assistant message can have open calls; an older one left without a
            # result (an ended session) is not waiting.
            message, waiting = current, {}
        for block in _tool_blocks(record, "tool_use"):
            waiting[block.get("id")] = block.get("name")
        for block in _tool_blocks(record, "tool_result"):
            waiting.pop(block.get("tool_use_id"), None)
    waiting.pop(None, None)
    if len(waiting) != 1 or "AskUserQuestion" in waiting.values():
        return False
    answered = False
    for record in records[start:]:
        if record.get("type") == "assistant" and not record.get("isSidechain"):
            current = record.get("message", {}).get("id")
            if current in (None, message):
                if _tool_blocks(record, "tool_use"):
                    return False  # another call of the same message, written late: more than one was open
            elif answered:
                return True
        answered = answered or any(block.get("tool_use_id") in waiting
                                   for block in _tool_blocks(record, "tool_result"))
    return False


def _form_answers(records, start=0):
    """Each AskUserQuestion answer recorded at or after start, as (question, answers, content).

    Claude Code 2.1.293 writes the AskUserQuestion when it is asked, which is usually before the
    relay's recorded position, so questions are collected from the whole transcript while only
    answers recorded after the send are yielded.
    """
    questions = {}
    for record_index, record in enumerate(records):
        if record.get("isSidechain"):
            continue
        message = record.get("message", {})
        content = message.get("content", [])
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("name") == "AskUserQuestion":
                tool_input = block.get("input")
                questions[block.get("id")] = tool_input.get("questions", []) if isinstance(tool_input, dict) else []
            if message.get("role") != "user" or block.get("type") != "tool_result" or record_index < start:
                continue
            # A declined form records toolUseResult as a plain string, not a dict.
            result = record.get("toolUseResult")
            answers = result.get("answers") if isinstance(result, dict) else None
            answers = answers if isinstance(answers, dict) else {}
            for question in questions.get(block.get("tool_use_id"), []):
                if isinstance(question, dict):
                    yield question, answers, str(block.get("content", ""))


def _form_answered(action, records, start=0):
    for question, answers, content in _form_answers(records, start):
        answer = action["text"]
        if answer.isdigit():
            options = question.get("options", [])
            index = int(answer) - 1
            if not 0 <= index < len(options) or not isinstance(options[index], dict):
                continue
            answer = options[index].get("label")
        title = question.get("question")
        if answers.get(title) == answer or f'"{title}"="{answer}"' in content:
            return True
    return False


def _typed_into_form(action, records, start):
    """A prompt typed while a question form was open becomes that form's free-text answer (c5-planning,
    2026-12-01: the form was not yet in the transcript, so the relay went in as the answer and stayed
    delivery_unknown). The recorded answer must be the whole relay, the standard _prompt_matches
    holds a typed prompt to; text quoted inside a longer answer was not this send."""
    wanted = action["text"].strip()

    def typed(question, answer):
        if not isinstance(answer, str):
            return False
        answer = answer.strip()
        # A multi-select lists its picks comma-separated, with typed text as one quoted item (c11-D,
        # 2026-12-10: the relay stayed delivery_unknown and every later relay queued behind it).
        return answer == wanted or (bool(question.get("multiSelect"))
                                    and f'"{wanted}"' in (item.strip() for item in _quoted_items(answer)))

    return bool(wanted) and any(typed(question, answers.get(question.get("question")))
                                for question, answers, _ in _form_answers(records, start))


def _quoted_items(answer):
    """A multi-select answer's items: picked labels and quoted typed text, split on commas outside quotes."""
    items, current, quoted = [], [], False
    for char in answer:
        if char == '"':
            quoted = not quoted
        if char == "," and not quoted:
            items.append("".join(current))
            current = []
        else:
            current.append(char)
    items.append("".join(current))
    return items


def _enqueued(action, worker, ops):
    """A prompt typed while the worker was mid-turn is in Claude Code's input queue from the moment
    it lands: the enqueue record proves arrival. Its conversation record waits for the turn to
    absorb it, and a question form opened in that turn holds it back until the form is answered,
    while the unconfirmed relay refused that answer (c9 website acquisition, 2026-12-04). Only an
    enqueue written past the transcript's length when the send was recorded counts: file order,
    not clocks, and an earlier prompt with the same words lies before it. In ten days of local
    transcripts every typed prompt that was enqueued reached the conversation (336 of 336)."""
    start = action.get("transcript_bytes")
    # Only a relay: its words are its own, while every nudge or resume types the same text.
    if (action.get("kind") != "relay" or action.get("transport") == "form"
            or not isinstance(action.get("text"), str) or not isinstance(start, int)):
        return False
    path = transcript.find_transcript(worker.get("session_id"), projects_root(ops))
    if path is None:
        return False
    return any(_prompt_matches(content, action["text"])
               for _, content in transcript.enqueued_prompts(path, start))


def reconcile_action(action_id, *, ops=adapters, records=None, lane=None):
    action = registry.load()["actions"][action_id]
    if action["status"] in {"superseded", "not_sent", "failed"}:
        return action
    if action["status"] == "delivery_unknown" and _legacy_rejection(action.get("reason")):
        return _failed(action_id, action["reason"], legacy=True, lane=lane)
    if _never_typed(action):
        return _failed(action_id, f"{action['reason']}; nothing was typed", lane=lane)
    worker = registry.load()["workers"][action["worker_id"]]
    confirmed = action["status"] in {"delivered", "confirmed"}
    if not confirmed:
        if action.get("session_id") != worker.get("session_id"):
            return action
        records = records_for(worker, ops) if records is None else records
        confirmed = _confirmed(action, records)
        if not confirmed and (reason := _stage_refusal(action)) is not None:
            return _failed(action_id, reason, lane=lane)
    if confirmed or _enqueued(action, worker, ops):
        def confirm(doc, events):
            current = doc["actions"][action_id]
            current_worker = doc["workers"][action["worker_id"]]
            lanes.check_worker_lane(current_worker, lane, error=ActionError)
            if current["status"] in {"superseded", "not_sent", "failed"}:
                return
            if current["status"] not in {"delivered", "confirmed"}:
                current.update(status="delivered", reason=None)
                events.append(("action_delivered", {"action_id": action_id, "worker_id": worker["worker_id"]}))
            if current_worker.get("pending_action_id") == action_id:
                current_worker.pop("pending_action_id")

        registry.update_with_events(confirm)
    return registry.load()["actions"][action_id]


def settle_moot_nudge(action_id, records):
    """Drop an unconfirmed nudge once the worker has carried on without it.

    A nudge only asks a quiet worker to continue. When the worker has written a main-thread
    reply since the send, the nudge is moot whether or not it landed, and keeping it pending
    blocks every later send to that worker (and, behind a pending relay, the repository's queue).
    A late arrival of the generic nudge text is harmless, except into an open form, where it
    could become an answer: while a form is open the nudge stays unknown. Other kinds stay
    unknown: a relay carries the user's words and must never be sent twice.
    """
    action = registry.load()["actions"][action_id]
    if action["status"] != "delivery_unknown" or action.get("kind") != "nudge":
        return action
    position = action.get("transcript_position", len(records))
    replied = any(index >= position and transcript._is_role(record, "assistant")
                  and not record.get("isApiErrorMessage")  # a synthetic API error is not a reply
                  for index, record in transcript._main_records(records))
    if not replied or transcript.open_form_questions(records):
        return action

    def settle(doc, events):
        current = doc["actions"][action_id]
        worker = doc["workers"][current["worker_id"]]
        if current["status"] != "delivery_unknown" or current.get("session_id") != worker.get("session_id"):
            return
        current.update(status="superseded", reason="Worker continued without it; the nudge is no longer needed")
        if worker.get("pending_action_id") == action_id:
            worker.pop("pending_action_id")
        # Non-alerting: notifications go out only for a superseded relay.
        events.append(("action_superseded", {"action_id": action_id, "worker_id": worker["worker_id"],
                                             "agent_name": worker.get("agent_name"), "kind": "nudge",
                                             "text": current.get("text"), "session_id": current.get("session_id"),
                                             "reason": current["reason"]}))

    registry.update_with_events(settle)
    return registry.load()["actions"][action_id]


def _existing(action_id, worker, kind, text, ops, *, lane=None):
    action = registry.load()["actions"].get(action_id)
    if action is None:
        return None
    if (action["worker_id"], action["kind"], action["text"]) != (worker["worker_id"], kind, text):
        raise ActionError("Action id already belongs to a different request")
    if (kind == "relay" and worker["state"] in {"question", "ended_without_proof", "relay_pending"}
            and (action.get("state_token") != worker.get("state_token")
                 or action.get("session_id") != worker.get("session_id"))):
        raise ActionError("Stale relay replay: the worker's question or state has changed")
    return reconcile_action(action_id, ops=ops, lane=lane)


def _raise_if_held(doc):
    if doc["holds"]:
        raise ActionError("Workers are held; Drew must run go first")


def _assert_no_hold():
    _raise_if_held(registry.load())


def _prepare(worker, kind, text, action_id, records, *, transport="prompt", reserve=False, lane=None,
             transcript_bytes=None):
    action = {"id": action_id, "worker_id": worker["worker_id"], "kind": kind,
              "text": text, "session_id": worker.get("session_id"),
              "state_token": worker.get("state_token"),
              "transcript_position": len(records), "transport": transport,
              "status": "delivery_unknown", "steps_sent": [], "created_at": time.time()}
    if transcript_bytes is not None:
        action["transcript_bytes"] = transcript_bytes
    claimed = []
    def prepare(doc, events):
        current = doc["workers"][worker["worker_id"]]
        lanes.check_worker_lane(current, lane, error=ActionError)
        if action_id in doc["actions"]:
            return
        _raise_if_held(doc)
        if (current["state"] != worker["state"]
                or current.get("state_token") != worker.get("state_token")
                or current.get("session_id") != worker.get("session_id")):
            raise ActionError("Worker state changed before the action was recorded")
        if doc["actions"].get(current.get("fresh_action_id"), {}).get("status") == "delivery_unknown":
            raise ActionError("Worker session rotation is in progress")
        if reserve and not current.get("adhoc") and not start._has_slot(doc):
            if kind == "relay":
                if current["state"] != "relay_pending":
                    current.update(state="relay_pending", last_change=time.time())
                    events.append(("worker_state", dict(current)))
                return
            raise ActionError("No worker slot is free")
        if current.get("pending_action_id"):
            pending = doc["actions"].get(current["pending_action_id"], {})
            if pending.get("status") == "delivery_unknown":
                raise ActionError("Previous action delivery is unknown; it will not be retried")
        doc["actions"][action_id] = action
        current["pending_action_id"] = action_id
        current.pop("typed_turn", None)
        if kind == "relay":
            _consume_queue(current, action)
        events.append(("action_recorded", action))
        if reserve:
            current.update(state="starting", last_change=time.time(), state_token=uuid.uuid4().hex)
            events.append(("worker_state", dict(current)))
        claimed.append(True)

    registry.update_with_events(prepare)
    return bool(claimed)


def _step(action_id, ops, *args):
    # Persist even intermediate key presses before attempting them. A crash or
    # timeout leaves the whole action unknown, never an automatically retryable send.
    def record_send(doc):
        _raise_if_held(doc)
        if doc["actions"][action_id]["status"] != "delivery_unknown":
            raise ActionError("Action is no longer pending; it will not be sent")
        doc["actions"][action_id].update(last_send=list(args))

    registry.update(record_send)
    result = _call(ops, *args)
    registry.update(lambda doc: doc["actions"][action_id].setdefault("steps_sent", []).append(args[-1]))
    return result


def report_delivery_unknown(action_id):
    def report(doc, events):
        action = doc["actions"][action_id]
        if action["status"] != "delivery_unknown" or action.get("delivery_unknown_reported"):
            return
        worker = doc["workers"][action["worker_id"]]
        detail = (f"Worker {worker.get('agent_name') or action['worker_id']}: "
                  f"{action['kind']} delivery unknown. "
                  f"{action.get('reason') or 'Awaiting transcript confirmation (no automatic retry)'}")
        action["delivery_unknown_reported"] = True
        events.append(("delivery_unknown", {"action_id": action_id, "worker_id": action["worker_id"],
                                           "kind": action["kind"], "detail": detail}))

    registry.update_with_events(report)


# herdr refusals that mean the target agent or pane was absent, not ready or blocked on a form, so
# nothing was typed. Any other rejection could follow a partial write (agent_pane_busy is left out:
# whether herdr can report it after typing is unproven), so its words are reported, never resent.
PRE_TYPING_REFUSALS = frozenset({"agent_not_found", "pane_not_found", "agent_not_ready", "agent_blocked"})
MAX_REQUEUES = 3


def _requeue(action, worker, partial, reason):
    """Whether a failed send's queued relays go back on the queue rather than being reported."""
    parts = action.get("queued_parts")
    return (bool(parts) and partial is False
            and str(reason).split(":", 1)[0].strip() in PRE_TYPING_REFUSALS
            and worker.get("state") not in {"cleaning", "cleaned"}
            and all(part.get("requeues", 0) < MAX_REQUEUES for part in parts))


def _failed(action_id, reason, *, legacy=False, lane=None):
    def fail(doc, events):
        action = doc["actions"][action_id]
        worker = doc["workers"][action["worker_id"]]
        lanes.check_worker_lane(worker, lane, error=ActionError)
        if action["status"] != "delivery_unknown":
            return
        steps_sent = None if legacy else action.get("steps_sent", [])
        partial = None if steps_sent is None else bool(steps_sent)
        action.update(status="failed", reason=str(reason), steps_sent=steps_sent)
        if worker.get("pending_action_id") == action_id:
            worker.pop("pending_action_id")
        detail = (f"Worker {worker.get('agent_name') or action['worker_id']}: "
                  f"{action['kind']} action {action_id} delivery failed. {reason}")
        if partial is None:
            detail += " Earlier steps may already have been applied; check the pane before relaying again."
        elif partial:
            detail += " Earlier steps were already applied; check the pane before relaying again."
        else:
            detail += " No earlier steps were applied."
        if _requeue(action, worker, partial, reason):
            # herdr refused the only step before typing, so the queued words go back ahead of any
            # newer ones; the requeue marks the action so a replay of their ids finds the queue.
            action["requeued"] = True
            queue = worker.setdefault("queued_relay", {"action_id": uuid.uuid4().hex, "parts": []})
            queue["parts"][:0] = [{**part, "requeues": part.get("requeues", 0) + 1}
                                  for part in action["queued_parts"]]
            detail += " The queued relays it carried are queued again for the next turn boundary."
        elif action.get("queued_parts"):
            detail += f" It carried queued relays: {action['text']!r}."
        events.append(("delivery_failed", {"action_id": action_id, "worker_id": action["worker_id"],
                                          "agent_name": worker.get("agent_name"), "kind": action["kind"],
                                          "reason": str(reason), "steps_sent": steps_sent,
                                          "partial": partial, "detail": detail}))

    registry.update_with_events(fail)
    return registry.load()["actions"][action_id]


def _never_typed(action):
    """A relay or nudge whose send attempt ended before any step was recorded as sent.

    Each step records last_send before it calls herdr, so an action without one never typed
    anything: a registry lock timeout before the first step left one unknown, and it refused every
    later relay to that worker (c22-s6-intake-questions, 2026-12-09). Resume is left out: it may
    relaunch the agent before its first step.
    """
    return (action.get("status") == "delivery_unknown" and action.get("kind") in {"relay", "nudge"}
            and bool(action.get("reason")) and action.get("steps_sent") == [] and "last_send" not in action)


def _stage_refusal(action):
    if (action["status"] != "delivery_unknown" or action.get("kind") != "relay"
            or action.get("transport") == "form"):
        return None
    command = re.match(r"\s*/(\S+)", action["text"])
    if command is None:
        return None
    skill = command[1].rsplit(":", 1)[-1]
    try:
        hook = _handoff_hook()
        if skill not in hook.STAGE_SKILLS:
            return None
        state = hook.read_state(_handoff_state_path(action.get("session_id")))
    except (ActionError, OSError, ValueError):
        return None

    pending = state.get("pending") if isinstance(state, dict) else None
    if not isinstance(pending, dict) or pending.get("skill") != skill:
        return None
    note = pending.get("note_path")
    if not isinstance(note, str) or not note:
        return None
    try:
        refused_at = datetime.fromisoformat(pending["refused_at"])
        if refused_at.tzinfo is None or refused_at.timestamp() < math.floor(action["created_at"]):
            return None
    except (KeyError, OverflowError, TypeError, ValueError):
        return None
    return (f"stage-context hook refused /{skill}; the worker did not see the refusal. "
            f"Relay a plain instruction to write the handoff note to {note}, then run fresh.")


def _unknown(action_id, exc, *, notify=True):
    if isinstance(exc, _CommandRejected):
        return _failed(action_id, exc)
    def record(doc):
        action = doc["actions"][action_id]
        if action["status"] == "delivery_unknown":
            action["reason"] = str(exc)

    registry.update(record)
    if _never_typed(registry.load()["actions"][action_id]):
        return _failed(action_id, f"{exc}; nothing was typed")
    if notify:
        report_delivery_unknown(action_id)
    return registry.load()["actions"][action_id]


def _await_dismissal(worker, ops):
    """After Esc, wait for herdr to stop showing the worker as blocked on its form."""
    deadline = time.monotonic() + DISMISS_TIMEOUT
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _NotSent("Esc was sent, but the form did not close in time; the answer was not sent")
        try:
            agent = agent_info(worker, ops, timeout=remaining)
        except (ActionError, OSError, TimeoutError) as exc:
            raise _NotSent(f"Esc was sent, but the worker could not be read afterwards ({exc}); "
                           "the answer was not sent") from exc
        session = (agent.get("agent_session") or {}).get("value")
        if session != worker.get("session_id"):
            # The answer belongs to the question in the old session; never type it into another.
            raise _NotSent("Esc was sent, but the worker's session changed or could not be read; "
                           "the answer was not sent")
        if time.monotonic() > deadline:
            raise _NotSent("Esc was sent, but the form did not close in time; the answer was not sent")
        if not form_open(worker, agent_status(agent), ops, timeout=max(deadline - time.monotonic(), 0.001),
                         unreadable=True):
            return
        time.sleep(min(start.POLL_INTERVAL, max(deadline - time.monotonic(), 0)))


def _send(worker, kind, text, *, ops, action_id=None, reserve=False, form=False, dismiss=False, lane=None):
    action_id = action_id or uuid.uuid4().hex
    existing = _existing(action_id, worker, kind, text, ops, lane=lane)
    if existing is not None:
        return existing
    _assert_no_hold()
    agent = agent_info(worker, ops)
    if not form and agent_status(agent) == "blocked":
        raise ActionError("A blocked worker needs a question relay")
    steps = [("agent", "prompt", worker["agent_name"], text)]
    if form and not form_open(worker, agent_status(agent), ops):
        raise ActionError("Question form is no longer blocked or shown on the pane; refresh worker state")
    if form and dismiss:
        # One recorded action: Esc closes the form, then the answer goes in as a prompt.
        steps = [("agent", "send-keys", worker["agent_name"], "esc"), _AWAIT_DISMISSAL,
                 ("agent", "prompt", worker["agent_name"], text)]
    elif form:
        steps = [("agent", "send-keys", worker["agent_name"], text),
                 ("agent", "send-keys", worker["agent_name"], "enter")]
        # Claude Code 2.1.295 writes the form to the transcript only once answered, so the
        # screen is the only view of an open form. Unreadable means unknown: send nothing.
        try:
            screen = visible_text(worker, ops)
        except (OSError, TimeoutError):
            screen = ""
        if not screen:
            raise ActionError("Cannot read the form from the worker's pane, so nothing was sent; try again")
        _refuse_compound_screen(screen)
        if not text.isdigit():
            if not worker.get("pane_id"):
                raise ActionError("Question form free-text relay requires a worker pane_id")
            # The live form is at the bottom of the pane; an older menu can sit above it.
            options = list(re.finditer(r"(?im)^\s*[>❯]?\s*(\d+)[.)]\s*(?:Type something|Other|Type your answer|Free.text)\b", screen))
            option = options[-1] if options else None
            if option is None:
                raise ActionError("Cannot identify the form's free-text option")
            steps[0] = ("agent", "send-keys", worker["agent_name"], option.group(1))
    worker = refresh_session(worker, agent, lane=lane)
    if form and not dismiss and not text.isdigit():
        steps.insert(1, ("pane", "send-text", worker["pane_id"], text))
    records = records_for(worker, ops)
    pending = registry.load()["actions"].get(worker.get("pending_action_id"), {})
    if isinstance(pending.get("text"), str):
        # Confirm a delivered-but-unconfirmed prompt now, rather than refusing on a stale status.
        # Textless actions (entry, legacy resume) are left to the watcher.
        reconcile_action(worker["pending_action_id"], ops=ops, records=records, lane=lane)
    if form and not dismiss:
        _refuse_compound_form(records)  # re-check on the records this send is recorded against
    transport = "dismiss" if dismiss else "form" if form else "prompt"
    # Measured before anything is typed, so a queue record of this send can only follow it.
    path = transcript.find_transcript(worker.get("session_id"), projects_root(ops))
    if not _prepare(worker, kind, text, action_id, records, transport=transport, reserve=reserve, lane=lane,
                    transcript_bytes=path.stat().st_size if path else None):
        if action_id not in registry.load()["actions"]:
            return {"id": action_id, "state": "relay_pending", "text": text}
        return reconcile_action(action_id, ops=ops, lane=lane)
    try:
        for step in steps:
            if step is _AWAIT_DISMISSAL:
                _await_dismissal(worker, ops)
            else:
                _step(action_id, ops, *step)
        change_worker(worker["worker_id"], "running", last_growth_at=time.time(), reason=None)
        action = reconcile_action(action_id, ops=ops, lane=lane)
        if action["status"] == "delivery_unknown":
            # A clean send takes Claude Code 0.1–19s to flush to its transcript; keep
            # status=delivery_unknown (no automatic retry) and let watch.py notify only if
            # it stays unconfirmed past its grace window.
            return _unknown(action_id, "Send returned; awaiting transcript confirmation (no automatic retry)",
                            notify=False)
        return action
    except (ActionError, OSError, TimeoutError) as exc:
        return _unknown(action_id, exc)


def nudge(name, *, ops=adapters, action_id=None, lane=None):
    worker = worker_named(name)
    lanes.check_worker_lane(worker, lane, error=ActionError)
    existing = _existing(action_id, worker, "nudge", NUDGE_TEXT, ops, lane=lane)
    if existing is not None:
        return existing
    if worker["state"] not in {"running", "stalled"}:
        raise ActionError(f"Cannot nudge a {worker['state']} worker")
    return _send(worker, "nudge", NUDGE_TEXT, ops=ops, action_id=action_id, lane=lane)


def resume(name, *, ops=adapters, action_id=None, lane=None):
    worker = worker_named(name)
    lanes.check_worker_lane(worker, lane, error=ActionError)
    existing = _existing(action_id, worker, "resume", RESUME_TEXT, ops, lane=lane)
    if existing is not None:
        return existing
    if worker["state"] == "quota_wait":
        return _send(worker, "resume", RESUME_TEXT, ops=ops, action_id=action_id, lane=lane)
    if worker["state"] != "lost" or not worker.get("session_id"):
        raise ActionError("Resume requires a lost worker with a session, or a quota wait")
    action_id = action_id or uuid.uuid4().hex
    if not _prepare(worker, "resume", RESUME_TEXT, action_id, records_for(worker, ops), reserve=True, lane=lane):
        return reconcile_action(action_id, ops=ops, lane=lane)
    try:
        # A worker from before letters gets its lane letter here; one that has it keeps it.
        doc = registry.update(lambda doc: lanes.ensure_letter(doc, doc["workers"][worker["worker_id"]]))
        worker = doc["workers"][worker["worker_id"]]
        config = doc["config"]
        # The lane's one recorded contact now, never the name stored at start: that coordinator may
        # have moved to another lane, or been renamed (it records the new name with `lane contact`).
        # Without exactly one, the note accepts no session messages.
        lane_contacts = {binding["contact"] for binding in doc["tab_bindings"].values()
                         if binding.get("lane") == worker.get("lane", "main") and binding.get("contact")}
        contact = next(iter(lane_contacts)) if len(lane_contacts) == 1 else None
        _step(action_id, ops, "agent", "start", worker["agent_name"], "--kind", "claude",
              "--pane", worker["pane_id"], "--", "--resume", worker["session_id"], *start.name_args(worker),
              "--model", start.AGENT_MODEL, "--permission-mode", config.get("permission_mode", start.DEFAULT_PERMISSION_MODE),
              "--append-system-prompt", start.launch_note(worker, contact))
        deadline = time.monotonic() + start.SESSION_TIMEOUT
        while True:
            agent = agent_info(worker, ops)
            session = (agent.get("agent_session") or {}).get("value")
            if session and transcript.find_transcript(session, projects_root(ops)):
                # This in-flight resume owns the new session; bind it before the
                # rotation releases unknown actions belonging to the old session.
                registry.update(lambda doc: doc["actions"][action_id].update(session_id=session))
                worker = refresh_session(worker, agent, lane=lane)
                break
            if time.monotonic() >= deadline:
                raise ActionError("Resume session could not be confirmed")
            time.sleep(start.POLL_INTERVAL)
        baseline = len(records_for(worker, ops))
        registry.update(lambda doc: doc["actions"][action_id].update(
            session_id=worker["session_id"], transcript_position=baseline))
        if agent_status(agent) == "blocked":
            def not_sent(doc):
                doc["actions"][action_id].update(
                    status="not_sent", reason="Resumed worker is asking a question; no prompt sent")
                current = doc["workers"][worker["worker_id"]]
                if current.get("pending_action_id") == action_id:
                    current.pop("pending_action_id")

            registry.update(not_sent)
            try:
                text = question_text(worker, ops, records_for(worker, ops))
            except (ActionError, OSError, TimeoutError):
                text = "Question text unavailable"
            change_worker(worker["worker_id"], "question", question_text=text)
            return {**registry.load()["actions"][action_id], "state": "question"}
        _step(action_id, ops, "agent", "prompt", worker["agent_name"], RESUME_TEXT)
        change_worker(worker["worker_id"], "running", last_growth_at=time.time(), reason=None)
        action = reconcile_action(action_id, ops=ops, lane=lane)
        return action if action["status"] == "delivered" else _unknown(action_id, "Resume delivery awaits transcript confirmation")
    except (ActionError, OSError, TimeoutError) as exc:
        # Keep the reserved slot: the relaunch may have succeeded despite timeout.
        return _unknown(action_id, exc)


_FRESH_BOUNDARIES = frozenset({"ended_without_proof", "done", "awaiting_merge"})
_FRESH_IDENTITY = ("agent_name", "workspace_id", "pane_id", "session_id")


def _handoff_hook():
    path = Path(__file__).resolve().parents[3] / "hooks" / "stage_context_guard.py"
    if not path.is_file():
        path = Path.home() / ".claude" / "hooks" / "stage_context_guard.py"
    spec = importlib.util.spec_from_file_location("stage_context_guard", path)
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    return hook


def _handoff_state_path(session):
    if not isinstance(session, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", session):
        raise ActionError("Worker session id is missing or invalid")
    root = Path(os.environ.get("HERDR_COORD_HANDOFFS", Path.home() / ".claude" / "handoffs")).resolve()
    return root / ".state" / f"{session}.json"


def _fresh_current(doc, worker, lane, *, closing=False):
    current = doc["workers"][worker["worker_id"]]
    lanes.check_worker_lane(current, lane, error=ActionError)
    if (current["state"] in {"cleaning", "cleaned"}
            or any(current.get(key) != worker.get(key) for key in _FRESH_IDENTITY)
            or not closing and (current.get("state_token") != worker.get("state_token")
                                or current["state"] != worker["state"])):
        raise ActionError("Worker identity or state changed during fresh")
    return current


# fresh needs only what the new session cannot work without: where verification stands and what
# stage comes next. ce-handoff chooses its own other sections, so the hook's other headings are
# asked for, not required (C3, C4, C5 hit refusals on them, 12-12 and 12-13).
_FRESH_REQUIRED_HEADINGS = ("Verification state", "Pending stage")


def _fresh_headings(hook):
    return [phrase for phrase in hook.HEADINGS if phrase in _FRESH_REQUIRED_HEADINGS]


def _missing_headings(hook, note):
    """The required headings the note lacks, matched as hook.note_is_complete matches them."""
    required = _fresh_headings(hook)
    try:
        text = Path(note).read_text(encoding="utf-8").replace("\u2019", "'")
    except OSError:
        return required
    found = [next(part for part in match.groups() if part is not None).casefold()
             for match in hook.MARKDOWN_HEADING.finditer(text)]
    return [phrase for phrase in required if not any(phrase.casefold() in heading for heading in found)]


def _prepare_fresh_note(worker, hook, path, lane):
    result = {}

    def prepare(doc):
        _fresh_current(doc, worker, lane)
        state = hook.read_state(path)
        if state.get("pending"):
            bound = state["pending"]["note_path"]
            missing = _missing_headings(hook, bound)
            detail = "This session already has a bound handoff note"
            if missing:
                detail += f"; relay the worker to rewrite it in place with every heading listed (missing: {', '.join(missing)})"
            result.update(state="refused", note_path=bound, headings=_fresh_headings(hook),
                          missing_headings=missing, detail=detail)
            return
        now = hook.utc_now()
        note = str(hook.new_note_path(path.parent.parent, path, worker["worktree_path"], worker["session_id"], now))
        state["pending"] = {"skill": "correction", "note_path": note, "refused_at": now.isoformat(timespec="seconds")}
        hook.write_state(path, state)
        result.update(state="prepared", note_path=note, headings=_fresh_headings(hook))

    registry.update(prepare)
    return result


def _rebind_newer_note(hook, state_path, note, resume_note):
    """Bind the session to the complete note its most recent resume command names.

    A refused fresh leaves the session bound to its note; a worker that keeps going and writes
    a second handoff in the same folder would otherwise be refused for naming the newer one.
    The newer note must sit beside the bound one, be complete, and not be bound by another session."""
    if not isinstance(note, str) or not resume_note or resume_note == note:
        return note
    newer = Path(resume_note)
    if newer.parent != Path(note).parent or _missing_headings(hook, newer):
        return note
    for other in state_path.parent.glob("*.json"):
        if other != state_path and (hook.read_state(other).get("pending") or {}).get("note_path") == str(newer):
            return note
    state = hook.read_state(state_path)
    state["pending"] = {**state["pending"], "note_path": str(newer)}
    hook.write_state(state_path, state)
    return str(newer)


def _fresh_command(worker, *args):
    try:
        return subprocess.run(args, cwd=worker["worktree_path"], capture_output=True, text=True,
                              timeout=start.COMMAND_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ActionError(f"Could not verify worktree with {' '.join(args)}: {exc}") from exc


def _fresh_unpushed_commits(worker):
    dirty = _fresh_command(worker, "git", "--no-optional-locks", "status", "--porcelain",
                           "--untracked-files=normal", "--ignore-submodules=none")
    if dirty.returncode or dirty.stdout.strip():
        raise ActionError("Fresh requires a clean worktree")
    ahead = _fresh_command(worker, "git", "rev-list", "--count", "@{upstream}..HEAD")
    return None if ahead.returncode else int(ahead.stdout)


def _fresh_pr(worker):
    pr = _fresh_command(worker, "gh", "pr", "view", "--json", "number,headRefOid,state")
    if pr.returncode:
        if re.search(r"no pull requests? found", pr.stderr, re.IGNORECASE):
            return None
        raise ActionError(f"Could not verify the branch's pull request: {pr.stderr.strip()}")
    fields = json.loads(pr.stdout)
    # A merged PR is recorded too: after a post-merge follow-up it must not prove the new session done.
    if fields["state"] in {"OPEN", "MERGED"}:
        return {"number": fields["number"], "head_sha": fields["headRefOid"]}
    return None


def _fresh_resume_note(records):
    for record in reversed(records):
        if record.get("isSidechain") or record.get("isMeta"):
            continue
        message = record.get("message", {})
        if record.get("type") == "assistant" and message.get("stop_reason") == "end_turn":
            text = "\n".join(block.get("text", "") for block in message.get("content", [])
                             if block.get("type") == "text")
            lines = text.strip().splitlines()
            if lines and lines[-1].strip() == "```":
                lines.pop()
            closing = lines[-1].strip().strip("`") if lines else ""
            match = re.fullmatch(r"/ce-handoff resume (.+\.md)", closing)
            if match:
                return match[1]
    return None


def _fresh_agent(identity, ops):
    agent = agent_info(identity, ops)
    if (agent.get("name"), agent.get("workspace_id"), agent.get("pane_id")) != (
            identity["agent_name"], identity["workspace_id"], identity["pane_id"]):
        raise ActionError(f"Could not verify the pane and workspace of {identity['agent_name']}")
    if identity.get("session_id") and (agent.get("agent_session") or {}).get("value") != identity["session_id"]:
        raise ActionError(f"Could not verify the session of {identity['agent_name']}")
    return agent


def _fresh_wait(probe, timeout, error):
    deadline = time.monotonic() + timeout
    while True:
        value = probe()
        if value:
            return value
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ActionError(error)
        time.sleep(min(start.POLL_INTERVAL, remaining))


def _launch_fresh(worker, action, ops):
    split = _call(ops, "pane", "split", worker["pane_id"], "--direction", "right", "--cwd", worker["worktree_path"])
    envelope = (split.data or {}).get("result", {})
    pane_id = (envelope.get("pane") or envelope).get("pane_id")
    if not isinstance(pane_id, str) or not pane_id or pane_id == worker["pane_id"]:
        raise ActionError("Fresh split did not return a distinct pane id")
    name = f"{worker['agent_name'][:25].rstrip('-')}-{action['id'][:6]}"
    identity = {"agent_name": name, "pane_id": pane_id, "workspace_id": worker["workspace_id"]}
    action_id = action["id"]
    registry.update(lambda doc: doc["actions"][action_id].update(new_agent=identity))
    launch = {**worker, **identity, "permission_mode": action["permission_mode"]}
    note = start.launch_note(launch, launch.get("coordinator_contact"))
    note += (" You are continuing a rotated worker, so after /ce-handoff resume reads the note, "
             "continue the task without asking for confirmation because your coordinator has confirmed.")
    _call(ops, *start.agent_start_args(launch, note))

    def new_session():
        try:
            return (_fresh_agent(identity, ops).get("agent_session") or {}).get("value")
        except ActionError:
            return None  # a just-started agent may not resolve yet; wait out the timeout

    session = _fresh_wait(new_session, start.SESSION_TIMEOUT, "Fresh session id could not be confirmed")
    _handoff_state_path(session)  # Validate before sending anything to this session.
    if session == worker["session_id"] or session in worker.get("session_history", []):
        raise ActionError("Fresh launch returned an existing session id")
    identity["session_id"] = session
    path = transcript.find_transcript(session, projects_root(ops))
    position = len(transcript.read_records(path)[0]) if path else 0
    registry.update(lambda doc: doc["actions"][action_id].update(
        new_agent=identity, session_id=session, transcript_position=position))
    return identity


def _finish_fresh(worker, action, hook, ops, lane, *, delivery_timeout):
    identity = action["new_agent"]

    def delivery_path():
        path = transcript.find_transcript(identity["session_id"], projects_root(ops))
        if path and _confirmed(action, transcript.read_records(path)[0]):
            return path

    path = _fresh_wait(delivery_path, delivery_timeout,
                       "Fresh resume delivery awaits confirmation in the new session's transcript")
    _fresh_agent(identity, ops)

    action_id = action["id"]

    def claim_close(doc):
        _raise_if_held(doc)
        current = _fresh_current(doc, worker, lane, closing=action.get("close_requested"))
        if current["fresh_action_id"] != action_id:
            raise ActionError("Fresh no longer owns the worker")
        doc["actions"][action_id]["close_requested"] = True

    def old_agent():
        return ops.herdr("agent", "get", worker["agent_name"], timeout=start.COMMAND_TIMEOUT)

    old = old_agent()
    if old.ok:
        agent = (old.data or {}).get("result", {}).get("agent", {})
        actual = (agent.get("name"), agent.get("workspace_id"), agent.get("pane_id"),
                  (agent.get("agent_session") or {}).get("value"))
        if actual != tuple(worker[key] for key in _FRESH_IDENTITY) or agent_status(agent) not in {"idle", "done"}:
            raise ActionError("Old agent identity or settled turn could not be verified before closing its pane")
    elif not (action.get("close_requested") and finish._missing(old, "agent")):
        raise ActionError(f"Could not verify the old agent before closing its pane: {finish._reason(old)}")

    state_path = _handoff_state_path(identity["session_id"])
    state = hook.read_state(state_path)
    if state.get("predecessor") != action["predecessor"]:
        state["predecessor"] = action["predecessor"]
        hook.write_state(state_path, state)
    registry.update(claim_close)
    if old.ok:
        closed = ops.herdr("pane", "close", worker["pane_id"], timeout=start.COMMAND_TIMEOUT)
        if not closed.ok and not finish._missing(closed, "pane"):
            raise ActionError(f"Could not close the old pane: {finish._reason(closed)}")
        _fresh_wait(lambda: finish._missing(old_agent(), "agent"), start.SESSION_TIMEOUT,
                    "Old agent exit could not be confirmed")

    def settle(doc, events):
        current = _fresh_current(doc, worker, lane, closing=True)
        now = time.time()
        _record_session(current, identity["session_id"], now)
        current.update(identity, state="running", state_token=uuid.uuid4().hex, last_change=now,
                       transcript_path=str(path), reason=None)
        current.pop("fresh_action_id")
        current.pop("fresh_from_pr", None)
        if action.get("fresh_from_pr"):
            current["fresh_from_pr"] = action["fresh_from_pr"]
        recorded = doc["actions"][action_id]
        recorded.update(status="delivered", reason=None)
        events.append(("session_changed", {"worker_id": worker["worker_id"], "session_id": identity["session_id"],
                                          "session_history": list(current["session_history"])}))
        events.append(("worker_state", dict(current)))

    return registry.update_with_events(settle)["actions"][action_id]


def _clear_failed_fresh(worker, action, ops, lane):
    """Close a failed rotation's new pane, which was never sent the resume, and release the worker.

    Only a failed action is cleared: it either never reached the prompt step or herdr refused it,
    so the new session holds nothing. Clearing it lets fresh run again without a third session."""
    new_session = (action.get("new_agent") or {}).get("session_id")
    path = transcript.find_transcript(new_session, projects_root(ops)) if new_session else None
    if path and _confirmed(action, transcript.read_records(path)[0]):
        # The resume landed; a later step failed. Clearing would start another session and resend it.
        raise ActionError(f"The failed rotation's session {new_session} already received the resume; "
                          "close one of the two sessions by hand")
    orphan = (action.get("new_agent") or {}).get("pane_id")
    if orphan and orphan != worker.get("pane_id"):
        closed = ops.herdr("pane", "close", orphan, timeout=start.COMMAND_TIMEOUT)
        if not closed.ok and not finish._missing(closed, "pane"):
            raise ActionError(f"Could not close the failed rotation's pane {orphan}: {finish._reason(closed)}")

    def clear(doc):
        current = _fresh_current(doc, worker, lane)
        if current.get("fresh_action_id") == action["id"]:
            current.pop("fresh_action_id")

    return registry.update(clear)["workers"][worker["worker_id"]]


def fresh(name, *, prepare=False, reason=None, state_token=None, ops=adapters, lane=None):
    doc = registry.load()
    issue = str(name).lstrip("#")
    if issue.isdecimal():
        matches = [row for row in doc["workers"].values() if str(row.get("issue")) == issue and row["state"] != "cleaned"]
        if len(matches) != 1:
            raise ActionError(f"Expected one registered worker for issue {issue}")
        worker = matches[0]
    else:
        worker = worker_named(name, doc)
    lanes.check_worker_lane(worker, lane, error=ActionError)
    if state_token is not None and state_token != worker.get("state_token"):
        raise ActionError("Stale fresh state token")
    try:
        hook = _handoff_hook()
        state_path = _handoff_state_path(worker.get("session_id"))
        if prepare:
            return _prepare_fresh_note(worker, hook, state_path, lane)
        _raise_if_held(doc)
        action = doc["actions"].get(worker.get("fresh_action_id"))
        if action is not None and action["status"] == "failed":
            worker = _clear_failed_fresh(worker, action, ops, lane)
            doc, action = registry.load(), None
        if action is None:
            if worker["state"] not in _FRESH_BOUNDARIES:
                raise ActionError(f"Fresh requires a settled stage boundary. Worker is {worker['state']}")
            if not worker.get("state_token"):
                raise ActionError("The settled worker has no state token to claim")
            pending = hook.read_state(state_path).get("pending")
            if not pending:
                raise ActionError("No handoff note is bound to this session. Use fresh --prepare before relaying a correction")
            note = pending.get("note_path") if isinstance(pending, dict) else None
            path = transcript.find_transcript(worker["session_id"], projects_root(ops))
            resume_note = _fresh_resume_note(transcript.read_records(path)[0]) if path else None
            note = _rebind_newer_note(hook, state_path, note, resume_note)
            missing = _missing_headings(hook, note) if isinstance(note, str) else _fresh_headings(hook)
            if missing:
                raise ActionError(f"Handoff note is missing or lacks the required headings: {note}. "
                                  f"Relay the worker to rewrite it in place with these headings: {', '.join(missing)}")
            if resume_note != note:
                raise ActionError("The session's most recent resume command must name its bound handoff note")
            action = {"id": uuid.uuid4().hex, "worker_id": worker["worker_id"], "kind": "fresh",
                      "text": f"/ce-handoff resume {note}", "state_token": worker["state_token"], "session_id": worker["session_id"],
                      "transport": "prompt", "status": "delivery_unknown", "created_at": time.time(), "steps_sent": [],
                      "predecessor": {"session_id": worker["session_id"], "transcript_path": str(path)},
                      "old_agent": {key: worker[key] for key in _FRESH_IDENTITY},
                      "permission_mode": worker.get("permission_mode") or doc["config"].get("permission_mode", start.DEFAULT_PERMISSION_MODE)}
            action["unpushed_commits"] = _fresh_unpushed_commits(worker)
            pr = _fresh_pr(worker)
            if pr:
                action["fresh_from_pr"] = pr
            if reason is not None:
                action["rotation_reason"] = reason
            if agent_status(_fresh_agent(worker, ops)) not in {"idle", "done"}:
                raise ActionError("The old agent is still active")
    except (OSError, TimeoutError) as exc:
        raise ActionError(str(exc)) from exc

    action_id = action["id"]
    launching = worker.get("fresh_action_id") is None

    def claim(doc, events):
        _raise_if_held(doc)
        current = _fresh_current(doc, worker, lane, closing=action.get("close_requested"))
        if current.get("fresh_action_id") != worker.get("fresh_action_id"):
            raise ActionError("The worker's fresh action has changed")
        if launching:
            if doc["actions"].get(current.get("pending_action_id"), {}).get("status") == "delivery_unknown":
                raise ActionError("Previous action delivery is unknown")
            doc["actions"][action_id] = dict(action)
            current["fresh_action_id"] = action_id
            events.append(("action_recorded", action))
        recorded = doc["actions"][action_id]
        if (any(current.get(key) != recorded["old_agent"][key] for key in _FRESH_IDENTITY)
                or not recorded.get("close_requested") and (
                    current.get("state_token") != recorded["state_token"] or current["state"] not in _FRESH_BOUNDARIES)):
            raise ActionError("The predecessor's stage boundary has changed")
        if lanes.claim_owner_alive(recorded.get("fresh_owner")):
            raise ActionError("Fresh is already in progress")
        recorded["fresh_owner"] = start._start_owner()

    action = registry.update_with_events(claim)["actions"][action_id]
    try:
        if launching:
            identity = _launch_fresh(worker, action, ops)
            _fresh_current(registry.load(), worker, lane)
            _step(action_id, ops, "agent", "prompt", identity["agent_name"], action["text"])
            action = registry.load()["actions"][action_id]
        elif not action.get("last_send"):
            raise _NotSent("Fresh launch was interrupted before the resume prompt was attempted")
        result = _finish_fresh(worker, action, hook, ops, lane,
                               delivery_timeout=start.DELIVERY_TIMEOUT if launching else 0)
    except (ValueError, OSError, TimeoutError) as exc:
        recorded = registry.load()["actions"][action_id]
        result = _unknown(action_id, exc) if recorded.get("last_send") else _failed(action_id, exc)
    finally:
        registry.update(lambda doc: doc["actions"][action_id].pop("fresh_owner", None))
    return {**{key: value for key, value in result.items() if key != "fresh_owner"}, "state": result["status"]}


# Producer capture: tests/fixtures/herdr-agent-read-tabbed-form.txt (norm-308, 2026-10-09).
_TAB_BAR = re.compile(r"(?m)^\s*←.*\bSubmit\b.*→\s*$")
_CHECKBOX = re.compile(r"(?m)^\s*[>❯]?\s*\d+[.)]\s*\[[ ✔xX]\]")


def _live_form(screen):
    """The open form is drawn between the pane's last two full-width rules; older output sits above."""
    lines = screen.splitlines()
    rules = [index for index, line in enumerate(lines) if len(line.strip()) >= 20 and set(line.strip()) == {"─"}]
    # Without two rules the form's extent is unknown, so check the whole pane (refusing errs safe).
    return "\n".join(lines[rules[-2]:]) if len(rules) >= 2 else screen


def _refuse_compound_screen(screen):
    """The pane shows a tab bar (several questions) or checkboxes (multi-select)."""
    form = _live_form(screen)
    kinds = [name for name, pattern in (("several question tabs", _TAB_BAR),
                                        ("multi-select checkboxes", _CHECKBOX)) if pattern.search(form)]
    if kinds:
        raise ActionError(
            f"The worker's form shows {' and '.join(kinds)}. A relay sends one key and would answer "
            "only the focused tab, so nothing was sent. Relay again with --dismiss-form to close the "
            "form and send the answer as a prompt."
        )


def _refuse_compound_form(records):
    """A relay sends one option key, which answers only the focused tab of a form."""
    questions = transcript.open_form_questions(records)
    multi = [q.get("header") or q.get("question") for q in questions if q.get("multiSelect")]
    if len(questions) > 1 or multi:
        headers = ", ".join(str(q.get("header") or q.get("question")) for q in questions)
        detail = f"; multi-select: {', '.join(map(str, multi))}" if multi else ""
        raise ActionError(
            f"This form has {len(questions)} question(s) ({headers}){detail}. A relay sends one key and "
            "would answer only the focused tab, so nothing was sent. Relay again with --dismiss-form to "
            "close the form and send the answer as a prompt."
        )


def record_decision(name, recommendation, *, kind="product", lane=None, now=None):
    if kind not in DECISION_KINDS:
        raise ActionError(f"Unknown decision kind: {kind}")
    worker = worker_named(name, registry.load())
    lanes.check_worker_lane(worker, lane, error=ActionError)
    if not recommendation.strip():
        raise ActionError("Decision recommendation must not be empty")
    if worker["state"] not in DECISION_WAITING_STATES:
        raise ActionError(f"Worker {name} is {worker['state']}, not waiting on a decision")
    timestamp = time.time() if now is None else now

    def record(doc, events):
        current = worker_named(name, doc)
        lanes.check_worker_lane(current, lane, error=ActionError)
        if current["state"] not in DECISION_WAITING_STATES:
            raise ActionError(f"Worker {name} is {current['state']}, not waiting on a decision")
        current["drew_decision"] = {"recommendation": recommendation, "since": timestamp,
                                    "state_token": current.get("state_token"), "kind": kind}

    registry.update_with_events(record)
    return {"state": "recorded", "worker": worker["agent_name"], "since": timestamp, "kind": kind}


def queued_parts(worker):
    """The relays waiting for this worker's next turn boundary, oldest first."""
    return list((worker.get("queued_relay") or {}).get("parts", []))


def queued_text(parts):
    """Queued relays go in as one prompt, in the order they were relayed."""
    return QUEUE_SEPARATOR.join(part["text"] for part in parts)


def _consume_queue(worker, action):
    """Hand the queued relays an action carries over to it, under the lock that records it.

    From then on the action's own status (delivered, unknown, failed) tracks them. A relay
    queued while this send was being prepared is not in its text, so it stays queued, under a
    fresh id, for the next turn boundary.
    """
    queue = worker.get("queued_relay")
    if not queue or queue.get("action_id") != action["id"]:
        return
    parts = queue["parts"]
    taken = next((count for count in range(len(parts), 0, -1)
                  if queued_text(parts[:count]) == action["text"]), 0)
    action["queued_parts"] = parts[:taken]  # restored if the send fails before any step lands
    action["queued_part_ids"] = [id_ for part in parts[:taken] for id_ in (part["id"], *part.get("aliases", ()))]
    if parts[taken:]:
        worker["queued_relay"] = {"action_id": uuid.uuid4().hex, "parts": parts[taken:]}
    else:
        worker.pop("queued_relay")


def _queues(worker):
    """A relay now waits for the next turn boundary: the worker is mid-turn, or earlier relays
    still wait for it (so a new one never overtakes them)."""
    return (worker["state"] in BUSY_STATES
            or (bool(queued_parts(worker)) and worker["state"] in QUEUE_DELIVERY_STATES | {"relay_pending"}))


def _queue_relay(worker, text, *, action_id, lane):
    """Keep a relay on the worker's record until the watcher sends it at a turn boundary."""
    result = {}

    def queue(doc, events):
        current = doc["workers"][worker["worker_id"]]
        lanes.check_worker_lane(current, lane, error=ActionError)
        if action_id is not None:
            # A replay of a queued relay the watcher has since sent returns that send.
            sent = next((action for action in doc["actions"].values()
                         if action_id in action.get("queued_part_ids", ())
                         and not action.get("requeued")), None)
            if sent is not None:
                if sent["worker_id"] != current["worker_id"]:
                    raise ActionError("Action id already belongs to a different request")
                result.update(sent)
                return
        if not _queues(current):
            raise ActionError(f"The worker became {current['state']} before the relay was queued; "
                              "read its state and relay again")
        queue = current.setdefault("queued_relay", {"action_id": uuid.uuid4().hex, "parts": []})
        part = next((part for part in queue["parts"] if action_id is not None
                     and action_id in (part["id"], *part.get("aliases", ()))), None)
        if part is not None and part["text"] != text:
            raise ActionError("Action id already belongs to a different request")
        # The same words relayed again before they went in are one relay, not two; the second id
        # is kept as an alias so its replay after delivery finds the send too.
        if part is None:
            part = next((part for part in queue["parts"] if part["text"] == text), None)
            if part is not None and action_id is not None and action_id != part["id"]:
                part.setdefault("aliases", []).append(action_id)
        if part is None:
            part = {"id": action_id or uuid.uuid4().hex, "text": text, "queued_at": time.time()}
            queue["parts"].append(part)
            events.append(("relay_queued", {"worker_id": current["worker_id"],
                                            "agent_name": current.get("agent_name"), "id": part["id"],
                                            "position": len(queue["parts"]), "text": text,
                                            "worker_state": current["state"]}))
        held = " Workers are held: they go in after Drew runs go." if doc["holds"] else ""
        result.update(state="queued", id=part["id"], worker=current.get("agent_name"),
                      worker_state=current["state"], position=queue["parts"].index(part) + 1,
                      queued=len(queue["parts"]),
                      detail=(f"The worker is {current['state']}, so nothing was typed. The relay is kept and "
                              "the watcher sends every queued relay, in order, as one prompt when the worker's "
                              f"turn ends.{held} Do not relay it again."))

    registry.update_with_events(queue)
    return result


def _typed_since_queued(parts, records):
    """Ids of queued parts whose exact words were typed into the pane as a prompt after they were
    queued (c5-planning-broad-brush, 2026-12-01: sends were refused behind an unknown relay, so the
    coordinator typed the words by hand, as SKILL.md's delivery_unknown row says; sending the queued
    copy as well would deliver them twice). A record with no timestamp proves nothing.
    Claude Code stamps records to the millisecond, so the queue time is cut to its millisecond
    before comparing: words typed in the same millisecond they were queued count as after."""
    typed = set()
    for record in records:
        texts = _prompt_texts(record)
        written = _record_time(record)
        if (not texts or written is None or record.get("isMeta") or transcript._is_notice(record)):
            continue
        for part in parts:
            if (isinstance(part.get("queued_at"), (int, float))
                    and written >= _to_whole_millisecond(part["queued_at"])
                    and any(_prompt_matches(candidate, part["text"]) for candidate in texts)):
                typed.add(part["id"])
    return typed


def _drop_typed_parts(worker_id, queue, typed):
    """Take parts already typed by hand off the queue, under the lock, and say so in an event.
    A queue changed since it was read is left alone; deliver_queued then finds a typed part still
    queued and sends nothing this poll."""
    def drop(doc, events):
        current = doc["workers"].get(worker_id)
        live = (current or {}).get("queued_relay")
        if not live or live.get("action_id") != queue["action_id"]:
            return
        dropped = [part for part in live["parts"] if part["id"] in typed]
        if not dropped:
            return
        kept = [part for part in live["parts"] if part["id"] not in typed]
        if kept:
            current["queued_relay"] = {"action_id": uuid.uuid4().hex, "parts": kept}
        else:
            current.pop("queued_relay")
        events.append(("queued_relay_already_typed", {
            "worker_id": worker_id, "agent_name": current.get("agent_name"),
            "ids": [part["id"] for part in dropped], "texts": [part["text"] for part in dropped],
            "remaining": len(kept)}))

    registry.update_with_events(drop)


def deliver_queued(worker_id, *, ops=adapters):
    """The watcher's send of a settled worker's queued relays, through the recorded relay path."""
    worker = registry.load()["workers"][worker_id]
    queue = worker.get("queued_relay")
    if not queue or not queue.get("parts") or worker["state"] not in QUEUE_DELIVERY_STATES:
        return None
    typed = _typed_since_queued(queue["parts"], records_for(worker, ops))
    if typed:
        _drop_typed_parts(worker_id, queue, typed)
        worker = registry.load()["workers"].get(worker_id) or {}
        queue = worker.get("queued_relay")
        if (not queue or not queue.get("parts") or worker.get("state") not in QUEUE_DELIVERY_STATES
                or any(part["id"] in typed for part in queue["parts"])):
            return None  # nothing left, or the drop did not take: the next poll looks again
    return relay(worker_id, queued_text(queue["parts"]), state_token=worker.get("state_token"), ops=ops,
                 action_id=queue["action_id"], _queued=True)


def relay(name, text, *, state_token, ops=adapters, action_id=None, dismiss_form=False, lane=None,
          _queued=False):
    doc = registry.load()
    worker = worker_named(name, doc)
    lanes.check_worker_lane(worker, lane, error=ActionError)
    if not text:
        raise ActionError("Relay text must not be empty")
    if not isinstance(state_token, str) or not state_token:
        raise ActionError("Relay state token must not be empty")
    if (worker["state"] in {"question", "ended_without_proof", "relay_pending", "waiting_background", "done", "awaiting_merge"}
            and state_token != worker.get("state_token")):
        raise ActionError("Stale relay replay: the worker's question or state has changed")
    recorded = doc["actions"].get(action_id)
    if recorded is not None:
        if recorded.get("state_token") != state_token:
            raise ActionError("Action id already belongs to a different request")
    elif not _queued:
        # The token identifies the question even after delivery changes worker state.
        for action in doc["actions"].values():
            # A requeued send's words wait on the queue again; the relay joins them there.
            if (action.get("kind") == "relay" and not action.get("requeued")
                    and (action["worker_id"], action["text"], action.get("state_token")) == (
                        worker["worker_id"], text, state_token)):
                action_id = action["id"]
                break
        else:
            request = worker.get("relay_request", {})
            if ((request.get("state_token"), request.get("text")) == (state_token, text)
                    and not doc["actions"].get(request.get("action_id"), {}).get("requeued")):
                action_id = request["action_id"]
    existing = _existing(action_id, worker, "relay", text, ops, lane=lane)
    if existing is not None:
        return existing
    if dismiss_form and worker["state"] != "question":
        raise ActionError(f"Only an open question form can be dismissed; the worker is {worker['state']}")
    # The relay a slot-waiting worker already holds is sent, never queued behind itself.
    held_request = action_id is not None and action_id == (worker.get("relay_request") or {}).get("action_id")
    if not _queued and not held_request and _queues(worker):
        return _queue_relay(worker, text, action_id=action_id, lane=lane)
    if worker["state"] == "question" and not dismiss_form:
        _refuse_compound_form(records_for(worker, ops))
    # A waiting_background worker is idle at its prompt while its own background work runs.
    # A done or awaiting_merge worker can be reopened with a follow-up; like ended_without_proof
    # it needs a free slot (or waits as relay_pending) and returns to running, so cleanup skips it.
    if worker["state"] not in {"question", "ended_without_proof", "relay_pending", "waiting_background", "done", "awaiting_merge"}:
        raise ActionError(f"Cannot relay to a {worker['state']} worker")
    _assert_no_hold()
    action_id = action_id or uuid.uuid4().hex
    claim = uuid.uuid4().hex
    kept = {}

    def remember(doc, events):
        nonlocal action_id
        current = doc["workers"][worker["worker_id"]]
        lanes.check_worker_lane(current, lane, error=ActionError)
        if (doc["holds"] or current["state"] != worker["state"]
                or current.get("state_token") != worker.get("state_token")):
            raise ActionError("Worker state or holds changed before relay")
        previous = current.get("relay_request")
        if previous and (previous["state_token"], previous["text"]) == (state_token, text):
            action_id = previous["action_id"]
        if (previous and previous["action_id"] == action_id
                and previous["state_token"] != current.get("state_token")):
            raise ActionError("Stale relay replay: the worker's question or state has changed")
        if current["state"] == "relay_pending" and previous and previous["action_id"] != action_id:
            raise ActionError("A relay is already waiting for a slot")
        # Read under the same lock as the writes below, so a refusal restores exactly these.
        kept.clear()
        kept.update({key: copy.deepcopy(current[key]) for key in REMEMBERED + ("state", "last_change", "state_token")
                     if key in current})
        if current["state"] in {"done", "awaiting_merge"}:
            # GitHub reports createdAt in whole seconds; floor and allow one second of slack.
            current.update(reopened_at=float(int(time.time()) - 1), reopen_action_id=action_id)
        # The claim tells this call's request from a concurrent relay's, even one with the same id.
        current["relay_request"] = {"action_id": action_id, "text": text, "state_token": current.get("state_token"),
                                    "claim": claim}
        # question and waiting_background workers already hold their slot.
        if (not current.get("adhoc") and current["state"] not in {"question", "waiting_background"}
                and not start._has_slot(doc)):
            if current["state"] != "relay_pending":
                current.update(state="relay_pending", last_change=time.time())
                events.append(("worker_state", dict(current)))

    doc = registry.update_with_events(remember)
    worker = doc["workers"][worker["worker_id"]]
    if worker["state"] == "relay_pending" and not worker.get("adhoc") and not start._has_slot(doc):
        return {"id": action_id, "state": "relay_pending", "text": text}
    try:
        return _send(worker, "relay", text, ops=ops, action_id=action_id,
                     reserve=worker["state"] not in {"question", "waiting_background"},
                     form=worker["state"] == "question", dismiss=dismiss_form, lane=lane)
    except Exception:
        # Any exception out of _send before _prepare recorded the action typed nothing.
        _forget_refused(worker["worker_id"], action_id, claim, text, kept)
        raise


# What remember writes for a relay before _send can still refuse it.
REMEMBERED = ("relay_request", "reopened_at", "reopen_action_id")


def _forget_refused(worker_id, action_id, claim, text, kept):
    """A refused relay leaves nothing behind: once _send refuses before recording an action, the
    worker gets back what remember replaced (c9 website acquisition, 2026-12-04: a refused probe
    stayed as the worker's relay_request)."""
    def restore(doc, events):
        current = doc["workers"][worker_id]
        if (current.get("relay_request") or {}).get("claim") != claim:
            return  # another relay has replaced this one's request since
        recorded = doc["actions"].get(action_id)
        if recorded is not None and (recorded["worker_id"], recorded["kind"], recorded["text"]) == (
                worker_id, "relay", text):
            return  # recorded, so it may have been typed: never erase it
        for key in REMEMBERED:
            current.pop(key, None)
        current.update({key: copy.deepcopy(kept[key]) for key in REMEMBERED if key in kept})
        # Undo only the relay_pending this call set; a state the watcher has moved on is its own.
        if (current["state"] == "relay_pending" != kept["state"]
                and current.get("state_token") == kept.get("state_token")):
            current.update(state=kept["state"], last_change=kept.get("last_change"))
            events.append(("worker_state", dict(current)))

    registry.update_with_events(restore)


def _handoff_ready(doc, worker):
    if worker.get("state") in {"cleaning", "cleaned"} or worker.get("cleanup_from"):
        raise ActionError("Worker has a cleanup claim or is already cleaned")
    # Only a start in progress acts on the worker; a failed or interrupted start's owner (often
    # the long-lived watcher) stays alive but no longer runs its phases.
    if worker.get("state") == "starting" and lanes.claim_owner_alive(worker.get("start_owner")):
        raise ActionError("Worker start is still in progress; handoff refused")
    for key in ("action_id", "pending_action_id", "fresh_action_id"):
        pending = doc["actions"].get(worker.get(key), {})
        if pending.get("status") == "delivery_unknown":
            raise ActionError("Previous action delivery is unknown; handoff refused")
    request = worker.get("relay_request")
    if request and doc["actions"].get(request.get("action_id"), {}).get("status") not in {
            "delivered", "confirmed", "failed", "superseded"}:
        raise ActionError("Worker has a relay_request; handoff refused")


def handoff(name, target, *, lane="main", ops=adapters):
    """Claim a worker across its idempotent workspace or tab rename and locked lane commit."""
    snapshot = lanes.read_snapshot(caller_pane_id=os.environ.get("HERDR_PANE_ID"), ops=ops)
    session_names = lanes.claude_session_names()
    claim = {"owner": start._start_owner(), "target": target}  # gains the reserved letter
    claimed = []
    warnings = []
    target_details = {}
    target_tag = None

    def claim_handoff(doc):
        nonlocal target_tag
        current = worker_named(name, doc)
        lanes.check_worker_lane(current, lane, error=ActionError)
        if target not in doc["lanes"]:
            raise ActionError(f"Unknown lane: {target}")
        if target == lane:
            raise ActionError(f"Worker is already in the same lane: {lane}")
        _handoff_ready(doc, current)
        owner = None
        if snapshot is not None:
            owner = next((binding for binding in doc["tab_bindings"].values()
                          if binding["lane"] == target and lanes.owner_live(binding["controller"], snapshot)), None)
            if owner is None:
                warnings.append(f"target lane {target} has no live coordinator; its unattended alert will fire")
            elif owner.get("contact"):
                target_details["target_contact"] = owner["contact"]
                current_name = lanes.contact_stale(owner, session_names)
                if current_name is not None:
                    target_details["target_contact_stale"] = current_name
        target_tag = lanes.coordinator_tag(owner.get("label_seen") if owner else None,
                                           target, current["repo_path"])
        # Reserved in the claim, so no start in the receiving lane takes it before the commit.
        claim["letter"] = lanes.next_letter(doc, target, exclude=current["worker_id"])
        current["handoff_claim"] = claim
        claimed.append(dict(current))

    registry.update(claim_handoff)
    worker = claimed[0]
    worker_id = worker["worker_id"]

    def release_handoff(doc):
        current = doc["workers"][worker_id]
        if current.get("handoff_claim") == claim:
            current.pop("handoff_claim")

    def commit_handoff(doc, events):
        current = doc["workers"][worker_id]
        if current.get("lane", "main") != lane:
            raise ActionError(f"Worker {name} is owned by lane {current.get('lane', 'main')}")
        if current.get("handoff_claim") != claim:
            raise ActionError("Worker handoff claim changed before commit")
        if target not in doc["lanes"]:
            raise ActionError(f"Unknown lane: {target}")
        _handoff_ready(doc, current)
        current["lane"] = target
        current["label_tag"] = target_tag
        current["letter"] = claim["letter"]
        current["coordinator_contact"] = target_details.get("target_contact")
        current.pop("handoff_claim")
        events.append(("worker_handoff", {**current, "from_lane": lane, "to_lane": target}))

    restore_label = False
    try:
        # Our live claim excludes other user mutations while KTD9 refreshes herdr ids.
        agent = agent_info(worker, ops)
        workspace_id = agent.get("workspace_id")
        if not isinstance(workspace_id, str) or not workspace_id.strip():
            raise ActionError("herdr returned no current workspace id to rename")
        worker = refresh_session(worker, agent)
        # Recomputed, so a worker labelled before short labels is restored in the new style.
        source_label = lanes.workspace_label(worker["repo_path"], lane, worker["issue"],
                                             worker.get("title", ""), tag=worker.get("label_tag"),
                                             letter=worker.get("letter"))
        target_label = lanes.workspace_label(worker["repo_path"], target, worker["issue"],
                                             worker.get("title", ""), tag=target_tag, letter=claim["letter"])
        if finish._own_worktree_workspace(worker, ops):
            rename_kind, rename_id = "workspace", workspace_id
            current_label = lanes._workspace(ops, workspace_id)["label"]
        else:
            rename_kind, rename_id = "tab", agent.get("tab_id")
            if not isinstance(rename_id, str) or not rename_id.strip():
                raise ActionError("herdr returned no current tab id to rename")
            result = _call(ops, "tab", "get", rename_id)
            current_label = ((result.data or {}).get("result", {}).get("tab") or {}).get("label")
            if not isinstance(current_label, str):
                raise ActionError("herdr returned no current tab label")
        # A failed rename reply can still mean herdr applied it. An already-renamed object
        # from an earlier crash also needs restoring if this attempt cannot commit.
        restore_label = True
        if current_label != target_label:
            _call(ops, rename_kind, "rename", rename_id, target_label)
        registry.update_with_events(commit_handoff)
    except Exception as exc:
        # The commit is journaled before the registry replace, so a failure after that point is
        # still a committed handoff: keep the target label rather than undo half of it.
        try:
            committed = registry.load()["workers"][worker_id].get("lane") == target
        except (OSError, ValueError):
            committed = False
        if committed:
            registry.update(release_handoff)
            return {"state": "handed_off", "worker_id": worker_id, "from_lane": lane,
                    "to_lane": target, "workspace_label": target_label, **target_details,
                    "warning": "; ".join([str(exc), *warnings])}
        rollback_error = None
        try:
            if restore_label:
                _call(ops, rename_kind, "rename", rename_id, source_label)
        except Exception as rollback:
            rollback_error = str(rollback)
        finally:
            registry.update(release_handoff)
        detail = str(exc)
        if rollback_error:
            detail += (f"; could not restore source label {source_label!r} from target label "
                       f"{target_label!r}: {rollback_error}")
        raise ActionError(detail) from exc
    result = {"state": "handed_off", "worker_id": worker_id, "from_lane": lane,
              "to_lane": target, "workspace_label": target_label, **target_details}
    queued = len(queued_parts(registry.load()["workers"][worker_id]))
    if queued:
        # They travel with the worker; the watcher still sends them at its next turn boundary.
        result["queued_relays"] = queued
    if warnings:
        result["warning"] = "; ".join(warnings)
    return result


def message(target, text, *, lane="main", controller=None, ops=adapters):
    """Send a durable, agent-agnostic message to another live coordinator lane.

    Routes a `lane_message` event solely to `target`, waking its `follow --wake` regardless of
    which agent (Claude, Antigravity, Codex, ...) runs in either lane. Refuses a lane whose
    coordinator is known to be absent so closed lanes are never wedged with ownerless events.
    """
    import watch

    if not isinstance(text, str) or not text.strip():
        raise ActionError("Message text must not be empty")
    body = text.strip()
    snapshot = lanes.read_snapshot(caller_pane_id=os.environ.get("HERDR_PANE_ID"), ops=ops)
    recipient_live = None
    warnings = []

    def send(doc, events):
        nonlocal recipient_live
        if target not in doc["lanes"]:
            raise ActionError(f"Unknown lane: {target}")
        if target == lane:
            raise ActionError(f"Cannot message your own lane: {lane}")
        if snapshot is not None:
            owner = next((binding for binding in doc["tab_bindings"].values()
                          if binding["lane"] == target and lanes.owner_live(binding["controller"], snapshot)), None)
            if owner is None:
                raise ActionError(f"Target lane {target} has no live coordinator; open its tab first")
            recipient_live = True
        else:
            warnings.append("herdr snapshot unavailable; recipient liveness could not be verified")
        payload = {"from_lane": lane, "to_lane": target, "text": body}
        if isinstance(controller, dict) and isinstance(controller.get("agent"), str) and controller["agent"].strip():
            payload["from_agent"] = controller["agent"].strip()
        events.append(("lane_message", payload))

    doc = registry.update_with_events(send, caller_lane=lane)
    recipient_follow = watch.follower_alive(target, doc["lanes"][target].get("follow_lease"))
    if not recipient_follow:
        warnings.append(f"target lane {target} has no live follow; message is queued until its coordinator follows")
    result = {
        "state": "sent",
        "seq": doc["event_seq"],
        "from_lane": lane,
        "to_lane": target,
        "recipient_follow": recipient_follow,
    }
    if recipient_live is not None:
        result["recipient_live"] = recipient_live
    if warnings:
        result["warning"] = "; ".join(warnings)
    return result


def _queue_slug(text):
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:40] or "decision"


def queue_add(title, recommendation, *, kind="product", detail=None, source=None,
              item_id=None, agent=None, lane="main", now=None):
    """Add or update a standalone decision item waiting on Drew in the decision queue.

    Unlike `record_decision` (which attaches to one worker's settled turn), a queued decision
    represents any executive, cross-lane, merge, Wyrd, or operational call surfaced to Drew in
    `status` and the Insight panel until explicitly resolved with `queue_resolve`.
    """
    if kind not in QUEUE_DECISION_KINDS:
        raise ActionError(f"Unknown decision kind {kind!r}; expected one of: {', '.join(sorted(QUEUE_DECISION_KINDS))}")
    if not isinstance(title, str) or not title.strip():
        raise ActionError("Decision title must not be empty")
    if not isinstance(recommendation, str) or not recommendation.strip():
        raise ActionError("Decision recommendation must not be empty")
    clean_title = lanes.strip_control(title.strip(), 160)
    clean_rec = lanes.strip_control(recommendation.strip(), 500)
    clean_detail = lanes.strip_control(detail.strip(), 1000) if isinstance(detail, str) and detail.strip() else None
    clean_source = lanes.strip_control(source.strip(), 60) if isinstance(source, str) and source.strip() else None
    clean_agent = lanes.strip_control(agent.strip(), 120) if isinstance(agent, str) and agent.strip() else None
    explicit_id = None
    if item_id is not None:
        if not isinstance(item_id, str) or not item_id.strip():
            raise ActionError("Decision id must not be empty")
        explicit_id = re.sub(r"[^a-zA-Z0-9._-]+", "-", item_id.strip()).strip("-")[:64]
        if not explicit_id:
            raise ActionError(f"Invalid decision id: {item_id!r}")
    timestamp = time.time() if now is None else now
    outcome = {}

    def mutate(doc):
        queue = doc.setdefault("decision_queue", {})
        if explicit_id is not None:
            key = explicit_id
            existing = queue.get(key)
        else:
            base = _queue_slug(clean_title)
            key = base
            if key in queue:
                key = f"{base}-{uuid.uuid4().hex[:4]}"
            existing = None
        since = existing.get("since", timestamp) if isinstance(existing, dict) else timestamp
        entry = {
            "id": key,
            "lane": lane,
            "kind": kind,
            "title": clean_title,
            "recommendation": clean_rec,
            "since": since,
            "updated_at": timestamp,
        }
        if clean_detail:
            entry["detail"] = clean_detail
        if clean_source:
            entry["source"] = clean_source
        if clean_agent:
            entry["agent"] = clean_agent
        queue[key] = entry
        outcome["state"] = "updated" if existing is not None else "queued"
        outcome["item"] = dict(entry)

    registry.update(mutate)
    return outcome


def queue_resolve(item_id, *, lane=None):
    """Remove a resolved decision item from the decision queue."""
    if not isinstance(item_id, str) or not item_id.strip():
        raise ActionError("Decision id must not be empty")
    key = item_id.strip()
    removed = {}

    def mutate(doc):
        queue = doc.get("decision_queue") or {}
        if key not in queue:
            raise ActionError(f"No queued decision with id {key!r}")
        item = queue[key]
        wyrd_lane = (doc.get("config") or {}).get("wyrd_lane")
        if lane is not None and item.get("lane", "main") != lane and lane != wyrd_lane:
            raise ActionError(f"Queued decision {key!r} belongs to lane {item.get('lane', 'main')!r}, not {lane!r}")
        removed["item"] = dict(queue.pop(key))

    registry.update(mutate)
    return {"state": "resolved", "item": removed["item"]}


def queue_list(*, lane=None, all_lanes=False):
    """Return open queued decisions sorted oldest-first."""
    doc = registry.load()
    wyrd_lane = (doc.get("config") or {}).get("wyrd_lane")
    include_all = all_lanes or lane is None or (bool(wyrd_lane) and lane == wyrd_lane)
    items = [
        dict(item) for item in (doc.get("decision_queue") or {}).values()
        if isinstance(item, dict) and (include_all or item.get("lane", "main") == lane)
    ]
    items.sort(key=lambda item: (item.get("since", 0), item.get("id", "")))
    return {"items": items}


def go(*, ops=adapters):
    cleared = {}

    def clear(doc, events):
        cleared.update(doc["holds"])
        doc["holds"].clear()
        if cleared:
            events.append(("holds_cleared", {"cleared": cleared}))

    registry.update_with_events(clear)
    return {"cleared": cleared}
