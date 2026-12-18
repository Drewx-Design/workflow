"""Command-line entry point for starting coordinator workers."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import sys
import time

import lanes
import oscompat
import registry
import repo_root

# Must match actions.DECISION_KINDS; actions is imported lazily, so the parser cannot read it.
DECISION_KINDS = ("credentials", "facts", "merge", "plan", "product")
QUEUE_DECISION_KINDS = (*DECISION_KINDS, "outreach")


CLEANABLE_STATES = {"done", "awaiting_merge"}
WATCHER_READY_SECONDS = 15
# Legacy workers in any other state block retire-legacy.
_RETIRABLE_STATES = CLEANABLE_STATES | {"cleaned", "lost"}
_LEGACY_FILES = {"registry.json", "events.jsonl", "heartbeat.json", "watcher.log", "watcher.lock"}


def _issue_number(value):
    try:
        number = int(value.lstrip("#"))
        if number > 0:
            return number
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("issue must be a positive number")


def _utf8_output():
    # Pane text carries characters like "●" that the Windows cp1252 console cannot encode.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def main(argv=None):
    import start

    _utf8_output()
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("start", help="start the assigned CE workers")
    command.add_argument("repo")
    command.add_argument("issues", type=_issue_number, nargs="+")
    command.add_argument("--entry", choices=start.ENTRY_COMMANDS, help="fallback CE entry for unassigned issues")
    commands.add_parser("fill", help="fill this lane from its configured ready-list command")
    command = commands.add_parser("restart", help="restart an interrupted start from its next phase")
    command.add_argument("name", help="agent name or issue number")
    command = commands.add_parser("adopt", help="track an existing Claude session without an issue")
    command.add_argument("name", help="agent name or pane id")
    command.add_argument("--label", help="title for the adopted worker")
    command.add_argument("--cross-repo", action="store_true",
                         help="accept a session working in another repository (recorded with that repository)")
    command = commands.add_parser("start-adhoc", help="create a worktree, open it as a tab in this coordinator's "
                                  "workspace, start Claude there and adopt it (no prompt is sent)")
    command.add_argument("label", help="a 2-4 word title, at most 40 characters, with no C-number or letter "
                         "(the tool adds them); names its tab, agent, branch and worktree")
    command.add_argument("--branch", help="branch to create (default <tag>/<label slug>)")
    command.add_argument("--base", help="ref the new branch starts from (default HEAD)")
    commands.add_parser("launch-watcher", help="launch the detached watcher")
    commands.add_parser("watch-run", help="run the watcher with its lifetime lock")
    command = commands.add_parser("follow", help="follow unacknowledged events")
    command.add_argument("--interval", type=float, default=5)
    command.add_argument("--compact", action="store_true", help="show short event summaries")
    command.add_argument("--quiet", action="store_true", help="hide running and in_tool worker state events")
    command.add_argument("--wake", action="store_true", help="wait quietly until new actionable events, then exit")
    command = commands.add_parser("event", help="read a full event without acknowledging it")
    command.add_argument("seq", type=int)
    command = commands.add_parser("ack", help="acknowledge an event after handling it")
    command.add_argument("seq", type=int)
    commands.add_parser("status", help="show registered workers and watcher health")
    command = commands.add_parser("decision", help="record a recommendation for a decision waiting on Drew")
    command.add_argument("name")
    command.add_argument("recommendation")
    command.add_argument("--kind", choices=DECISION_KINDS, default="product",
                         help="which kind of decision this is (default: product)")
    command = commands.add_parser("queue-add", help="add or update a standalone decision waiting on Drew")
    command.add_argument("title", help="short title shown in the Insight panel and status")
    command.add_argument("recommendation", help="one-line coordinator recommendation")
    command.add_argument("--kind", choices=QUEUE_DECISION_KINDS, default="product",
                         help="decision category (default: product)")
    command.add_argument("--detail", help="supporting context, PR number, or link")
    command.add_argument("--source", help="originating lane or employee (e.g. c24-strategy, teammate-b)")
    command.add_argument("--id", dest="item_id", help="stable slug id (updates existing item if already open)")
    command.add_argument("--agent", help="optional herdr agent name to jump to on Enter in the Insight panel")
    command = commands.add_parser("queue-resolve", help="clear a resolved item from the decision queue")
    command.add_argument("item_id", help="id of the queued decision to resolve")
    command = commands.add_parser("queue-list", help="list open items in the decision queue")
    command.add_argument("--all", dest="all_lanes", action="store_true",
                         help="show queued decisions across every lane")
    for name in ("nudge", "resume", "relay"):
        command = commands.add_parser(name)
        command.add_argument("name")
        if name == "relay":
            command.add_argument("text")
            command.add_argument("--token", required=True, help="state token of the question being answered")
            command.add_argument("--dismiss-form", action="store_true",
                                 help="close the open form with Esc, then send the text as a prompt "
                                      "(for multi-select or multi-tab forms a relay cannot answer)")
        command.add_argument("--action-id", help="reuse this id when replaying the same action")
    command = commands.add_parser("fresh", help="rotate a settled worker from its bound handoff note")
    command.add_argument("name", help="agent name or issue number")
    command.add_argument("--prepare", action="store_true", help="bind a correction handoff note")
    command.add_argument("--reason", help="record why the worker is rotating")
    command.add_argument("--token", help="require the worker's current state token")
    command = commands.add_parser("forget", help="stop tracking an adopted session without closing or "
                                  "touching it (for a duplicate or mistaken registration)")
    command.add_argument("name")
    command = commands.add_parser("handoff", help="move a worker to another coordinator lane")
    command.add_argument("name")
    command.add_argument("target_lane")
    command = commands.add_parser("message", help="send a durable message to another coordinator lane")
    command.add_argument("target_lane")
    command.add_argument("text")
    command = commands.add_parser("wyrd-send", help="send a message to an allowlisted Wyrd employee")
    command.add_argument("employee")
    command.add_argument("text")
    command.add_argument("--subject", help="optional subject line for thread routing")
    command.add_argument("--file", "-f", dest="files", action="append", default=[],
                         help="attach a file (repeatable)")
    command.add_argument("--wake", choices=("next", "now"), default="next",
                         help="wake employee on next scheduled wake (default) or immediately")
    commands.add_parser("go", help="clear all worker holds on Drew's go")
    command = commands.add_parser("revive-watchers",
                        help="at logon: relaunch each repository's watcher behind a hold, if it has live workers")
    command.add_argument("--quiet-noop", action="store_true",
                         help="suppress stdout when nothing was revived (for scheduled launchd runs)")
    command = commands.add_parser("cleanup", help="close merged/abandoned workers and remove clean merged worktrees")
    cleanup_mode = command.add_mutually_exclusive_group()
    cleanup_mode.add_argument("--abandon", metavar="NAME_OR_ISSUE",
                              help="mark this worker (agent name or issue number) abandoned before cleaning")
    cleanup_mode.add_argument("--merged-pr", nargs=2, metavar=("NAME_OR_ISSUE", "PR"),
                              help="this finished worker's (agent name or issue number) work merged as PR "
                                   "(verified on GitHub) before cleaning")
    cleanup_mode.add_argument("--closeout", action="store_true",
                              help="clean merged issue workers only when no follow-up work is found")
    command = commands.add_parser("gc", help="prune missing worktree registrations, old push logs, and check sweep health")
    command.add_argument("--apply", action="store_true",
                         help="apply pruning and delete >24h orphan push logs (default is dry-run)")
    command = commands.add_parser("retire-legacy", help="archive the old shared coordinator state")
    command.add_argument("--abandon", metavar="NAME", action="append", default=[],
                         help="acknowledge a lost legacy worker (repeat for each name)")
    command = commands.add_parser("dropbox", help="transfer the fixer compile copy")
    dropbox_commands = command.add_subparsers(dest="dropbox_command", required=True)
    dropbox_commands.add_parser("push", help="export and upload from the sorter computer")
    dropbox_commands.add_parser("pull", help="download and validate the local compile copy")
    command = commands.add_parser("config", help="show or update this repository's configuration")
    config_commands = command.add_subparsers(dest="config_command", required=True)
    config_commands.add_parser("show", help="show configuration as JSON")
    command = config_commands.add_parser("set", help="set a configuration value")
    command.add_argument("key")
    command.add_argument("value")
    command = commands.add_parser("lane", help="manage coordinator workspace bindings")
    lane_commands = command.add_subparsers(dest="lane_command", required=True)
    command = lane_commands.add_parser("bind", help="bind this workspace to a named lane")
    command.add_argument("name")
    command = lane_commands.add_parser("contact", help="record this coordinator's messaging address")
    command.add_argument("address")
    command = lane_commands.add_parser("skill-read", help="record that this coordinator re-read SKILL.md")
    command.add_argument("hash", help="the SKILL.md version that status printed")
    for command in [*commands.choices.values(), *config_commands.choices.values(),
                    *lane_commands.choices.values(), *dropbox_commands.choices.values()]:
        command.add_argument("--repo", dest="repo_override", default=argparse.SUPPRESS,
                             help="repository path (defaults to the current directory)")
        command.add_argument("--legacy", action="store_true", default=argparse.SUPPRESS,
                             help="drain the old shared coordinator state")
    args = parser.parse_args(argv)
    try:
        if getattr(args, "legacy", False):
            if getattr(args, "repo_override", None) is not None:
                raise ValueError("--legacy cannot be combined with --repo")
            if args.command in {"start", "fill", "adopt", "start-adhoc"}:
                raise ValueError(f"{args.command} cannot run with --legacy; no new legacy work is allowed")
            if args.command in {"handoff", "message", "wyrd-send", "queue-add", "queue-resolve", "queue-list"}:
                raise ValueError(f"{args.command} cannot run with --legacy; legacy workers stay in the main lane")
            if not os.environ.get("HERDR_COORD_HOME"):
                # Draining must never create legacy state that would then lock out every repository.
                if args.command != "retire-legacy" and not (repo_root.base_root() / "registry.json").exists():
                    raise ValueError("--legacy found no legacy coordinator state to drain")
                os.environ["HERDR_COORD_HOME"] = str(repo_root.base_root())
        if args.command == "retire-legacy":
            result = _retire_legacy(args.abandon)
            print(json.dumps(result, ensure_ascii=False))
            return 1 if result["state"] == "refused" else 0
        if args.command == "revive-watchers":
            if getattr(args, "repo_override", None) is not None or getattr(args, "legacy", False):
                raise ValueError("revive-watchers covers every repository; it takes no --repo or --legacy")
            result = _revive_watchers()
            if result["state"] != "skipped":
                result["panels"] = _revive_panels()
            line = json.dumps(result, ensure_ascii=False)
            did_work = bool(result.get("results") or result.get("panels"))
            if not getattr(args, "quiet_noop", False) or did_work or result.get("state") != "revived":
                print(line)
            if did_work:
                # The logon task runs under pythonw, which has no console to read this from.
                with (repo_root.base_root() / "revive.log").open("a", encoding="utf-8") as log:
                    log.write(f"{datetime.now(timezone.utc).isoformat()} {line}\n")
            return 0
        if not os.environ.get("HERDR_COORD_HOME") and (repo_root.base_root() / "registry.json").exists():
            raise ValueError("Legacy coordinator state exists; run retire-legacy before using repository state")
        _select_state_root(args)
        if args.command == "dropbox":
            return _coordinator_command(args)
        legacy = getattr(args, "legacy", False)
        if args.command == "lane" and args.lane_command == "bind":
            args.lane_context = lanes.bind(args.name, legacy=legacy)
            args.lane = args.lane_context["lane"]
        else:
            repo = (getattr(args, "resolved_repo", None) or os.environ.get("HERDR_COORD_REPO")
                    or getattr(args, "repo_override", None) or getattr(args, "repo", None))
            try:
                args.lane_context = lanes.resolve_context(repo, legacy=legacy)
                args.lane = args.lane_context["lane"]
            except ValueError as exc:
                if args.command not in {"status", "go", "config", "launch-watcher", "watch-run", "revive-watchers", "queue-list", "gc"}:
                    raise
                args.lane = None
                args.lane_error = str(exc)
    except (OSError, ValueError) as exc:
        result = {"state": "refused", "detail": str(exc)}
        if args.command == "retire-legacy":
            result["drain"] = "Use --legacy on drain commands (ack, cleanup, resume, go, status, follow)."
        print(json.dumps(result, ensure_ascii=False))
        return 1
    if args.command != "start":
        return _coordinator_command(args)

    # A worker started with no watcher is never nudged, relayed or reported (example-repo #1892, 2026-10-14).
    try:
        watcher = _ensure_watcher(hold=True)
    except (OSError, TimeoutError) as exc:
        watcher = {"state": "launch_failed", "detail": str(exc)}
    if watcher is not None:
        print(json.dumps({"watcher": watcher}, ensure_ascii=False))
        if watcher.get("state") == "launch_failed":
            for issue in args.issues:
                print(json.dumps({"issue": issue, "state": "refused",
                                  "reason": "no watcher is running and none could be launched"}))
            return 1
    try:
        binding = registry.load()["tab_bindings"].get(args.lane_context.get("tab_id"), {})
        summaries = start.start_issues(args.repo, args.issues, lane=args.lane,
                                       tag=args.lane_context.get("tab_label"), contact=binding.get("contact"),
                                       **({"entry": args.entry} if args.entry is not None else {}))
    except Exception as exc:
        summaries = getattr(exc, "start_summaries", None) or [
            {"issue": issue, "state": "start_failed", "reason": str(exc)}
            for issue in args.issues
        ]
    for summary in summaries:
        print(json.dumps(summary, ensure_ascii=False))
    return 0


def _permission_retry(operation):
    """Retry like registry.replace_with_retry, for steps it has no helper for."""
    for attempt in range(registry._REPLACE_ATTEMPTS):
        try:
            return operation()
        except PermissionError:
            if attempt + 1 == registry._REPLACE_ATTEMPTS:
                raise
            time.sleep(registry._REPLACE_RETRY_DELAY * 2 ** attempt)


def _needs_watching(doc):
    import watch

    return bool(doc["queue"]) or any(worker.get("state") not in watch.TERMINAL_STATES
                                     for worker in doc["workers"].values())


def _ensure_watcher(*, hold):
    """Launch this repository's watcher when none is running; None when one already is.
    With `hold`, a gap while workers were live first opens the watcher_lost hold, so the new
    watcher reports but sends nothing to any worker until Drew says go."""
    import watch

    if watch.watcher_alive():
        return None
    held = bool(hold and _needs_watching(registry.load()))
    if held:
        watch._watcher_lost(time.time())
    outcome = {**watch.launch(), "hold": held}
    if outcome.get("state") in {"launched", "already_running"}:
        # Popen returns before the child holds its lock: until it does, work started now would be
        # unwatched, and a follow would see no watcher and open a hold mid-start. A watcher that
        # holds the lock but has not yet replaced a dead predecessor's heartbeat also reads as
        # not alive (already_running), so wait for it the same way.
        deadline = time.monotonic() + WATCHER_READY_SECONDS
        while not watch.watcher_alive():
            if time.monotonic() >= deadline:
                return {**outcome, "state": "launch_failed",
                        "detail": f"watcher pid {outcome.get('pid')} did not come up within {WATCHER_READY_SECONDS} seconds"}
            time.sleep(0.2)
    return outcome


def _herdr_server_running(ops):
    try:
        result = ops.herdr("status", "server", timeout=15)
    except (OSError, TimeoutError):
        return False
    return result.ok and re.search(r"(?m)^status:\s*running\s*$", result.stdout or "") is not None


def _revive_watchers(ops=None):
    """Relaunch the watcher of every repository that still has live workers, each behind its
    watcher_lost hold. Runs at logon and on a repeat, so it waits for herdr's server and does
    nothing where a watcher is already running."""
    import adapters

    ops = ops or adapters
    if not _herdr_server_running(ops):
        return {"state": "skipped", "reason": "herdr server is not running"}
    results = []
    for path in sorted((repo_root.base_root() / "repos").glob("*/registry.json")):
        home = path.parent
        os.environ["HERDR_COORD_HOME"] = str(home)
        try:
            doc = registry.load()
            if not _needs_watching(doc):
                continue
            repo = next((worker["repo_path"] for worker in doc["workers"].values()
                         if worker.get("repo_path")), None)
            if repo:
                os.environ["HERDR_COORD_REPO"] = repo
            else:
                os.environ.pop("HERDR_COORD_REPO", None)
            outcome = _ensure_watcher(hold=True)
            if outcome is not None:
                results.append({"state_root": str(home), **outcome})
        except Exception as exc:  # One repository's bad state must not stop the others.
            results.append({"state_root": str(home), "state": "failed", "detail": f"{type(exc).__name__}: {exc}"})
    return {"state": "revived", "results": results}


PANEL_HEADER = re.compile(r"^\S.*\s·\s+\S+\s*$")
SHELL_PROMPT = re.compile(r"[%$#>]\s*$")


def _revive_panels(ops=None):
    """Restart the insight panel in every pane labelled Insight that herdr restored as a bare
    shell. After a reboot herdr brings the pane back with a shell, not the panel (2026-12-07:
    all 16 coordinator panels sat at a prompt for 13 hours). Only a pane whose screen ends at a
    shell prompt is touched, so a live panel or anything else running there is left alone."""
    import adapters

    ops = ops or adapters
    try:
        listed = ops.herdr("pane", "list", timeout=15)
        panes = json.loads(listed.stdout or "{}").get("result", {}).get("panes", []) if listed.ok else []
    except (OSError, TimeoutError, ValueError):
        return []
    revived = []
    for pane in panes:
        if pane.get("label") != "Insight" or pane.get("agent"):
            continue
        try:
            screen = ops.herdr("pane", "read", pane["pane_id"], timeout=15)
        except (OSError, TimeoutError):
            continue
        lines = [line for line in (screen.stdout or "").splitlines() if line.strip()]
        if not screen.ok or not lines or PANEL_HEADER.match(lines[0]) or not SHELL_PROMPT.search(lines[-1]):
            continue
        panel = Path(__file__).resolve().parent / "insight_panel.py"
        try:
            ran = ops.herdr("pane", "run", pane["pane_id"], f'python3 "{panel}"', timeout=15)
        except (OSError, TimeoutError):
            continue
        if ran.ok:
            revived.append(pane["pane_id"])
    return revived


def _worker_blocker(kind, worker):
    return {"kind": kind, "agent_name": worker.get("agent_name"),
            "issue": worker.get("issue"), "state": worker.get("state")}


def _legacy_watcher_running(base):
    """Probe the old watcher's byte lock without creating or changing its file."""
    try:
        handle = (base / "watcher.lock").open("r+b")
    except FileNotFoundError:
        return False
    except PermissionError:
        return True
    with handle:
        try:
            oscompat.lock_byte(handle.fileno())
        except OSError:
            return True
        handle.seek(0)
        oscompat.unlock_byte(handle.fileno())
    return False


def _finish_retirement(base, receipt):
    blockers = _legacy_safety_blockers(base)
    if blockers:
        return _retirement_refused(blockers)
    hashes = receipt.get("sha256", {})
    if not isinstance(hashes, dict):
        hashes = {}
    for name in receipt["files"]:
        original = base / name
        if original.exists() and hashlib.sha256(original.read_bytes()).hexdigest() != hashes.get(name):
            blockers.append({"kind": "changed_legacy_file", "file": name,
                             "detail": "Original no longer matches its archived sha256"})
    if blockers:
        return _retirement_refused(blockers)
    # Keeping the registry until every other deletion succeeds keeps the CLI guard up.
    for name in sorted(receipt["files"], key=lambda name: (name == "registry.json", name)):
        _permission_retry(lambda: (base / name).unlink(missing_ok=True))
    return receipt


def _pending_retirement(base):
    for path in sorted(base.glob("legacy-*/retirement.json")):
        receipt = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(receipt, dict) or not isinstance(receipt.get("source_base"), str):
            raise ValueError(f"Invalid legacy retirement receipt: {path}")
        if repo_root.normalize(receipt["source_base"]) != repo_root.normalize(base):
            continue
        names = receipt.get("files")
        if not isinstance(names, list) or not all(
            isinstance(name, str) and Path(name).name == name
            and (name in _LEGACY_FILES or name.endswith(".tmp")) for name in names
        ):
            raise ValueError(f"Invalid legacy retirement file list: {path}")
        if any((base / name).exists() for name in names):
            return receipt
    return None


def _retirement_refused(blockers):
    return {"state": "refused", "blockers": blockers,
            "drain": "Use --legacy on drain commands (ack, cleanup, resume, go, status, follow)."}


def _legacy_safety_blockers(base):
    blockers = []
    if _legacy_watcher_running(base):
        blocker = {"kind": "watcher_running", "detail": "Legacy watcher is running"}
        try:
            heartbeat = json.loads((base / "heartbeat.json").read_text(encoding="utf-8"))
            if isinstance(heartbeat, dict) and "pid" in heartbeat:
                blocker["pid"] = heartbeat["pid"]
        except (OSError, ValueError):
            pass
        blockers.append(blocker)
    if (base / "transaction.json").exists():
        blockers.append({"kind": "interrupted_commit", "detail": "Legacy transaction.json is present"})
    return blockers


def _retire_legacy(abandon):
    """Check evidence without registry recovery, then archive before deleting."""
    base = repo_root.base_root().resolve()
    receipt = _pending_retirement(base)
    if receipt is not None:
        return _finish_retirement(base, receipt)
    path = base / "registry.json"
    if not path.exists():
        return {"state": "nothing_to_retire"}

    blockers = _legacy_safety_blockers(base)
    unacknowledged = []
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        if (not isinstance(doc, dict) or type(doc.get("version")) is not int or doc["version"] not in (1, 2, 3)
                or not isinstance(doc.get("queue"), list) or not isinstance(doc.get("workers"), dict)
                or any(not isinstance(worker, dict) or "issue" not in worker for worker in doc["queue"])
                or any(not isinstance(worker, dict) or not isinstance(worker.get("state"), str)
                       or not isinstance(worker.get("agent_name", ""), str)
                       for worker in doc["workers"].values())):
            raise ValueError("Invalid legacy registry shape or version")
        if doc["version"] == 1:
            ack_seq = doc.get("ack_seq")
        else:
            legacy_lanes = doc.get("lanes")
            if (not isinstance(legacy_lanes, dict) or set(legacy_lanes) != {"main"}
                    or not isinstance(legacy_lanes["main"], dict)
                    or (doc["version"] == 2 and
                        (not isinstance(doc.get("workspace_bindings"), dict) or doc["workspace_bindings"]))
                    or any(worker.get("lane") != "main"
                           for worker in [*doc["workers"].values(), *doc["queue"]])):
                raise ValueError("Invalid legacy lanes or workspace bindings")
            if doc["version"] == 3 and (not isinstance(doc.get("tab_bindings"), dict) or doc["tab_bindings"]):
                raise ValueError("Invalid legacy tab bindings")
            ack_seq = legacy_lanes["main"].get("ack_seq")
        if type(ack_seq) is not int or ack_seq < 0:
            raise ValueError("Invalid legacy handled position")
        try:
            with (base / "events.jsonl").open(encoding="utf-8") as events:
                for line in events:
                    if line.strip():
                        event = json.loads(line)
                        if not isinstance(event, dict) or type(event.get("seq")) is not int:
                            raise ValueError("Invalid legacy event sequence")
                        if event["seq"] > ack_seq:
                            unacknowledged.append(event["seq"])
        except FileNotFoundError:
            pass
    except (ValueError, UnicodeError) as exc:
        return _retirement_refused([*blockers, {"kind": "malformed_legacy_state", "detail": str(exc)}])
    if unacknowledged:
        blockers.append({"kind": "unacknowledged_events", "seqs": unacknowledged})
    if doc["queue"]:
        blockers.append({"kind": "queued_issues", "issues": [worker["issue"] for worker in doc["queue"]]})

    workers = list(doc["workers"].values())
    for worker in workers:
        if worker.get("state") in CLEANABLE_STATES:
            blockers.append(_worker_blocker("owes_cleanup", worker))
    for worker in workers:
        if worker.get("state") not in _RETIRABLE_STATES:
            blockers.append(_worker_blocker("active_worker", worker))
    abandoned = []
    lost_names = set()
    for worker in workers:
        if worker.get("state") != "lost":
            continue
        name = worker.get("agent_name")
        lost_names.add(name)
        if name not in abandon:
            blockers.append({"kind": "lost_worker", "agent_name": name, "issue": worker.get("issue"),
                             "detail": "Resume this lost worker or name it with --abandon"})
        else:
            abandoned.append({key: worker.get(key) for key in
                              ("agent_name", "issue", "repo_path", "worktree_path")})
    for name in dict.fromkeys(abandon):
        if name not in lost_names:
            blockers.append({"kind": "unknown_abandon", "agent_name": name,
                             "detail": "--abandon matches no lost legacy worker"})
    if blockers:
        return _retirement_refused(blockers)

    names = sorted({name for name in _LEGACY_FILES if (base / name).is_file()}
                   | {path.name for path in base.glob("*.tmp") if path.is_file()})
    archive = base / ("legacy-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ"))
    _permission_retry(lambda: archive.mkdir())
    for name in names:
        def copy():
            shutil.copyfile(base / name, archive / name)
            with (archive / name).open("r+b") as handle:
                os.fsync(handle.fileno())
        _permission_retry(copy)
    receipt = {"state": "retired", "archive": str(archive), "source_base": str(base),
               "files": names, "abandoned": abandoned,
               "sha256": {name: hashlib.sha256((archive / name).read_bytes()).hexdigest() for name in names}}
    temporary = archive / "retirement.tmp"
    def write_receipt():
        with temporary.open("w", encoding="utf-8", newline="\n") as handle:
            json.dump(receipt, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
    _permission_retry(write_receipt)
    registry.replace_with_retry(temporary, archive / "retirement.json")
    return _finish_retirement(base, receipt)


def _select_state_root(args):
    if os.environ.get("HERDR_COORD_HOME"):
        return
    override = getattr(args, "repo_override", None)
    positional = args.repo if args.command == "start" else None
    repo = repo_root.resolve_repo(override or positional or Path.cwd())
    if positional is not None:
        if override is not None and repo_root.normalize(repo_root.resolve_repo(positional)) != repo_root.normalize(repo):
            raise ValueError("start's positional repo and --repo must resolve to the same repository")
        args.repo = str(repo)
    args.resolved_repo = repo
    os.environ["HERDR_COORD_REPO"] = str(repo)
    os.environ["HERDR_COORD_HOME"] = str(repo_root.state_root(repo))


def _config_value(key, value):
    if key in ("dropbox_repo", "dropbox_dir"):
        import dropbox
        return dropbox.config_value(key, value)
    if key in ("wyrd_lane", "wyrd_employees", "wyrd_poll_seconds"):
        import wyrd_bridge
        return wyrd_bridge.config_value(key, value)
    if key == "permission_mode":
        return value
    if key == "draft_guard_check":
        if isinstance(value, str) and value.strip():
            return value.strip()
        raise ValueError("draft_guard_check must be a non-empty string")
    if key in {"cap", "fill_pr_brake", "fill_lane_cap"}:
        try:
            parsed = int(value)
            if parsed >= 1:
                return parsed
        except ValueError:
            pass
        raise ValueError(f"{key} must be an integer >= 1")
    if key == "fill_command":
        try:
            parsed = json.loads(value)
            if (isinstance(parsed, list) and parsed
                    and all(isinstance(arg, str) and arg.strip() for arg in parsed)
                    and any("{limit}" in arg for arg in parsed)
                    and any("{exclude}" in arg for arg in parsed)):
                return parsed
        except ValueError:
            pass
        raise ValueError("fill_command must be a JSON argv list of non-empty strings containing {limit} and {exclude}")
    if key == "stall_after_seconds":
        try:
            parsed = float(value)
            if math.isfinite(parsed) and parsed > 0:
                return parsed
        except ValueError:
            pass
        raise ValueError("stall_after_seconds must be a finite number > 0")
    if key == "no_ci_repos":
        try:
            parsed = json.loads(value)
            if isinstance(parsed, list) and all(
                isinstance(path, str) and Path(path).is_absolute() for path in parsed
            ):
                return parsed
        except ValueError:
            paths = [path.strip() for path in value.split(";")]
            if all(path and Path(path).is_absolute() for path in paths):
                return paths
        raise ValueError("no_ci_repos must be a JSON list of absolute paths or absolute paths separated by ;")
    raise ValueError(f"unknown configuration key: {key}")


def _print_extra_sessions(workers):
    import adapters

    worktrees = [(worker, Path(os.path.realpath(worker["worktree_path"]))) for worker in workers
                 if worker.get("issue") is not None and worker["state"] != "cleaned" and worker.get("worktree_path")]
    if not worktrees:
        return

    try:
        result = adapters.herdr("agent", "list", timeout=lanes.WORKSPACE_TIMEOUT)
    except (OSError, TimeoutError) as exc:
        reason = " ".join(str(exc).split()) or type(exc).__name__
        print(f"sessions: unknown ({reason})")
        return
    data = result.data.get("result") if isinstance(result.data, dict) else None
    agents = data.get("agents") if isinstance(data, dict) else None
    if not result.ok or not isinstance(agents, list) or any(not isinstance(agent, dict) for agent in agents):
        reason = " ".join((result.error_message or "").split()) or "invalid result.agents"
        print(f"sessions: unknown ({reason})")
        return

    live_sessions = []
    for agent in agents:
        if agent.get("agent") != "claude":
            continue
        session = agent.get("agent_session")
        session_id = (session.get("value") or None) if isinstance(session, dict) else None
        pane_id = agent.get("pane_id")
        if session_id or pane_id:
            directories = [Path(os.path.realpath(cwd))
                           for cwd in (agent.get("cwd"), agent.get("foreground_cwd")) if cwd]
            live_sessions.append((session_id, pane_id, directories))

    for worker, worktree in worktrees:
        sessions = {}
        for session_id, pane_id, directories in live_sessions:
            if any(directory == worktree or worktree in directory.parents for directory in directories):
                key = (session_id, None) if session_id else (None, pane_id)
                sessions.setdefault(key, pane_id)
        if len(sessions) > 1:
            current = worker.get("session_id") or ""
            extras = ",".join(f"{session_id[:8] if session_id else '-'}({pane_id or '-'})"
                              for (session_id, _), pane_id in sessions.items() if session_id != current)
            print(f"extra_sessions: #{worker['issue']}\t{len(sessions)} open\tcurrent={current[:8] or '-'}\textra={extras}")


def _coordinator_command(args):
    import registry

    if args.command == "dropbox":
        import dropbox
        repo = getattr(args, "resolved_repo", None) or os.environ.get("HERDR_COORD_REPO")
        result = getattr(dropbox, args.dropbox_command)(registry.load()["config"], repo)
        print(json.dumps(result, ensure_ascii=False))
        return 1 if result["state"] in ("refused", "failed") else 0

    import actions
    import start
    import watch

    legacy = getattr(args, "legacy", False)
    try:
        if args.command == "watch-run":
            return watch.run()
        if args.command == "follow":
            options = {key: True for key in ("compact", "quiet", "wake") if getattr(args, key)}
            if args.wake and not legacy:
                options["closeout"] = lambda beat: _auto_closeout(args.lane, beat=beat)
            return watch.follow(interval=args.interval, lane=args.lane, context=args.lane_context, **options)
        if args.command == "fill":
            import fill

            repo = (getattr(args, "resolved_repo", None) or repo_root.resolve_repo(
                os.environ.get("HERDR_COORD_REPO") or getattr(args, "repo_override", None) or Path.cwd()))
            result = fill.fill(repo, args.lane_context, ensure_watcher=_ensure_watcher)
            print(json.dumps(result, ensure_ascii=False))
            return 1 if result["state"] in {"refused", "failed"} else 0
        if args.command == "status":
            snapshot = lanes.read_snapshot(caller_pane_id=os.environ.get("HERDR_PANE_ID"))
            session_names = lanes.claude_session_names()
            doc = registry.load()
            repo = getattr(args, "resolved_repo", None)
            if repo is not None:
                print(f"repo: {repo_root.display_name(repo)} ({repo})")
            else:
                print(f"repo: (state root {registry._home()})")
            if getattr(args, "lane_error", None):
                print(f"this lane: unresolved ({args.lane_error})")
                print(f"lane resolution: {args.lane_error}")
            else:
                context = args.lane_context
                brief_file = repo_root.brief_path(registry._home(), args.lane)
                brief_note = (f"\tbrief={brief_file}" if brief_file.is_file()
                              else f"\tbrief=missing {brief_file}")
                if context["controller"] is None:
                    print(f"this lane: {args.lane} ({context['source']}){brief_note}")
                else:
                    source = context["source"]
                    if (source in {"tab label", "recovered by label"}
                            and lanes._slug(context["tab_label"]) != args.lane):
                        source = f"{source} (seen as {context['tab_label']})"
                    print(f"this lane: {args.lane} (tab {context['tab_id']}, "
                          f"session {lanes.short_controller(context['controller'])}, source {source}){brief_note}")
            if snapshot is None:
                print("ownership: unknown (herdr snapshot unavailable)")
            _print_extra_sessions(doc["workers"].values())
            probe_deadline = time.monotonic() + STATUS_PROBE_BUDGET
            for worker in [*doc["workers"].values(), *doc["queue"]]:
                identity = "adhoc" if worker.get("issue") is None else f"#{worker['issue']}"
                # An adopted session waiting for its next turn is recorded as awaiting_merge; it has no PR.
                shown = "idle" if worker.get("adhoc") and worker["state"] == "awaiting_merge" else worker["state"]
                line = f"{identity}\t{worker.get('agent_name') or '-'}\t{shown}\tPR={worker.get('pr') or '-'}\tlast_change={worker.get('last_change', '-')}"
                if worker.get("adhoc"):
                    line += f"\t{worker.get('title', '')}"
                if worker["state"] == "start_failed" and worker.get("agent_name"):
                    line += "\t" + _start_failed_session(worker, deadline=probe_deadline)
                line += f"\tlane={worker.get('lane', 'main')}\tlabel={lanes.worker_label(worker) or '-'}"
                if worker.get("state_token"):
                    line += f"\ttoken={worker['state_token']}"
                reasons = registry.followup_reasons(worker)
                if reasons:
                    line += f"\tfollowup={reasons[0]}"
                print(line)
            waiting = [worker for worker in doc["workers"].values()
                       if worker.get("drew_decision")
                       and worker["drew_decision"]["state_token"] == worker.get("state_token")]
            timestamp = time.time()
            for worker in sorted(waiting, key=lambda worker: worker["drew_decision"]["since"]):
                decision = worker["drew_decision"]
                identity = worker.get("title", "adhoc") if worker.get("issue") is None else f"#{worker['issue']}"
                age = int((timestamp - decision["since"]) / 60)
                recommendation = decision["recommendation"].replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
                recommendation = lanes.strip_control(recommendation, 300)
                workspace = lanes.workspace_label(worker.get("repo_path", ""), worker.get("lane", "main"),
                                                  worker.get("issue"), worker.get("title", ""),
                                                  tag=worker.get("label_tag"), letter=worker.get("letter")) or "-"
                kind = actions.DECISION_KINDS.get(decision.get("kind"), actions.DECISION_KINDS["product"])
                print(f"waiting on Drew:\t{kind}\t{identity}\t{worker['agent_name']}\tage={age}m"
                      f"\tlane={worker.get('lane', 'main')}\tworkspace={workspace}"
                      f"\t{recommendation}")
            queued_items = sorted(
                (item for item in (doc.get("decision_queue") or {}).values() if isinstance(item, dict)),
                key=lambda item: (item.get("since", 0), item.get("id", "")),
            )
            for item in queued_items:
                age = int((timestamp - item.get("since", timestamp)) / 60)
                kind = actions.QUEUE_DECISION_KINDS.get(item.get("kind"), actions.DECISION_KINDS["product"])
                title = lanes.strip_control(str(item.get("title", "")).replace("\r\n", " ").replace("\n", " "), 160)
                recommendation = lanes.strip_control(
                    str(item.get("recommendation", "")).replace("\r\n", " ").replace("\n", " "), 300)
                source = lanes.strip_control(str(item.get("source") or item.get("lane", "main")), 60)
                print(f"waiting on Drew:\t{kind}\t[queue:{item.get('id', '?')}]\t{title}\tage={age}m"
                      f"\tlane={item.get('lane', 'main')}\tsource={source}\t{recommendation}")
            backlog, newest_read = registry.lane_event_backlog(
                {name: lane["ack_seq"] for name, lane in doc["lanes"].items()})
            for name, lane in sorted(doc["lanes"].items()):
                lease = lane.get("follow_lease") or {}
                follower_live = watch.follower_alive(name, lane.get("follow_lease"))
                follower = "live" if follower_live else "absent"
                unhandled, routed_seqs = backlog[name]
                bindings = [(tab_id, binding) for tab_id, binding in doc["tab_bindings"].items()
                            if binding["lane"] == name]
                owner = next(((tab_id, binding) for tab_id, binding in bindings
                              if snapshot is None or lanes.owner_live(binding["controller"], snapshot)), None)
                tab_id, binding = owner or next(iter(bindings), (None, None))
                line = f"lane: {name}\tfollow={follower}\tunhandled={unhandled}\towner={owner[0] if owner else 'none'}"
                owner_agent = (owner[1].get("controller") or {}).get("agent") if owner else None
                if isinstance(owner_agent, str) and owner_agent.strip() and owner_agent.strip() != "claude":
                    line += f"\tagent={lanes.strip_control(owner_agent.strip(), 40)}"
                role = repo_root.brief_role(registry._home(), name)
                if role:
                    line += f"\trole={lanes.strip_control(role, 200)}"
                if owner and owner[1].get("contact"):
                    line += f"\tcontact={owner[1]['contact']}"
                    current_name = lanes.contact_stale(owner[1], session_names)
                    if current_name is not None:
                        line += f"\tcontact_stale={current_name}"
                if follower_live:
                    mismatches = []
                    if binding is None:
                        if lease.get("tab_id") is not None or lease.get("controller") is not None:
                            mismatches.append("no tab binding")
                    else:
                        if lease.get("tab_id") != tab_id:
                            mismatches.append("tab_id differs from binding")
                        if lease.get("controller") != binding["controller"]:
                            mismatches.append("controller differs from binding")
                    if mismatches:
                        line += "\tmismatch=" + "; ".join(mismatches)
                print(line)
                if snapshot is not None and owner is None and lane.get("bound_before"):
                    with registry.locked():
                        current = registry.load()
                        # Only events appended since the lock-free pass are read under the lock.
                        later = [event for event in registry._read_events(newest_read, name)
                                 if name in (registry.event_lanes(event) or [])]
                        acked = current["lanes"][name]["ack_seq"]
                        pending = registry.lane_pending_work(
                            current, name, events=[{"seq": seq} for seq in routed_seqs if seq > acked]
                            + [event for event in later if event["seq"] > acked])
                    if any(pending):
                        print(f"ownerless: {name}\t{lanes.pending_description(current, name, pending=pending)}")
            for name, hold in doc["holds"].items():
                print(f"hold: {name} since {hold.get('ts', '-') if isinstance(hold, dict) else '-'}")
            print(f"watcher: {watch.watcher_health()} (state root {registry._home()})")
            sweep_status = _sweep_health()
            if sweep_status["status"] in {"stale", "failures"}:
                detail = (f"{len(sweep_status['failures'])} run-level failure(s): {sweep_status['failures'][0]}"
                          if sweep_status["status"] == "failures"
                          else f"latest report is {sweep_status['age_hours']}h old")
                print(f"sweep: {sweep_status['status']} ({detail}; see {sweep_status['report_path']})")
            return 0
        if args.command == "lane":
            context = args.lane_context
            if args.lane_command == "contact":
                result = lanes.record_contact(context, args.address)
            elif args.lane_command == "skill-read":
                if legacy:
                    raise ValueError("lane skill-read cannot run with --legacy")
                result = lanes.record_skill_read(context, args.hash)
            else:
                result = {"state": "bound", "lane": args.lane, "tab_id": context["tab_id"],
                          "pane_id": context["pane_id"],
                          "session": lanes.short_controller(context["controller"]) if context["controller"] else None,
                          "source": "explicit"}
        elif args.command == "config":
            if args.config_command == "set":
                value = _config_value(args.key, args.value)
                registry.update(lambda doc: doc["config"].update({args.key: value}))
            result = registry.load()["config"]
        elif args.command == "event":
            result = next((event for event in registry.read_events(args.seq - 1, lane=args.lane)
                           if event["seq"] == args.seq), None) if args.seq > 0 else None
            if result is None and args.seq > 0:
                result = registry.archived_event(args.seq, args.lane)
            if result is None:
                raise ValueError(f"No event exists with sequence {args.seq}")
        elif args.command == "ack":
            if args.seq < 0:
                raise ValueError("sequence must be nonnegative")
            registry.ack(args.seq, lane=args.lane)
            result = {"ack_seq": registry.load()["lanes"][args.lane]["ack_seq"]}
        elif args.command == "launch-watcher":
            result = watch.launch()
        elif args.command == "go":
            result = actions.go()
            # Drew's go covers the gap: a missing watcher comes back with no new hold. Legacy
            # state is only drained, and retire-legacy refuses while its watcher runs.
            watcher = None if legacy else _ensure_watcher(hold=False)
            if watcher is not None:
                result["watcher"] = watcher
                if watcher.get("state") == "launch_failed":
                    # The holds are cleared but nothing watches the workers: say so, and fail.
                    result["state"] = "launch_failed"
        elif args.command == "restart":
            # A missing watcher opens its hold first, which makes restart refuse until go.
            watcher = None if legacy else _ensure_watcher(hold=True)
            if watcher is not None:
                print(json.dumps({"watcher": watcher}, ensure_ascii=False))
            result = start.restart(args.name, lane=args.lane)
        elif args.command in {"adopt", "start-adhoc"}:
            repo = (getattr(args, "resolved_repo", None) or os.environ.get("HERDR_COORD_REPO")
                    or getattr(args, "repo_override", None) or Path.cwd())
            if args.command == "adopt":
                result = start.adopt(repo, args.name, label=args.label, lane=args.lane,
                                     tag=args.lane_context.get("tab_label"),
                                     caller_pane_id=args.lane_context.get("pane_id"),
                                     cross_repo=args.cross_repo)
            else:
                binding = registry.load()["tab_bindings"].get(args.lane_context.get("tab_id"), {})
                result = start.start_adhoc(repo, args.label, lane=args.lane,
                                           tag=args.lane_context.get("tab_label"), contact=binding.get("contact"),
                                           caller_pane_id=args.lane_context.get("pane_id"),
                                           branch=args.branch, base=args.base)
            try:
                watcher = _ensure_watcher(hold=True)
            except (OSError, TimeoutError) as exc:
                watcher = {"state": "launch_failed", "detail": str(exc)}
            if watcher is not None:
                result = {**result, "watcher": watcher}
        elif args.command == "cleanup":
            result = _cleanup(args.abandon, merged_pr=args.merged_pr, closeout=args.closeout, lane=args.lane)
        elif args.command == "gc":
            repo = (getattr(args, "resolved_repo", None) or os.environ.get("HERDR_COORD_REPO")
                    or getattr(args, "repo_override", None) or Path.cwd())
            result = _gc(repo, apply=args.apply)
        elif args.command == "handoff":
            result = actions.handoff(args.name, args.target_lane, lane=args.lane)
        elif args.command == "message":
            result = actions.message(args.target_lane, args.text, lane=args.lane,
                                     controller=args.lane_context.get("controller"))
        elif args.command == "wyrd-send":
            import wyrd_bridge
            result = wyrd_bridge.send(
                args.employee, args.text, lane=args.lane, subject=args.subject,
                files=args.files, wake=args.wake, controller=args.lane_context.get("controller"),
            )
        elif args.command == "forget":
            result = actions.forget(args.name, lane=args.lane)
        elif args.command == "fresh":
            result = actions.fresh(args.name, prepare=args.prepare, reason=args.reason,
                                   state_token=args.token, lane=args.lane)
            print(json.dumps(result, ensure_ascii=False))
            return 0 if result["state"] in {"delivered", "prepared"} else 1
        elif args.command == "relay":
            result = actions.relay(args.name, args.text, state_token=args.token, action_id=args.action_id,
                                   dismiss_form=args.dismiss_form, lane=args.lane)
            # Every relay result names its outcome in `state`: an action record's own `status`
            # (delivered, delivery_unknown, failed), or queued / relay_pending.
            result = {"state": result.get("status"), **result} if "state" not in result else result
            print(json.dumps(result, ensure_ascii=False))
            return 1 if result["state"] == "failed" else 0
        elif args.command == "decision":
            result = actions.record_decision(args.name, args.recommendation, kind=args.kind, lane=args.lane)
        elif args.command == "queue-add":
            result = actions.queue_add(
                args.title, args.recommendation, kind=args.kind, detail=args.detail,
                source=args.source, item_id=args.item_id, agent=args.agent, lane=args.lane,
            )
        elif args.command == "queue-resolve":
            result = actions.queue_resolve(args.item_id, lane=args.lane)
        elif args.command == "queue-list":
            result = actions.queue_list(lane=args.lane, all_lanes=args.all_lanes)
        else:
            result = getattr(actions, args.command)(args.name, action_id=args.action_id, lane=args.lane)
        print(json.dumps(result, ensure_ascii=False))
        return 1 if (result.get("state") == "launch_failed"
                     or result.get("watcher", {}).get("state") == "launch_failed") else 0
    except (actions.ActionError, start.StartError, ValueError, TimeoutError) as exc:
        print(json.dumps({"state": "refused", "detail": str(exc)}, ensure_ascii=False))
        return 1


# status stays quick when herdr is slow: short probes, and no more probing once the budget is spent.
STATUS_PROBE_TIMEOUT = 5
STATUS_PROBE_BUDGET = 15


def _start_failed_session(worker, ops=None, *, deadline=None):
    """Whether a failed start left its session open, which otherwise sits idle and unseen."""
    import adapters
    import finish

    ops = ops or adapters
    name = worker["agent_name"]
    remaining = STATUS_PROBE_TIMEOUT if deadline is None else min(STATUS_PROBE_TIMEOUT, deadline - time.monotonic())
    if remaining <= 0:
        return "session=unknown (status time budget spent)"
    try:
        result = ops.herdr("agent", "get", name, timeout=remaining)
    except (OSError, TimeoutError):
        return "session=unknown"
    if result.ok:
        return f"session=OPEN (restart {name}, or cleanup --abandon {name} to close it)"
    return "session=closed" if finish._missing(result, "agent") else "session=unknown"


def _cleanup(abandon=None, *, merged_pr=None, closeout=False, lane="main", ops=None, between=None):
    """Clean eligible workers; finish.cleanup refuses unless merged (or abandoned) and either
    exited or idle. A bare cleanup finishes this lane's eligible workers; one that
    names a worker (--abandon or --merged-pr) cleans only that worker, so a worker parked on
    purpose is never swept up with it (example-repo #2394, 2026-10-20)."""
    import actions
    import adapters
    import finish
    import registry

    ops = ops or adapters
    if abandon and merged_pr:
        raise ValueError("name one worker: use --abandon or --merged-pr, not both")
    if closeout and (abandon or merged_pr):
        raise ValueError("--closeout cannot be combined with --abandon or --merged-pr")
    only = abandon or (merged_pr[0] if merged_pr else None)
    named_worker = None
    if only:
        workers = registry.load()["workers"].values()
        matches = [w for w in workers if w.get("agent_name") == str(only)]
        # An adopted agent name may have belonged to a cleaned issue worker.
        live_matches = [w for w in matches if w.get("state") != "cleaned"]
        if live_matches:
            matches = live_matches
        if not matches:
            matches = [w for w in workers if w.get("issue") is not None
                       and str(w["issue"]) == str(only).removeprefix("#")]
        if not matches:
            raise ValueError(f"no worker named {only}")
        if len(matches) != 1:
            raise ValueError(f"expected one worker matching {only}, found {len(matches)}")
        named_worker = matches[0]
        lanes.check_worker_lane(named_worker, lane)
        if merged_pr and named_worker.get("adhoc"):
            raise ValueError("adhoc workers have no merged PR proof; use cleanup --abandon")
    number = None
    if merged_pr:
        name, number = merged_pr
        if not number.lstrip("#").isdigit():
            raise ValueError(f"PR must be a number, not {number!r}")
        number = int(number.lstrip("#"))
        worker = named_worker
        if worker.get("state") not in finish.MERGE_MARKABLE_STATES:
            raise ValueError(f"{name} is {worker.get('state')}; only a finished or lost worker can be marked merged")
        merged, reason = finish.named_pr_merged(worker, number, ops)
        if not merged:
            raise ValueError(reason)

    results = []
    workers = [named_worker] if only else registry.load()["workers"].values()
    for worker in workers:
        if between is not None:
            between()
        if only is None and worker.get("adhoc") and not closeout:
            continue
        if only is None and worker.get("lane", "main") != lane:
            continue
        if worker.get("state") == "cleaned":
            continue
        def eligible_for(candidate):
            return (candidate.get("state") in CLEANABLE_STATES or candidate.get("abandoned") is True
                    or (finish.merged_pr_applies(candidate) and candidate.get("state") in finish.MERGE_MARKABLE_STATES)
                    # Closeout's merged-PR and follow-up checks are the proof an ended worker lacked; a
                    # worker typed into to mark its PR Ready often settles this way (bug report #3).
                    or (closeout and candidate.get("state") == "ended_without_proof"))

        eligible = eligible_for(worker)
        # An interrupted cleanup is judged as the state it was claimed from.
        claimed = (worker.get("cleanup_from") or {}) if worker.get("state") == "cleaning" else {}
        as_claimed = {**worker, "state": claimed.get("state"), "state_token": claimed.get("state_token")}
        if (claimed and only is None and claimed.get("state") == "ended_without_proof"
                and not eligible_for(as_claimed)):
            continue  # an interrupted closeout claim; only closeout may finish it
        adhoc_close = None
        if closeout:
            candidate = as_claimed if claimed else worker
            if not eligible_for(candidate):
                continue
            if (candidate.get("state") != "ended_without_proof" if worker.get("adhoc")
                    else worker.get("issue") is None):
                continue  # an ad-hoc session closes here only once settled
            if claimed and lanes.claim_owner_alive(claimed.get("owner")):
                continue
            if worker.get("adhoc"):
                decided = finish.adhoc_closeout(candidate, registry.load(), ops, time.time())
                if decided is None:
                    continue
                reasons, pr = decided
                adhoc_close = {"pr": pr}
            else:
                checked = {}
                reasons = finish.followup_reasons(candidate, registry.load(), ops, checked)
                if reasons is None:
                    continue
            if reasons:
                # The note names the PR its check read, so a later hold on another PR is told apart.
                followup = {"reasons": reasons, "checked_at": time.time(),
                            "pr": adhoc_close["pr"] if adhoc_close else checked.get("pr")}
                with registry.locked():
                    doc = registry.load()
                    current = doc["workers"][worker["worker_id"]]
                    if (current.get("state"), current.get("state_token"), current.get("lane", "main")) != (
                            worker.get("state"), worker.get("state_token"), lane):
                        results.append({"issue": worker.get("issue"), "cleaned": False,
                                        "reason": "worker changed state during closeout"})
                        continue
                    if current.get("state") == "cleaning":
                        # A dead cleanup's claim this closeout now holds open: give the worker back its
                        # settled state, so the watcher and relays can reach it again.
                        _unclaim(current)
                    # The note holds only for the settled state it was computed for (registry.followup_reasons).
                    followup["token"] = current.get("state_token")
                    kept = [reason for reason in registry.followup_reasons(current)
                            if not registry.lookup_failed(reason)]
                    prior_pr = current["followup"].get("pr") if kept else None
                    if (kept and any(registry.lookup_failed(reason) for reason in reasons)
                            and followup["pr"] in (None, prior_pr)):
                        # A lookup that failed cannot clear a hold found earlier for this settle and PR;
                        # dropping it would make the next good lookup report that hold as new (c14-email,
                        # 2026-12-04: a flaky gh woke the coordinator again and again with one hold).
                        followup.update(reasons=list(dict.fromkeys([*kept, *reasons])), pr=prior_pr)
                    current["followup"] = followup
                    registry.save(doc)
                results.append({"issue": worker.get("issue"), "cleaned": False, "followup": followup})
                continue
        if worker.get("state") == "cleaning":
            claimed_from = worker.get("cleanup_from") or {}
            if lanes.claim_owner_alive(claimed_from.get("owner")):
                results.append({"issue": worker.get("issue"), "cleaned": False,
                                "reason": "another cleanup is in progress for this worker"})
                continue
            # An interrupted cleanup (its process is gone): take the claim over, then carry on as
            # the state it was claimed from.
            claim = _claim_for_cleanup(worker, takeover=True, lane=lane,
                                       abandon=bool(abandon), merged_pr=number, adhoc_close=adhoc_close)
            worker = {**worker, "state": claimed_from.get("state"), "state_token": claimed_from.get("state_token")}
        elif only is None and not eligible:
            continue
        else:
            claim = _claim_for_cleanup(worker, lane=lane, abandon=bool(abandon), merged_pr=number,
                                       adhoc_close=adhoc_close)
        if claim is None:
            queued = len(actions.queued_parts(registry.load()["workers"][worker["worker_id"]]))
            reason = (f"{queued} relay(s) are queued for this worker and go in at its next turn boundary; "
                      "cleanup --abandon drops them and reports their text" if queued and not abandon
                      else "worker changed state during cleanup; nothing was closed")
            results.append({"issue": worker.get("issue"), "cleaned": False, "reason": reason})
            continue
        # The persisted worker is `cleaning`; finish checks the state and token it was claimed from,
        # together with any authorization just written by that same claim.
        worker = {**registry.load()["workers"][worker["worker_id"]],
                  "state": worker["state"], "state_token": worker.get("state_token")}
        outcome = finish.cleanup(worker, ops=ops)
        dropped = _release_cleanup_claim(worker["worker_id"], claim, cleaned=bool(outcome.get("cleaned")))
        results.append({"issue": worker.get("issue"), **outcome, **({"dropped_relays": dropped} if dropped else {})})
    return {"state": "cleanup", "results": results}


def _claim_for_cleanup(worker, *, takeover=False, lane=None, abandon=False, merged_pr=None, adhoc_close=None):
    """Move the worker to `cleaning` only if it is unchanged, so the watcher, a relay or a reopen
    cannot revive it while cleanup closes its window (they all require the old state token).
    Returns the claim's token, or None. A takeover re-claims a `cleaning` worker whose owner died."""
    import start
    import uuid

    token = uuid.uuid4().hex
    owner = start._process_identity(os.getpid())
    claimed = []

    def claim(doc):
        current = doc["workers"][worker["worker_id"]]
        lanes.check_worker_lane(current, lane)
        if (current.get("state"), current.get("state_token")) != (worker.get("state"), worker.get("state_token")):
            return
        if current.get("queued_relay") and not abandon:
            return  # Drew's queued words still go to this worker; only --abandon drops them
        if takeover:
            current["cleanup_from"] = {**current.get("cleanup_from", {}), "owner": owner}
        else:
            current["cleanup_from"] = {"state": current["state"], "state_token": current.get("state_token"),
                                       "owner": owner}
        if abandon:
            current["abandoned"] = True
        if adhoc_close is not None:
            decision = current.get("drew_decision") or {}
            if decision and decision.get("state_token") == current["cleanup_from"].get("state_token"):
                # Recorded after closeout looked: a decision of Drew's waits on it, so it stays open
                # (a taken-over claim gives the worker back its settled state).
                _unclaim(current)
                return
            # Closeout's check of an ad-hoc session, tied to this settle like a merged-PR mark.
            current["closeout"] = {"token": current["cleanup_from"].get("state_token"), "pr": adhoc_close["pr"]}
            if adhoc_close["pr"] is not None:
                current["pr"] = adhoc_close["pr"]
        if merged_pr is not None:
            # Tied to this settle: reopening and finishing again invalidates the mark.
            current.update(pr=merged_pr, merged_pr_named=True,
                           merged_pr_token=current["cleanup_from"].get("state_token"))
        current.update(state="cleaning", state_token=token, last_change=time.time())
        claimed.append(token)

    registry.update(claim)
    return claimed[0] if claimed else None


def _release_cleanup_claim(worker_id, claim, *, cleaned):
    """Finish this claim: `cleaned`, or back to the claimed-from state when cleanup refused.
    Returns the texts of any queued relays a clean dropped (an --abandon claim allows them)."""
    import actions

    dropped = []

    def release(doc, events):
        current = doc["workers"][worker_id]
        if current.get("state") != "cleaning" or current.get("state_token") != claim:
            return  # someone else holds the worker now
        if cleaned:
            current.pop("cleanup_from", None)
            current.update(state="cleaned", last_change=time.time())
            dropped.extend(actions.drop_queue(current, events, reason="cleanup --abandon"))
            events.append(("worker_cleaned", {"worker_id": worker_id, "issue": current.get("issue")}))
        else:
            _unclaim(current)

    registry.update_with_events(release)
    return dropped


def _unclaim(current):
    """Undo a cleanup claim in place: back to its claimed-from state, without its closeout mark or the
    PR that mark set (a later --abandon must not cite it)."""
    claimed_from = current.pop("cleanup_from", None)
    if (current.pop("closeout", None) or {}).get("pr") is not None:
        current.pop("pr", None)
    if claimed_from and current.get("state") == "cleaning":
        current.update(state=claimed_from.get("state"), state_token=claimed_from.get("state_token"))


def _auto_closeout(lane, *, beat=None):
    """follow --wake's closeout: the workers it closed or newly held open, which the coordinator must
    hear about; [] when nothing changed."""

    def held(worker):
        # A failed lookup is retried at the next closeout rather than reported, alone or beside a hold.
        if worker.get("state") == "cleaning":
            # A dead claim closeout may give back: its note belongs to the settle it was claimed from.
            worker = {**worker, "state_token": (worker.get("cleanup_from") or {}).get("state_token")}
        reasons = [reason for reason in registry.followup_reasons(worker) if not registry.lookup_failed(reason)]
        return reasons, (worker["followup"].get("pr") if reasons else None)

    before = {worker_id: (worker.get("state"), *held(worker))
              for worker_id, worker in registry.load()["workers"].items()}
    _cleanup(closeout=True, lane=lane, between=beat)
    news = []
    for worker_id, worker in registry.load()["workers"].items():
        if worker.get("lane", "main") != lane or worker_id not in before:
            continue
        old_state, old_reasons, old_pr = before[worker_id]
        reasons, pr = held(worker)
        entry = {"agent_name": worker.get("agent_name"), "issue": worker.get("issue"),
                 "label": lanes.worker_label(worker)}
        if worker.get("state") == "cleaned" and old_state != "cleaned":
            news.append({**entry, "cleaned": True, "pr": worker.get("pr")})
        elif worker.get("state") != "cleaned" and reasons and (set(reasons) - set(old_reasons) or pr != old_pr):
            # A reason not held before, or a hold on another PR, is news; one that shrank or reordered is not.
            news.append({**entry, "cleaned": False, "followup": reasons})
    return news


SWEEP_REPORT_PATH = Path.home() / ".claude" / "worktree-sweep" / "reports" / "latest.md"
SWEEP_STALE_HOURS = 36
STALE_PUSH_LOG_SECONDS = 24 * 3600


def _sweep_health(*, report_path=None, now=None):
    """Read the nightly worktree-sweep report and flag stale reports or run-level failures."""
    path = Path(report_path) if report_path is not None else SWEEP_REPORT_PATH
    now = time.time() if now is None else now
    if not path.is_file():
        return {"status": "missing", "report_path": str(path), "age_hours": None, "failures": []}
    try:
        age_hours = round(max(0.0, now - path.stat().st_mtime) / 3600, 1)
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return {"status": "failures", "report_path": str(path), "age_hours": None, "failures": [str(exc)]}
    failures = []
    in_failures = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped == "## Run-level failures":
            in_failures = True
            continue
        if in_failures:
            if stripped.startswith("## ") or stripped == "Warnings:":
                break
            if stripped.startswith("- "):
                failures.append(stripped[2:].strip().strip("` "))
    if failures:
        return {"status": "failures", "report_path": str(path), "age_hours": age_hours, "failures": failures}
    if age_hours > SWEEP_STALE_HOURS:
        return {"status": "stale", "report_path": str(path), "age_hours": age_hours, "failures": []}
    return {"status": "ok", "report_path": str(path), "age_hours": age_hours, "failures": []}


def _gc(repo, *, apply=False, ops=None, report_path=None, now=None):
    """Prune missing worktree registrations, remove >24h orphan push logs, and report sweep health."""
    import adapters

    ops = ops or adapters
    now = time.time() if now is None else now
    repo_path = Path(repo).resolve()
    starting = any(w.get("state") == "starting" for w in registry.load()["workers"].values())
    prunable = []
    listed = ops.git("worktree", "list", "--porcelain", cwd=str(repo_path), timeout=30)
    if listed.ok:
        current_path = None
        for line in (listed.stdout or "").splitlines():
            if line.startswith("worktree "):
                current_path = line[len("worktree "):]
            elif line.startswith("prunable") and current_path:
                prunable.append(current_path)
    pruned = False
    if apply and prunable and not starting:
        res = ops.git("worktree", "prune", cwd=str(repo_path), timeout=30)
        pruned = bool(res.ok)
    stale_logs = []
    removed_logs = []
    prefix = f"{repo_path.name}-wt-"
    try:
        for entry in repo_path.parent.iterdir():
            if entry.is_file() and entry.name.startswith(prefix) and entry.name.endswith(".push.log"):
                try:
                    if now - entry.stat().st_mtime >= STALE_PUSH_LOG_SECONDS:
                        stale_logs.append(str(entry))
                        if apply:
                            entry.unlink()
                            removed_logs.append(str(entry))
                except OSError:
                    continue
    except OSError:
        pass
    return {
        "state": "gc",
        "apply": bool(apply),
        "repo": str(repo_path),
        "starting_workers": starting,
        "prunable_worktrees": prunable,
        "pruned": pruned,
        "stale_push_logs": stale_logs,
        "removed_push_logs": removed_logs,
        "sweep": _sweep_health(report_path=report_path, now=now),
    }


if __name__ == "__main__":
    raise SystemExit(main())
