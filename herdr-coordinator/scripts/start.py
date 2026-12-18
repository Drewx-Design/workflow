"""Start issue workers with durable phases and transcript-confirmed delivery."""

from __future__ import annotations

import hashlib
import os
import re
import shlex
import sys
import time
import uuid
from pathlib import Path

import adapters
import lanes
import oscompat
import registry
import repo_root
import transcript

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes


PROJECTS_ROOT = Path.home() / ".claude" / "projects"
WORKTREE_TIMEOUT = 30.0
AGENT_START_TIMEOUT = 30.0
SESSION_TIMEOUT = 30.0
DELIVERY_TIMEOUT = 60.0
MODE_TIMEOUT = 5.0
POLL_INTERVAL = 0.25
COMMAND_TIMEOUT = 60.0
AGENT_TIMEOUT_MS = 60_000
RENAME_TIMEOUT = 5.0  # runs under the registry lock, which other writers wait 10 s for
DEFAULT_PERMISSION_MODE = "auto"
AGENT_MODEL = "claude-opus-5-5"
ENTRY_COMMANDS = ("ce-work", "ce-debug", "lfg", "ce-brainstorm", "ce-strategy", "ce-plan")
SLOT_STATES = frozenset({
    "starting", "running", "in_tool", "question", "quota_wait", "stalled",
    "awaiting_checks", "waiting_background",
})
PHASES = ("worktree", "agent_started", "command_sent", "delivered", "mode_checked")


class StartError(Exception):
    """An operational failure that should be recorded for this issue."""


def _process_identity(pid) -> dict | None:
    """Identify a live process without sending a console control event."""
    if sys.platform != "win32":
        return oscompat.process_identity(pid)
    if type(pid) is not int or not 0 < pid <= 0xFFFFFFFF:
        return None
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    kernel.GetExitCodeProcess.restype = wintypes.BOOL
    kernel.GetProcessTimes.argtypes = (wintypes.HANDLE,) + (ctypes.POINTER(wintypes.FILETIME),) * 4
    kernel.GetProcessTimes.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        if ctypes.get_last_error() == 87:  # ERROR_INVALID_PARAMETER: no such pid
            return None
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        code = wintypes.DWORD()
        created, exited, kernel_time, user_time = (wintypes.FILETIME() for _ in range(4))
        if not kernel.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited),
                                      ctypes.byref(kernel_time), ctypes.byref(user_time)):
            raise ctypes.WinError(ctypes.get_last_error())
        if not kernel.GetExitCodeProcess(handle, ctypes.byref(code)):
            raise ctypes.WinError(ctypes.get_last_error())
        if code.value != 259:
            return None  # STILL_ACTIVE
        return {"pid": pid, "created": (created.dwHighDateTime << 32) | created.dwLowDateTime}
    finally:
        kernel.CloseHandle(handle)


def _start_owner() -> dict:
    try:
        owner = _process_identity(os.getpid())
    except OSError as exc:
        raise StartError(f"cannot identify the start owner process: {exc}") from exc
    if owner is None:
        raise StartError("cannot identify the start owner process")
    return owner


def _owns_start(worker) -> bool:
    return worker.get("start_owner") == _start_owner()


def _can_start(worker) -> bool:
    return (not worker.get("adhoc") and worker.get("issue") is not None
            and worker.get("state") == "starting" and _owns_start(worker))


def parse_entry_command(labels: list[str], body: str) -> tuple[str, str] | None:
    """Parse the sole supported entry format; empty args use the issue number.

    The caller supplies that default because this parser has no issue-number
    parameter. Explicit body arguments are preserved, including '/' and '#'.
    """
    commands = {
        "ce:work": "ce-work", "ce:debug": "ce-debug", "ce:lfg": "lfg",
        "ce:brainstorm": "ce-brainstorm", "ce:strategy": "ce-strategy", "ce:plan": "ce-plan",
    }
    match = re.search(
        r"^[ \t]*CE entry:[ \t]*/(ce-work|ce-debug|lfg|ce-brainstorm|ce-strategy|ce-plan)"
        r"(?:[ \t]+([^\r\n]*))?[ \t]*\r?$", body, re.MULTILINE,
    )
    if match:
        return match.group(1), (match.group(2) or "").strip()
    for label in labels:
        if label in commands:
            return commands[label], ""
    return None


def _run(operation, *args, **kwargs):
    try:
        return operation(*args, **kwargs)
    except (OSError, TimeoutError) as exc:
        raise StartError(str(exc)) from exc


def _failure(result):
    reason = result.error_message or result.stderr or "command failed"
    return f"{result.error_code or 'command_failed'}: {reason}"


# Claude Code's folder-trust dialog, which herdr reports only as agent_not_ready (2026-12-01).
TRUST_DIALOG_MARKERS = ("Yes, I trust this folder", "Is this a project you created or one you trust")
SCREEN_TAIL_LINES = 5


def _start_failure(result, pane_id, repo, ops):
    """Why `agent start` failed; for agent_not_ready, also what the pane showed.

    Read before the tab closes, since nothing else records what blocked the start. Answering
    the trust dialog is Drew's security decision, so it is named here and never answered.
    """
    reason = _failure(result)
    if result.error_code != "agent_not_ready":
        return reason
    try:
        read = ops.herdr("pane", "read", pane_id, "--source", "visible", timeout=COMMAND_TIMEOUT)
    except (OSError, TimeoutError):
        return reason
    text = read.stdout if read.ok else None
    payload = read.data.get("result") if read.ok and isinstance(read.data, dict) else None
    if isinstance(payload, dict) and "text" in payload:  # legacy JSON output
        text = payload["text"]
    lines = [line.strip() for line in text.splitlines() if line.strip()] if isinstance(text, str) else []
    if not lines:
        return reason
    if any(marker in text for marker in TRUST_DIALOG_MARKERS):
        return (f"{reason}; Claude Code is asking whether to trust this folder, which only Drew answers: "
                f"open Claude once in {repo} and choose \"Yes, I trust this folder\" (its worktrees "
                f"inherit that), then retry the start")
    return f"{reason}; screen: " + " | ".join(lines[-SCREEN_TAIL_LINES:])


def _call(operation, *args, **kwargs):
    result = _run(operation, *args, **kwargs)
    if not result.ok:
        raise StartError(_failure(result))
    return result


def _envelope(result) -> dict:
    data = result.data
    envelope = data.get("result") if isinstance(data, dict) else None
    if not isinstance(envelope, dict):
        raise StartError("herdr returned no result object")
    return envelope


def _record(worker_id, kind, *, action_changes=None, **changes) -> dict:
    recorded = False

    def change(doc):
        nonlocal recorded
        worker = doc["workers"][worker_id]
        # Only the owner may advance a start that is still in progress.
        if not _can_start(worker):
            return
        worker.update(changes)
        if changes.get("state") == "running":
            worker.pop("reason", None)
        if action_changes:
            doc["actions"][worker["action_id"]].update(action_changes)
        recorded = True

    doc = registry.update(change)
    if recorded:
        registry.append_event(kind, {"worker_id": worker_id, **changes})
    return doc["workers"][worker_id]


def _slots(doc) -> int:
    # A worker claimed by cleanup keeps the slot it held until cleanup succeeds.
    # Active ad-hoc workers count toward the shared cap too (only settled/idle ones free their slot).
    return sum(worker.get("state") in SLOT_STATES
               or (worker.get("state") == "storage_pending" and bool(worker.get("agent_name")))
               or (worker.get("state") == "cleaning"
                   and (worker.get("cleanup_from") or {}).get("state") in SLOT_STATES)
               for worker in doc["workers"].values())


def _has_slot(doc) -> bool:
    return _slots(doc) < doc["config"].get("cap", 3)


def _fill_free_slots(doc, lane) -> int:
    lane_workers = {key: worker for key, worker in doc["workers"].items()
                    if worker.get("lane", "main") == lane}
    return min(
        doc["config"].get("cap", 3) - _slots(doc) - len(doc["queue"]),
        doc["config"].get("fill_lane_cap", 3) - _slots({"workers": lane_workers})
        - sum(item.get("lane", "main") == lane for item in doc["queue"]),
    )


def _claim(doc, worker, owner):
    worker["state"] = "starting"
    worker["start_owner"] = owner
    worker["permission_mode"] = doc["config"].get("permission_mode", DEFAULT_PERMISSION_MODE)
    doc["workers"][worker["worker_id"]] = worker


def _admit(candidate) -> tuple[dict, bool]:
    """Reserve a slot or enqueue under one update, without calling external tools."""
    if candidate.get("adhoc") or candidate.get("issue") is None:
        raise StartError("start requires an issue worker; use adopt for an existing session")
    worker_id = candidate["worker_id"]
    owner = _start_owner()
    outcome = {}

    def admit(doc, events):
        if candidate.get("fill"):
            if any(worker.get("issue") == candidate["issue"] and worker.get("state") != "cleaned"
                   for worker in doc["workers"].values()):
                raise StartError("already_registered")
            if any(item.get("issue") == candidate["issue"] for item in doc["queue"]):
                raise StartError("already_queued")
            if doc["holds"]:
                raise StartError("held: " + ", ".join(sorted(doc["holds"])))
            if _slots(doc) + len(doc["queue"]) >= doc["config"].get("cap", 3):
                raise StartError("repository_full")
            if _fill_free_slots(doc, candidate.get("lane", "main")) <= 0:
                raise StartError("lane_full")
        existing = doc["workers"].get(worker_id)
        queued = next((item for item in doc["queue"] if item["worker_id"] == worker_id), None)
        owned = existing if existing and existing.get("state") != "cleaned" else queued
        if owned and owned.get("lane", "main") != candidate.get("lane", "main"):
            raise StartError(f"issue #{candidate['issue']} is already owned by lane {owned.get('lane', 'main')}")
        if existing and existing.get("state") != "cleaned":
            outcome.update(worker=existing, run=False)
            return
        if existing:
            # A new candidate inherits none of the cleaned run's receipts or phases.
            doc["workers"].pop(worker_id)
        # The letter is taken at admission, so a queued issue keeps its place in the lane's letters.
        lanes.ensure_letter(doc, queued if queued is not None else candidate)
        worker = dict(queued or candidate)
        if doc["holds"] or not _has_slot(doc):
            worker["state"] = "queued"
            if queued is None:
                doc["queue"].append(worker)
                events.append(("issue_queued", worker))
            outcome.update(worker=worker, run=False)
        else:
            if queued is not None:
                doc["queue"].remove(queued)
            _claim(doc, worker, owner)
            outcome.update(worker=worker, run=True)
            events.append(("worker_starting", worker))

    registry.update_with_events(admit, caller_lane=candidate.get("lane", "main"))
    return outcome["worker"], outcome["run"]


def _wait_for_path(path):
    deadline = time.monotonic() + WORKTREE_TIMEOUT
    while not Path(path).is_dir():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise StartError(f"worktree path did not appear: {path}")
        time.sleep(min(POLL_INTERVAL, remaining))


def _default_base(repo, ops) -> list[str]:
    """Default new worktrees to origin/main (after a fast fetch) so a stale or detached primary
    checkout never forks old commits. Falls back to HEAD when origin/main does not exist."""
    try:
        ops.git("fetch", "origin", "main", cwd=repo, timeout=COMMAND_TIMEOUT)
        verified = ops.git("rev-parse", "--verify", "--quiet", "refs/remotes/origin/main",
                           cwd=repo, timeout=COMMAND_TIMEOUT)
        if verified.ok:
            return ["origin/main"]
    except (OSError, TimeoutError):
        pass
    return []


def _create_worktree(worker, ops):
    worker_id = worker["worker_id"]
    lane = worker.get("lane", "main")
    label = lanes.workspace_label(worker["repo_path"], lane, worker["issue"],
                                  worker.get("title", ""), tag=worker.get("label_tag"),
                                  letter=worker.get("letter"))
    created = not worker.get("worktree_created")
    if created:
        base_ref = _default_base(worker["repo_path"], ops)
        _call(ops.git, "worktree", "add", "-b", worker["branch"], worker["worktree_path"], *base_ref,
              cwd=worker["repo_path"], timeout=COMMAND_TIMEOUT)
        def remember_creation(doc):
            current = doc["workers"][worker_id]
            if not _can_start(current):
                raise StartError("worker changed during worktree creation")
            current["worktree_created"] = True

        worker = registry.update(remember_creation)["workers"][worker_id]
        _record_owner(worker, ops)
    _wait_for_path(worker["worktree_path"])
    if created:
        _install_packages(worker["worktree_path"], ops)
    # The lane's coordinator space: the first of its bound tabs' workspaces that still exists. An old
    # binding can name a closed space; herdr never reuses a closed space's id.
    bound = dict.fromkeys(tab_id.split(":", 1)[0]
                          for tab_id, binding in registry.load()["tab_bindings"].items()
                          if binding.get("lane") == lane)
    workspace_id = next((ws for ws in bound
                         if _run(ops.herdr, "workspace", "get", ws, timeout=COMMAND_TIMEOUT).ok), None)
    if workspace_id:
        envelope = _envelope(_call(
            ops.herdr, "tab", "create", "--workspace", workspace_id, "--cwd", worker["worktree_path"],
            "--label", lanes.tab_label(worker["issue"], worker.get("title", ""),
                                       prefix=lanes.worker_label(worker)), "--no-focus",
            timeout=COMMAND_TIMEOUT,
        ))
    else:
        envelope = _envelope(_call(
            ops.herdr, "worktree", "open", "--cwd", worker["repo_path"], "--path", worker["worktree_path"],
            "--label", label, "--no-focus", timeout=COMMAND_TIMEOUT,
        ))
        workspace = envelope.get("workspace", {})
        checkout = workspace.get("worktree", {}).get("checkout_path")
        if not checkout or os.path.normcase(os.path.realpath(checkout)) != os.path.normcase(os.path.realpath(worker["worktree_path"])):
            raise StartError("herdr did not open the requested worktree path")
        workspace_id = workspace.get("workspace_id")
    pane, tab = envelope.get("root_pane", {}), envelope.get("tab", {})
    if not workspace_id or not pane.get("pane_id") or not tab.get("tab_id"):
        raise StartError("herdr returned no workspace, tab or root pane identity")
    return _record(
        worker_id, "worker_phase", phase="worktree", worktree_created=True,
        workspace_id=workspace_id, pane_id=pane["pane_id"], tab_id=tab["tab_id"],
    )


def _install_packages(path, ops):
    install = getattr(ops, "install_packages", None)
    if install is not None:
        install(path, registry._home() / "installs")


def _record_owner(worker, ops):
    """Give the nightly sweep's report an owner and purpose for this tree. Best effort:
    the record only labels the report, so a failure never stops the start."""
    sweep = getattr(ops, "sweep", None)
    if sweep is None:
        return
    try:
        sweep("record-hook.mjs", "--path", worker["worktree_path"], "--purpose", f"issue #{worker['issue']}",
              "--creator", "herdr", "--session", worker["worker_id"], timeout=COMMAND_TIMEOUT)
    except (OSError, TimeoutError, ValueError):
        pass


FIXER_NOTE = "You were started by the fixer lane; follow `docs/runbooks/fixer-lane.md`."


def launch_note(worker, contact) -> str:
    """The worker's launch note; a fill-started worker keeps its fixer-lane line on every launch."""
    note = lanes.worker_note(worker.get("lane", "main"), worker.get("label_tag"), contact)
    # One line: herdr refuses an agent argument containing a newline (invalid_agent_argument, macOS zsh).
    return f"{note} {FIXER_NOTE}" if worker.get("fill") else note


def name_args(worker) -> list[str]:
    """`--name "C2-A short title"` for a lettered worker; Claude also uses it as the messaging name."""
    name = lanes.session_name(worker)
    return ["--name", name] if name else []


def agent_start_args(worker, note):
    return (
        "agent", "start", worker["agent_name"], "--kind", "claude", "--pane", worker["pane_id"],
        "--timeout", str(AGENT_TIMEOUT_MS), "--", *name_args(worker), "--model", AGENT_MODEL,
        "--permission-mode", worker["permission_mode"],
        "--append-system-prompt", note,
    )


def _start_agent(worker, ops):
    _wait_for_path(worker["worktree_path"])
    if not worker.get("workspace_id") or not worker.get("pane_id"):
        raise StartError("worktree creation returned no workspace or pane id")
    if worker.get("agent_name"):
        result = _call(ops.herdr, "agent", "get", worker["agent_name"], timeout=COMMAND_TIMEOUT)
        agent = _envelope(result).get("agent", {})
        if (agent.get("name") != worker["agent_name"] or agent.get("pane_id") != worker["pane_id"]
                or agent.get("workspace_id") != worker["workspace_id"]
                or not isinstance(agent.get("cwd"), str) or not agent["cwd"]
                or not Path(os.path.normcase(os.path.realpath(agent["cwd"]))).is_relative_to(
                    os.path.normcase(os.path.realpath(worker["worktree_path"])))):
            raise StartError("recorded worker identity could not be confirmed")
        return _record(worker["worker_id"], "worker_phase", phase="agent_started")
    prefix = repo_root.slug(worker["repo_path"])
    if not prefix or not ("a" <= prefix[0] <= "z"):
        prefix = "r" + prefix
    suffix = f"-{worker['issue']}-{uuid.uuid4().hex[:6]}"
    if len(suffix) >= 32:
        raise StartError("issue number is too long for a herdr agent name")
    name = prefix[:32 - len(suffix)].rstrip("-") + suffix
    worker = _record(worker["worker_id"], "worker_launch_intent", agent_name=name)
    note = launch_note(worker, worker.get("coordinator_contact"))
    deadline = time.monotonic() + AGENT_START_TIMEOUT
    error = None
    while True:
        worker = registry.load()["workers"][worker["worker_id"]]
        if not _can_start(worker) or worker.get("phase") != "worktree":
            return worker
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise error or StartError("agent start deadline expired")
        result = _run(ops.herdr, *agent_start_args(worker, note), timeout=min(COMMAND_TIMEOUT, remaining))
        if result.ok:
            break
        if result.error_code != "agent_pane_busy":
            raise StartError(_start_failure(result, worker["pane_id"], worker["repo_path"], ops))
        error = StartError(_failure(result))
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(POLL_INTERVAL, remaining))
    worker = _record(worker["worker_id"], "worker_phase", phase="agent_started", agent_name=name)
    return worker


def _send_entry(worker, ops):
    if not _can_start(worker) or worker.get("action_id"):
        return worker  # A persisted send intent is reconciled, never resent.
    action_id = uuid.uuid4().hex
    command_args = worker["entry_args"]
    if len(command_args) > 200 or "\n" in command_args or "\r" in command_args:
        command_args = f"#{worker['issue']}"
    action = {
        "id": action_id, "worker_id": worker["worker_id"], "kind": "entry",
        "transcript_position": 0, "status": "delivery_unknown",
        "command_name": f"compound-engineering:{worker['entry_command']}",
        "command_args": command_args,
    }

    prepared = False

    def prepare(doc):
        nonlocal prepared
        current = doc["workers"][worker["worker_id"]]
        if not _can_start(current) or current.get("action_id"):
            return
        doc["actions"][action_id] = action
        current.update(action_id=action_id, transcript_position=0)
        prepared = True

    doc = registry.update(prepare)
    worker = doc["workers"][worker["worker_id"]]
    if not prepared:
        return worker
    registry.append_event("entry_action_recorded", action)
    _prompt_entry(worker, action, ops)
    return _record(worker["worker_id"], "worker_phase", phase="command_sent")


def _prompt_entry(worker, action, ops):
    _call(
        ops.herdr, "agent", "prompt", worker["agent_name"],
        f"/{worker['entry_command']} {action['command_args']}", timeout=COMMAND_TIMEOUT,
    )


def _entry_unreceived(worker) -> bool:
    """True only while the agent's session has no transcript at all.

    Claude Code creates the transcript with the first prompt it takes, so a missing file means the
    entry keystrokes were dropped (live 2026-10-15, example-repo #2419/#2422: typed about 0.6 s after
    `agent start` reported ready, on a loaded box). KTD7 still never resends on its own; only an
    explicit `restart` types it again, and it cannot run twice.
    """
    return (bool(worker.get("session_id"))
            and transcript.find_transcript(worker["session_id"], PROJECTS_ROOT) is None)


def _resend_entry(worker, ops):
    """Type the recorded entry once more; its action and delivery proof stay the same."""
    counted = False

    def count(doc):
        nonlocal counted
        current = doc["workers"][worker["worker_id"]]
        action = doc["actions"].get(current.get("action_id"), {})
        if not _can_start(current) or action.get("kind") != "entry" or action.get("status") != "delivery_unknown":
            return
        action["resends"] = action.get("resends", 0) + 1
        counted = True

    doc = registry.update(count)
    worker = doc["workers"][worker["worker_id"]]
    if not counted:
        return worker
    action = doc["actions"][worker["action_id"]]
    registry.append_event("entry_resent", {"worker_id": worker["worker_id"], "action_id": action["id"],
                                           "resends": action["resends"]})
    _prompt_entry(worker, action, ops)
    return worker


def _confirm_delivery(worker, ops):
    action = registry.load()["actions"][worker["action_id"]]
    deadline = time.monotonic() + SESSION_TIMEOUT
    while not worker.get("session_id"):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise StartError("entry delivery unknown: session id did not appear")
        result = _call(
            ops.herdr, "agent", "get", worker["agent_name"],
            timeout=min(COMMAND_TIMEOUT, remaining),
        )
        agent = _envelope(result).get("agent", {})
        session_id = (agent.get("agent_session") or {}).get("value")
        if isinstance(session_id, str) and session_id:
            worker = _record(worker["worker_id"], "session_discovered", session_id=session_id)
        else:
            time.sleep(min(POLL_INTERVAL, max(0, deadline - time.monotonic())))

    deadline = time.monotonic() + DELIVERY_TIMEOUT
    while True:
        path = transcript.find_transcript(worker["session_id"], PROJECTS_ROOT)
        if path:
            try:
                records, offset = transcript.read_records(path)
            except OSError as exc:
                raise StartError(f"cannot read entry transcript: {exc}") from exc
            # Position is the number of pre-send records; zero includes index 0.
            if transcript.delivered(
                records, after_index=action["transcript_position"] - 1,
                command_name=action["command_name"], command_args=action["command_args"],
            ):
                return _record(
                    worker["worker_id"], "worker_phase", phase="delivered",
                    transcript_path=str(path), transcript_offset=offset,
                    action_changes={"status": "delivered", "transcript_offset": offset},
                )
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise StartError("entry delivery unknown: command was not confirmed in the transcript")
        time.sleep(min(POLL_INTERVAL, remaining))


def _check_mode(worker, ops):
    deadline = time.monotonic() + MODE_TIMEOUT
    while True:
        try:
            records, offset = transcript.read_records(worker["transcript_path"])
        except OSError as exc:
            raise StartError(f"cannot read permission mode: {exc}") from exc
        mode = transcript.permission_mode(records)
        remaining = deadline - time.monotonic()
        if mode is not None or remaining <= 0:
            break
        time.sleep(min(POLL_INTERVAL, remaining))
    if mode != worker["permission_mode"]:
        reason = f"permission mode mismatch: expected {worker['permission_mode']}, recorded {mode!r}"
        try:
            _call(ops.herdr, "agent", "send-keys", worker["agent_name"], "esc", timeout=COMMAND_TIMEOUT)
        except StartError as exc:
            reason += f"; Escape failed: {exc}"
        raise StartError(reason)
    return _record(
        worker["worker_id"], "worker_phase", phase="mode_checked", state="running",
        transcript_offset=offset, recorded_permission_mode=mode,
    )


def _run_worker(worker, ops, *, keepalive=None, resend_entry=False):
    try:
        if resend_entry:
            worker = _resend_entry(worker, ops)
        for phases, operation in (
            ({None}, _create_worktree),
            ({"worktree"}, _start_agent),
            ({"agent_started"}, _send_entry),
            ({"agent_started", "command_sent"}, _confirm_delivery),
            ({"delivered"}, _check_mode),
        ):
            worker = registry.load()["workers"][worker["worker_id"]]
            if not _can_start(worker):
                return worker
            if worker.get("phase") in phases:
                if keepalive:
                    keepalive()
                worker = operation(worker, ops)
                if keepalive:
                    keepalive()
        return worker
    except StartError as exc:
        # Reload because an action may have been persisted just before a failed send.
        worker = registry.load()["workers"][worker["worker_id"]]
        action_changes = None
        if worker.get("action_id") and worker.get("phase") not in {"delivered", "mode_checked"}:
            action_changes = {"status": "delivery_unknown", "reason": str(exc)}
        return _record(
            worker["worker_id"], "worker_start_failed", state="start_failed", reason=str(exc),
            action_changes=action_changes,
        )


def start_issues(repo_path, issues, *, lane="main", tag=None, contact=None, entry=None,
                 fill=False, ops=adapters) -> list[dict]:
    if entry is not None and entry not in ENTRY_COMMANDS:
        raise ValueError(f"unsupported entry command: {entry}")
    if fill and entry is None:
        raise ValueError("fill requires a derived entry command")
    repo = str(Path(repo_path).resolve())
    tag = lanes.coordinator_tag(tag, lane, repo)
    summaries = []
    for position, issue in enumerate(issues):
        try:
            _start_issue(repo, issue, summaries, ops, lane=lane, tag=tag, contact=contact,
                         fallback_entry=entry, fill=fill)
        except Exception as exc:
            # Earlier issues may have started: the caller reports what the registry holds for each,
            # never a blanket failure.
            exc.start_summaries = [
                *summaries, _interrupted_summary(repo, issue, exc),
                *({"issue": rest, "repo_path": repo, "state": "not_attempted",
                   "reason": f"start stopped at issue {issue}"} for rest in issues[position + 1:]),
            ]
            raise
    return summaries


def _containing_worktree(repo, cwd, ops):
    """The innermost registered checkout of `repo` holding `cwd`, or None."""
    listed = _call(ops.git, "worktree", "list", "--porcelain", cwd=repo, timeout=COMMAND_TIMEOUT)
    roots = [line[len("worktree "):] for line in listed.stdout.splitlines() if line.startswith("worktree ")]
    cwd = os.path.normcase(os.path.realpath(cwd))
    # The worktree is the innermost registered checkout holding the cwd, so a session working in a
    # subfolder still records the tree cleanup may remove.
    containing = [root for root in roots if Path(cwd).is_relative_to(os.path.normcase(os.path.realpath(root)))]
    return max(containing, key=lambda root: len(os.path.realpath(root))) if containing else None


def _tracking_worker(doc, session):
    """The non-cleaned worker that already tracks this Claude session, if any."""
    return next((worker for worker in [*doc["workers"].values(), *doc["queue"]]
                 if worker.get("state") != "cleaned"
                 and (worker.get("session_id") == session or session in worker.get("session_history", ()))),
                None)


def _tracked_elsewhere(session):
    """(state root, worker, that registry's repository or None) when another repository's registry
    tracks this session, else None.

    Each repository keeps its own registry, so adopt alone cannot see them (live 2026-11-18: a
    cross-repo adopt from example-repo registered a session the dotfiles registry already tracked).
    Read-only; an unreadable registry proves nothing and is skipped.
    """
    here = repo_root.normalize(registry._home())
    saved = os.environ.get("HERDR_COORD_HOME")
    try:
        for path in sorted((repo_root.base_root() / "repos").glob("*/registry.json")):
            if repo_root.normalize(path.parent) == here:
                continue
            os.environ["HERDR_COORD_HOME"] = str(path.parent)
            try:
                doc = registry.load()
            except Exception:
                continue
            worker = _tracking_worker(doc, session)
            if worker is not None:
                # The registry's own repository: the one whose state root this is. A cross-repo
                # worker's repo_path names another repository.
                owner = next((repo for repo in {w.get("repo_path") for w in doc["workers"].values()} if repo
                              and repo_root.normalize(repo_root.state_root(repo)) == repo_root.normalize(path.parent)),
                             None)
                return path.parent, worker, owner
    finally:
        if saved is None:
            os.environ.pop("HERDR_COORD_HOME", None)
        else:
            os.environ["HERDR_COORD_HOME"] = saved
    return None


def _elsewhere_refusal(agent, tracking, home, other, owner):
    """The refusal text, naming only commands that work for this kind of entry."""
    name = other.get("agent_name") or other.get("worker_id")
    other_lane = other.get("lane", "main")
    text = f"another registry ({home}) already tracks this session as {name} in lane {other_lane}. "
    if not other.get("adhoc"):
        return text + "It is an issue worker there, so leave it to that lane."

    def there(command):
        return f"`{command} --repo {shlex.quote(str(owner))}`" if owner else (
            f"`{command}` with the environment variable HERDR_COORD_HOME set to {home}")

    forget = f"run {there(f'forget {name}')} from lane {other_lane}"
    if tracking is not None:
        mine = tracking.get("agent_name") or tracking.get("worker_id")
        return text + (f"This registry tracks it too, as {mine}. Drop one: {forget}"
                       + (f", or run `forget {mine}` here from lane {tracking.get('lane', 'main')}"
                          if tracking.get("adhoc") else "") + " (forget closes nothing).")
    return text + (f"To track it there in its new pane, run {there('adopt ' + agent['pane_id'])} from lane "
                   f"{other_lane}; to track it here instead, first {forget} (forget closes nothing).")


def _repoint(worker, agent, session, *, lane, ops):
    """Move an adopted worker to the pane its session was resumed in (Claude --resume in a new pane).

    Only when the recorded agent is gone: a live recorded agent means two panes claim the session.
    The new agent takes the recorded name, so every later command keeps addressing the same worker.
    """
    import finish

    if not worker.get("adhoc"):
        raise StartError("a non-cleaned issue worker already tracks this session; use resume for issue workers")
    if lane is not None and worker.get("lane", "main") != lane:
        raise StartError(f"a non-cleaned worker in lane {worker.get('lane', 'main')} already tracks this session")
    lanes.check_worker_lane(worker, lane, error=StartError)
    if agent["pane_id"] == worker.get("pane_id") and agent.get("name") == worker.get("agent_name"):
        raise StartError("a non-cleaned worker already tracks this agent, pane or session")
    if worker.get("state") == "cleaning":
        raise StartError("cleanup is closing this worker; adopt the session again once it is cleaned")
    tree = worker.get("worktree_path")
    # The innermost registered checkout, so a separate worktree nested inside the recorded one is
    # told apart from a subfolder of it.
    current_tree = _containing_worktree(worker["repo_path"], agent["cwd"], ops) if tree else None
    if current_tree is None or repo_root.normalize(current_tree) != repo_root.normalize(tree):
        raise StartError(f"the resumed session works outside the worker's worktree {tree}; "
                         "clean the old worker up and adopt this session as a new one")

    def check_target(doc):
        """The new pane belongs to no lane's coordinator and no other worker."""
        if any(binding.get("pane_id") == agent["pane_id"] for binding in doc["tab_bindings"].values()):
            raise StartError("cannot adopt a lane's bound controller pane")
        if any(other.get("state") != "cleaned" and other.get("worker_id") != worker["worker_id"]
               and other.get("pane_id") == agent["pane_id"] for other in [*doc["workers"].values(), *doc["queue"]]):
            raise StartError("a non-cleaned worker already tracks this agent, pane or session")

    check_target(registry.load())  # fail fast; repeated under the lock before the rename
    old = _run(ops.herdr, "agent", "get", worker["agent_name"], timeout=COMMAND_TIMEOUT)
    if old.ok:
        old_pane = (_envelope(old).get("agent") or {}).get("pane_id")
        if old_pane != agent["pane_id"]:
            raise StartError(f"worker {worker['agent_name']} is still live at pane {old_pane}; "
                             "close that pane before adopting the session elsewhere")
    elif not finish._missing(old, "agent"):
        raise StartError(f"cannot confirm worker {worker['agent_name']} left its old pane: {_failure(old)}")
    now = time.time()
    previous = {key: worker.get(key) for key in ("pane_id", "workspace_id", "tab_id")}
    fields = {"pane_id": agent["pane_id"], "workspace_id": agent["workspace_id"],
              "tab_id": agent.get("tab_id") or worker.get("tab_id")}
    state = "running" if agent.get("agent_status") == "working" else "awaiting_merge"

    def repoint(doc, events):
        current = doc["workers"][worker["worker_id"]]
        if current.get("state_token") != worker.get("state_token") or current["state"] == "cleaning":
            raise StartError("worker changed while being re-pointed; run adopt again")
        check_target(doc)
        # Renamed only once every check has passed under the lock, so a refused re-point never
        # takes the name of a pane another worker adopted meanwhile. A failed rename aborts the write.
        if agent.get("name") != worker["agent_name"]:
            _call(ops.herdr, "agent", "rename", agent["pane_id"], worker["agent_name"], timeout=RENAME_TIMEOUT)
        current.update(fields)
        current.pop("agent_get_failures", None)
        current.pop("watch_problem", None)
        # A new token on every move: a cleanup claim or watcher poll read from the old pane no longer applies.
        changed = current["state"] != state
        current.update(state=state, last_change=now, state_token=uuid.uuid4().hex,
                       reason="session resumed in a new pane")
        if changed:
            events.append(("worker_state", dict(current)))
        events.append(("worker_repointed", {"worker_id": current["worker_id"],
                                            "agent_name": current["agent_name"], "session_id": session,
                                            "previous": previous, **fields}))

    doc = registry.update_with_events(repoint, caller_lane=lane)
    return {**doc["workers"][worker["worker_id"]], "repointed_from": previous}


def adopt(repo_path, name, *, lane="main", tag=None, label=None, caller_pane_id=None, cross_repo=False,
          letter=None, ops=adapters):
    """Register an existing Claude session without sending it any input.

    A session already tracked by an adopted worker whose old pane is gone is re-pointed instead.
    `cross_repo` accepts a session working in another repository, recorded with that repository.
    `letter` is the one start-adhoc launched the session under; it is kept while still free.
    """
    repo = str(Path(repo_path).resolve())
    result = _run(ops.herdr, "agent", "get", name, timeout=COMMAND_TIMEOUT)
    if not result.ok:
        # Pane ids are not agent names on every herdr version.
        listing = _envelope(_call(ops.herdr, "agent", "list", timeout=COMMAND_TIMEOUT)).get("agents")
        matches = [agent for agent in listing if isinstance(agent, dict) and agent.get("pane_id") == name
                   ] if isinstance(listing, list) else []
        if len(matches) != 1:
            raise StartError(f"cannot resolve agent or pane {name!r}: {_failure(result)}")
        # A hand-started or hand-resumed session has no name; its listing record is the agent.
        agent = (_envelope(_call(ops.herdr, "agent", "get", matches[0]["name"], timeout=COMMAND_TIMEOUT))
                 .get("agent") if matches[0].get("name") else matches[0])
    else:
        agent = _envelope(result).get("agent")
    if not isinstance(agent, dict) or agent.get("agent") != "claude":
        raise StartError("adopt requires a claude agent")
    session_info = agent.get("agent_session")
    session = session_info.get("value") if isinstance(session_info, dict) else None
    if not isinstance(session, str) or not session.strip():
        raise StartError("agent has no session id")
    for key in ("pane_id", "workspace_id", "cwd"):
        if not isinstance(agent.get(key), str) or not agent[key].strip():
            raise StartError(f"agent has no {key}")
    if agent["pane_id"] == (caller_pane_id or os.environ.get("HERDR_PANE_ID")):
        raise StartError("cannot adopt the caller's own pane")
    tracking = _tracking_worker(registry.load(), session)
    elsewhere = _tracked_elsewhere(session)
    if elsewhere is not None:
        raise StartError(_elsewhere_refusal(agent, tracking, *elsewhere))
    if tracking is not None:
        return _repoint(tracking, agent, session, lane=lane, ops=ops)
    if not isinstance(agent.get("name"), str) or not agent["name"].strip():
        raise StartError(f"agent has no name; name it first with: herdr agent rename {agent['pane_id']} <name>")
    worktree = _containing_worktree(repo, agent["cwd"], ops)
    if worktree is None and cross_repo:
        try:
            repo = str(repo_root.resolve_repo(agent["cwd"]))
        except ValueError as exc:
            raise StartError(f"agent cwd is not in a git repository: {exc}") from exc
        worktree = _containing_worktree(repo, agent["cwd"], ops)
    if worktree is None:
        raise StartError("agent cwd is outside this repository and its registered worktrees"
                         + ("" if cross_repo else "; pass --cross-repo to track a session in another repository"))
    # Claude Code writes the transcript with the session's first prompt. Until then the worker is
    # tracked from offset 0; the watcher finds the file by session id once it appears.
    path = transcript.find_transcript(session, Path(getattr(ops, "projects_root", PROJECTS_ROOT)))
    offset = 0
    if path is not None:
        try:
            # The parser's boundary, not the file size: a record still being written is read whole later.
            _, offset = transcript.read_records(path)
        except OSError as exc:
            raise StartError(f"cannot read agent transcript: {exc}") from exc
    now = time.time()
    worker_id = f"{os.path.normcase(repo)}@{agent['name']}"
    worker = {
        "worker_id": worker_id, "adhoc": True, "issue": None, "repo_path": repo, "lane": lane,
        "label_tag": lanes.coordinator_tag(tag, lane, repo),
        "title": label if label is not None else agent.get("terminal_title_stripped") or agent["name"],
        "agent_name": agent["name"], "pane_id": agent["pane_id"], "workspace_id": agent["workspace_id"],
        "session_id": session, "transcript_path": str(path) if path else None, "transcript_offset": offset,
        "adopted_session_id": session, "adopted_offset": offset,
        "adopted_working": agent.get("agent_status") == "working",
        "worktree_path": worktree, "phase": "mode_checked",
        "state": "running" if agent.get("agent_status") == "working" else "awaiting_merge",
        "state_token": uuid.uuid4().hex, "last_change": now, "last_growth_at": now,
    }
    if agent.get("tab_id"):
        worker["tab_id"] = agent["tab_id"]

    def register(doc, events):
        if any(binding.get("pane_id") == worker["pane_id"]
               or (binding.get("controller") or {}).get("value") == session
               for binding in doc["tab_bindings"].values()):
            raise StartError("cannot adopt a lane's bound controller pane")
        for current in [*doc["workers"].values(), *doc["queue"]]:
            if current.get("state") != "cleaned" and any(
                    current.get(key) == worker[key] for key in ("agent_name", "pane_id", "session_id")):
                raise StartError("a non-cleaned worker already tracks this agent, pane or session")
        worker.pop("letter", None)  # a retried callback allocates again under this lock
        lanes.ensure_letter(doc, worker, prefer=letter)
        doc["workers"][worker_id] = worker
        events.append(("worker_adopted", dict(worker)))

    registry.update_with_events(register, caller_lane=lane)
    return worker


AGENT_NAME_MAX = 32  # herdr agent names
ADHOC_PREFIX_MAX = 12
ADHOC_LABEL_MAX = 40
_LANE_TAG = re.compile(r"\s*c\d+\b", re.IGNORECASE)


def _check_adhoc_label(label):
    """Drew, 2026-12-05: the label is a 2-4 word title only; the tool adds the tag and letter."""
    hint = 'pass only a 2-4 word title, for example "website fetch reliability", and give the task in the prompt'
    if _LANE_TAG.match(label):
        raise StartError(f"label {label!r} starts with a lane tag; the tool adds the tag and letter, so {hint}")
    if len(label) > ADHOC_LABEL_MAX:
        raise StartError(f"label is {len(label)} characters, over {ADHOC_LABEL_MAX}; {hint}")


def _adhoc_name(tag, label):
    """(agent name, label slug, tag prefix) for start-adhoc; the slug also names branch and tree.

    The name fits herdr's limit however long the lane tag or label is. A shortened slug ends in a
    digest of the whole label, so two labels sharing a long beginning never share a tree, while
    the same label always maps to the same tree for a retry.
    """
    prefix = lanes._slug(tag)[:ADHOC_PREFIX_MAX].rstrip("-") or "adhoc"
    room = AGENT_NAME_MAX - len(prefix) - 1
    slug = lanes._slug(label)
    if len(slug) > room:
        digest = hashlib.sha256(label.encode("utf-8")).hexdigest()[:6]
        slug = f"{slug[:room - len(digest) - 1].rstrip('-')}-{digest}"
    return f"{prefix}-{slug}", slug, prefix


def start_adhoc(repo_path, label, *, lane="main", tag=None, contact=None, caller_pane_id=None,
                branch=None, base=None, ops=adapters):
    """Create a worktree, open it as a tab in the calling coordinator's own workspace, start Claude
    there, and adopt it. herdr groups worktree workspaces by repository, so a tab is the only way
    to keep a coordinator's sessions under that coordinator's workspace. No prompt is sent.
    """
    _check_adhoc_label(label)
    doc = registry.load()
    if not _has_slot(doc):
        cap = doc["config"].get("cap", 3)
        raise StartError(f"worker cap reached ({_slots(doc)}/{cap} active); finish or wait for a running worker before starting another")
    repo = str(Path(repo_path).resolve())
    caller_pane_id = caller_pane_id or os.environ.get("HERDR_PANE_ID")
    if not caller_pane_id:
        raise StartError("start-adhoc must run inside a herdr pane")
    caller = _envelope(_call(ops.herdr, "pane", "get", caller_pane_id, timeout=COMMAND_TIMEOUT)).get("pane") or {}
    workspace = caller.get("workspace_id")
    if not isinstance(workspace, str) or not workspace:
        raise StartError("herdr returned no workspace for the calling pane")
    name, slug, prefix = _adhoc_name(lanes.coordinator_tag(tag, lane, repo), label)
    branch = branch or f"{prefix}/{slug}"
    path = f"{repo}-wt-{prefix}-{slug}"
    registered = _containing_worktree(repo, path, ops) if Path(path).exists() else None
    if Path(path).exists() and (registered is None or repo_root.normalize(registered) != repo_root.normalize(path)):
        raise StartError(f"{path} exists and is not a worktree of {repo}")
    if registered is None:
        base_ref = [base] if base else _default_base(repo, ops)
        _call(ops.git, "worktree", "add", "-b", branch, path, *base_ref,
              cwd=repo, timeout=COMMAND_TIMEOUT)
        sweep = getattr(ops, "sweep", None)
        if sweep is not None:
            try:
                sweep("record-hook.mjs", "--path", path, "--purpose", f"adhoc: {label}",
                      "--creator", "herdr", "--session", name, timeout=COMMAND_TIMEOUT)
            except (OSError, TimeoutError, ValueError):
                pass  # the record only labels the sweep's report
        _install_packages(path, ops)
    # Provisional: adopt keeps this letter unless another start took it meanwhile.
    letter = lanes.next_letter(registry.load(), lane)
    planned = {"lane": lane, "repo_path": repo, "label_tag": lanes.coordinator_tag(tag, lane, repo),
               "letter": letter, "title": label}
    title = f"{lanes.worker_label(planned)} {label}"
    created = _envelope(_call(ops.herdr, "tab", "create", "--workspace", workspace, "--cwd", path,
                              "--label", title, "--no-focus", timeout=COMMAND_TIMEOUT))
    tab_id = (created.get("tab") or {}).get("tab_id")
    pane_id = (created.get("root_pane") or {}).get("pane_id")
    if not tab_id or not pane_id:
        raise StartError("herdr returned no tab or root pane identity")
    permission_mode = registry.load()["config"].get("permission_mode", DEFAULT_PERMISSION_MODE)
    deadline = time.monotonic() + AGENT_START_TIMEOUT
    while True:
        result = _run(ops.herdr, "agent", "start", name, "--kind", "claude", "--pane", pane_id,
                      "--timeout", str(AGENT_TIMEOUT_MS), "--", *name_args(planned), "--model", AGENT_MODEL,
                      "--permission-mode", permission_mode,
                      "--append-system-prompt", lanes.worker_note(lane, tag, contact),
                      timeout=COMMAND_TIMEOUT)
        if result.ok:
            break
        if result.error_code != "agent_pane_busy" or time.monotonic() >= deadline:
            reason = _start_failure(result, pane_id, repo, ops)  # before the screen closes with the tab
            ops.herdr("tab", "close", tab_id, timeout=COMMAND_TIMEOUT)  # the tab this call opened
            raise StartError(f"agent start failed ({reason}); worktree {path} kept, tab closed")
        time.sleep(POLL_INTERVAL)
    deadline = time.monotonic() + SESSION_TIMEOUT
    while True:  # herdr reports the session id shortly after the agent is ready
        try:
            worker = adopt(repo, name, lane=lane, tag=tag, label=label, caller_pane_id=caller_pane_id,
                           letter=letter, ops=ops)
            break
        except StartError as exc:
            if "session id" not in str(exc) or time.monotonic() >= deadline:
                raise StartError(f"{exc}; agent {name} is running in tab {tab_id}: adopt it with adopt {pane_id}") from exc
            time.sleep(POLL_INTERVAL)
    return worker


def _interrupted_summary(repo, issue, exc):
    summary = {"issue": issue, "repo_path": repo, "state": "start_error", "reason": str(exc)}
    try:
        number = int(str(issue).lstrip("#"))
        worker = registry.load()["workers"].get(f"{os.path.normcase(repo)}#{number}")
    except Exception:
        return summary
    if worker is not None:
        summary.update(issue=number, state=worker.get("state"), worker_state_recorded=True)
    return summary


def _start_issue(repo, issue, summaries, ops, *, lane="main", tag=None, contact=None,
                 fallback_entry=None, fill=False):
    try:
        number = int(str(issue).lstrip("#"))
        if number <= 0:
            raise ValueError("issue numbers must be positive")
    except ValueError as exc:
        summaries.append({"issue": issue, "state": "refused", "reason": str(exc)})
        return
    try:
        result = _call(
            ops.gh, "issue", "view", str(number), "--json", "number,title,labels,body",
            cwd=repo, timeout=COMMAND_TIMEOUT,
        )
        data = result.data
        if not isinstance(data, dict) or data.get("number") != number:
            raise StartError("gh returned no matching issue")
        labels = [label.get("name", "") if isinstance(label, dict) else label for label in data.get("labels", [])]
        body = data.get("body") or ""
        entry = parse_entry_command(labels, body)
        hand_labels = [label for label in labels if label.startswith("ce:")]
        hand_lines = [line for line in body.splitlines() if re.match(r"^[ \t]*CE entry:", line)]
        hand_entry = bool(hand_labels or hand_lines)
        if fill:
            choices = [parse_entry_command([label], "") for label in hand_labels]
            choices.extend(parse_entry_command([], line) for line in hand_lines)
            if any(choice is None or choice[0] != fallback_entry for choice in choices):
                raise StartError("entry_conflict")
        if entry is None and fallback_entry is not None and not hand_entry:
            entry = (fallback_entry, "")
        worker_id = f"{os.path.normcase(repo)}#{number}"
        existing = registry.load()["workers"].get(worker_id)
        if entry is None and (existing is None or existing.get("state") == "cleaned"):
            raise StartError("issue has no assigned CE entry command")
        command, args = entry or ("", "")
        candidate = {
            "worker_id": worker_id, "issue": number, "repo_path": repo, "lane": lane,
            "title": data.get("title", ""), "label_tag": tag, "entry_command": command,
            "coordinator_contact": contact,
            "entry_args": args or f"#{number}", "phase": None,
            "branch": f"issue/{number}" + ("-fixer" if fill else ""),
            "worktree_path": str(Path(repo).with_name(f"{Path(repo).name}-wt-issue-{number}")),
            "permission_mode": registry.load()["config"].get("permission_mode", DEFAULT_PERMISSION_MODE),
        }
        if fill:
            candidate["fill"] = True
        worker, admitted = _admit(candidate)
    except StartError as exc:
        summary = {"issue": number, "repo_path": repo, "state": "refused", "reason": str(exc)}
        registry.append_event("issue_refused", summary, caller_lane=lane)
        summaries.append(summary)
        return
    summaries.append(_run_worker(worker, ops) if admitted else worker)


def start_next_queued(*, ops=adapters, keepalive=None) -> dict | None:
    """Atomically take the oldest issue and reserve its slot for the watcher."""
    admitted = []
    owner = _start_owner()

    def take(doc, events):
        if doc["holds"] or not _has_slot(doc) or not doc["queue"]:
            return
        worker = next((item for item in doc["queue"]
                       if not item.get("adhoc") and item.get("issue") is not None), None)
        if worker is None:
            return
        doc["queue"].remove(worker)
        lanes.ensure_letter(doc, worker)  # an item queued before letters existed
        _claim(doc, worker, owner)
        admitted.append(worker)
        events.append(("worker_starting", worker))

    registry.update_with_events(take)
    if not admitted:
        return None
    worker = admitted[0]
    return _run_worker(worker, ops, **({"keepalive": keepalive} if keepalive else {}))


def restart(name, *, lane="main", ops=adapters) -> dict:
    """Explicitly claim an interrupted start, or a failed one whose entry never arrived, and reuse its completed phases."""

    owner = _start_owner()
    admitted = []
    resend = []
    reopen = []
    absent = _absent_agent_names(name, ops)

    def claim(doc):
        matches = [worker for worker in doc["workers"].values()
                   if not worker.get("adhoc") and worker.get("issue") is not None
                   and (worker.get("agent_name") == str(name)
                        or str(worker["issue"]) == str(name).lstrip("#"))]
        if len(matches) != 1:
            raise ValueError(f"expected one worker matching {name}, found {len(matches)}")
        worker = matches[0]
        lanes.check_worker_lane(worker, lane)
        if doc["holds"]:
            raise ValueError("cannot restart while a hold is open; run go first")
        if (worker.get("state") == "start_failed" and not worker.get("agent_name")
                and worker.get("phase") is None):
            # It failed before reaching agent start, so no agent can exist. A failed agent start
            # (phase "worktree") may have timed out with its agent running, and stays refused.
            pass
        elif worker.get("state") == "start_failed" and _entry_retryable(doc, worker):
            resend.append(True)
        elif (worker.get("state") == "start_failed" and worker.get("phase") == "worktree"
              and worker.get("agent_name") in absent and not worker.get("session_id")):
            # Its agent start failed (e.g. herdr refused the arguments) and herdr confirms no agent
            # by the recorded name exists, so nothing can be running: reopen from the recorded
            # worktree under a fresh agent name.
            reopen.append({key: worker.get(key) for key in
                           ("workspace_id", "pane_id", "worktree_path", "agent_name")})
            worker["phase"] = None
            for key in ("agent_name", "workspace_id", "pane_id", "tab_id"):
                worker.pop(key, None)
        elif worker.get("state") not in {"start_interrupted", "storage_pending"}:
            raise ValueError("restart requires a start_interrupted worker, or a start_failed one "
                             "before agent start or whose entry never reached its session")
        if not _has_slot(doc):
            raise ValueError("no slot available for restart")
        lanes.ensure_letter(doc, worker)  # kept when it has one; a worker from before letters gets one
        worker.update(state="starting", start_owner=owner)
        worker.pop("reason", None)
        admitted.append(worker)

    registry.update(claim)
    worker = admitted[0]
    registry.append_event("worker_starting", worker)
    if reopen:
        _close_failed_start_location(reopen[0], ops)
    if resend:
        return _run_worker(worker, ops, resend_entry=True)
    return _run_worker(worker, ops)


def _absent_agent_names(name, ops) -> set:
    """Recorded agent names of matching failed agent starts that herdr confirms do not exist.

    Read before the registry claim, so no herdr call runs under the registry lock.
    """
    import finish

    absent = set()
    for worker in registry.load()["workers"].values():
        if (worker.get("state") == "start_failed" and worker.get("phase") == "worktree"
                and worker.get("agent_name") and not worker.get("session_id")
                # herdr answered the start with an error, so it ended there; a timed-out start
                # could still finish after this lookup and stays refused.
                and str(worker.get("reason", "")).startswith("command_failed:")
                and (worker["agent_name"] == str(name)
                     or str(worker.get("issue")) == str(name).lstrip("#"))):
            try:
                result = ops.herdr("agent", "get", worker["agent_name"], timeout=COMMAND_TIMEOUT)
            except (OSError, TimeoutError):
                continue
            if not result.ok and finish._missing(result, "agent"):
                absent.add(worker["agent_name"])
    return absent


def _close_failed_start_location(previous, ops):
    """Close the workspace a failed agent start left open, best effort, only when herdr confirms it
    is the worker's own linked worktree workspace. A pane in a shared space is left alone: a pane id
    can be reused, so closing one cannot be made safe here; cleanup --abandon can close it."""
    import finish

    try:
        if finish._own_worktree_workspace(previous, ops):
            ops.herdr("workspace", "close", previous["workspace_id"], timeout=COMMAND_TIMEOUT)
    except (OSError, TimeoutError):
        pass


def _entry_retryable(doc, worker) -> bool:
    """A failed start whose recorded entry provably never reached its live session."""
    action = doc["actions"].get(worker.get("action_id"), {})
    # One retry per start: a retry whose send timed out may still arrive, so it is never repeated.
    return (action.get("kind") == "entry" and action.get("status") == "delivery_unknown"
            and not action.get("resends")
            and worker.get("phase") in {"agent_started", "command_sent"}
            and bool(worker.get("agent_name")) and not worker.get("entry_recovery_pending")
            and _entry_unreceived(worker))
