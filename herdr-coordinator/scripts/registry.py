"""Versioned coordinator state and serialized, numbered events.

Use locked() around direct load/save pairs. update(), append_event(), read_events()
and ack() take that lock themselves; they must not be called inside locked().
"""

from __future__ import annotations

import gzip
import itertools
import json
import os
import re
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import oscompat
import repo_root

if sys.platform == "win32":
    import ctypes
    import msvcrt
    from ctypes import wintypes


_LOCK_RETRY_DELAY = 0.01
_REPLACE_ATTEMPTS = 6
_REPLACE_RETRY_DELAY = 0.025  # doubled per retry: up to ~0.8 s for a reader holding the file


def _home() -> Path:
    override = os.environ.get("HERDR_COORD_HOME")
    if override:
        return Path(override)
    return oscompat.default_state_base() / "herdr-coordinator"


@contextmanager
def locked(timeout=10):
    """Hold an exclusive lock on byte zero, including while exceptions unwind."""
    home = _home()
    home.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    with (home / "registry.lock").open("a+b") as handle:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        while True:
            handle.seek(0)
            try:
                oscompat.lock_byte(handle.fileno())
                break
            except OSError as exc:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Timed out acquiring registry lock") from exc
                time.sleep(min(_LOCK_RETRY_DELAY, remaining))
        try:
            _recover_transaction()
            yield
        finally:
            handle.seek(0)
            oscompat.unlock_byte(handle.fileno())


def _lane(ack_seq):
    return {"ack_seq": ack_seq, "follow_lease": None,
            "unattended_since": None, "last_alert_at": None}


def _validate_version(doc):
    if not isinstance(doc, dict) or type(doc.get("version")) is not int or doc["version"] not in (1, 2, 3):
        raise ValueError("Unsupported registry version")


def _migrate(doc):
    _validate_version(doc)
    if doc["version"] == 1:
        doc["lanes"] = {"main": _lane(doc.pop("ack_seq"))}
        doc["workspace_bindings"] = {}
        for worker in [*doc["workers"].values(), *doc["queue"]]:
            worker["lane"] = "main"
        doc["version"] = 2
    if doc["version"] == 2:
        for binding in doc.pop("workspace_bindings").values():
            doc["lanes"].setdefault(binding["lane"], _lane(doc["event_seq"]))["bound_before"] = True
        doc["tab_bindings"] = {}
        doc["version"] = 3
    # Old registries may still carry bindings to the retired storage manager.
    # Keep worker identity and lifecycle fields; no binding is needed to finish.
    for worker in [*doc["workers"].values(), *doc["queue"]]:
        for key in ("storage", "storage_release", "storage_next_action"):
            worker.pop(key, None)
    return doc


def _load_document() -> dict:
    try:
        # A flushed transaction is committed intent, even before its registry
        # replacement completes. Readers see that snapshot until recovery drains it.
        transaction = _pending_transaction()
        if transaction is not None:
            doc = transaction["doc"]
        else:
            doc = _read_json(_home() / "registry.json")
    except FileNotFoundError:
        return {
            "version": 3, "workers": {}, "queue": [], "holds": {},
            "actions": {}, "event_seq": 0, "notification_seq": 0, "config": {},
            "lanes": {"main": _lane(0)}, "tab_bindings": {},
        }
    _validate_version(doc)
    return doc


def load() -> dict:
    """Return a v3 view without writing, including before the first locked migration."""
    return _migrate(_load_document())


def _retry_permission(fn):
    """Windows refuses to replace, delete or open a file another process holds open."""
    for attempt in range(_REPLACE_ATTEMPTS):
        try:
            return fn()
        except PermissionError:
            if attempt + 1 == _REPLACE_ATTEMPTS:
                raise
            time.sleep(_REPLACE_RETRY_DELAY * 2 ** attempt)


def replace_with_retry(temp, dest):
    _retry_permission(lambda: os.replace(temp, dest))


if sys.platform == "win32":
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateFileW.restype = wintypes.HANDLE
    _kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    _kernel32.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                      wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    _GENERIC_READ = 0x80000000
    _SHARE_ALL = 0x1 | 0x2 | 0x4  # FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE
    _OPEN_EXISTING = 3
    _INVALID_HANDLE = wintypes.HANDLE(-1).value


    def _open_shared(path):
        """Open for reading without blocking a writer's replace or delete of the same file.

        Python's open() omits FILE_SHARE_DELETE, so a lock-free reader made os.replace and the
        journal delete fail with WinError 32; readers looping on load() could starve them outright.
        """
        handle = _kernel32.CreateFileW(str(path), _GENERIC_READ, _SHARE_ALL, None, _OPEN_EXISTING, 0, None)
        if handle == _INVALID_HANDLE:
            error = ctypes.get_last_error()
            raise ctypes.WinError(error) if error not in (2, 3) else FileNotFoundError(2, "No such file", str(path))
        try:
            descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY)
        except BaseException:
            _kernel32.CloseHandle(handle)  # ownership never passed to a descriptor
            raise
        return open(descriptor, encoding="utf-8")  # owns the descriptor from here, even on failure
else:
    def _open_shared(path):
        return open(path, encoding="utf-8")


def _read_json(path):
    def read():
        with _open_shared(path) as handle:
            return json.load(handle)

    # A file deleted while another reader holds it refuses new opens until that reader closes.
    return _retry_permission(read)


def save(doc):
    """Flush a temp file beside the registry, then replace with bounded retries."""
    _save_json(doc, _home() / "registry.json")


def _save_json(doc, destination):
    home = _home()
    home.mkdir(parents=True, exist_ok=True)
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="\n", dir=home,
            prefix="registry-", suffix=".tmp", delete=False,
        ) as handle:
            temp_path = Path(handle.name)
            json.dump(doc, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        replace_with_retry(temp_path, destination)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def update(fn) -> dict:
    return update_with_events(lambda doc, events: fn(doc))


def _pending_transaction():
    try:
        return _read_json(_home() / "transaction.json")
    except FileNotFoundError:
        return None


def _recover_transaction():
    """Finish committed intent under the caller's lock; never replay its callback."""
    transaction = _pending_transaction()
    if transaction is None:
        return
    _validate_version(transaction["doc"])
    path = _home() / "events.jsonl"
    last_seq = _last_event_seq(path)
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        for event in transaction["events"]:
            if event["seq"] > last_seq:
                handle.write(json.dumps(event, ensure_ascii=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    save(transaction["doc"])
    # A lock-free load() may be reading the journal at this moment.
    _retry_permission(lambda: (_home() / "transaction.json").unlink(missing_ok=True))


def update_with_events(fn, *, caller_lane="main") -> dict:
    """Mutate a document and collect (kind, payload) events in one locked commit.

    The callback takes (doc, events). Journal the full commit before appending
    events, then replace the registry. A crash at either boundary is recoverable.
    """
    with locked():
        doc = _load_document()
        before = json.dumps(doc, ensure_ascii=False)
        migrating = doc["version"] < 3
        _migrate(doc)
        pending = []
        fn(doc, pending)
        # Every stored worker and queued item carries a lane; pre-lane callers default to main.
        for worker in [*doc["workers"].values(), *doc["queue"]]:
            worker.setdefault("lane", "main")
        if not pending and not migrating:
            if json.dumps(doc, ensure_ascii=False) != before:
                save(doc)
            return doc
        seq = max(doc["event_seq"], _last_event_seq(_home() / "events.jsonl"))
        events = []
        for kind, payload in pending:
            seq += 1
            events.append({"seq": seq, "ts": datetime.now(timezone.utc).isoformat(),
                           "kind": kind, "payload": _event_payload(kind, payload),
                           **_route(doc, kind, payload, caller_lane)})
        doc["event_seq"] = seq
        _save_json({"doc": doc, "events": events}, _home() / "transaction.json")
        _recover_transaction()
        return doc


# A running, in-tool or starting snapshot never wakes a coordinator, and nothing reads these two
# copies of registry fields from an event; together they were 102 of 197 MB of the example-repo
# log (2026-12-15). The worker's own record keeps them.
_ROUTINE_STATES = frozenset({"running", "in_tool", "starting"})
_ROUTINE_UNSTORED = ("typed_prompts", "relay_request")


def _event_payload(kind, payload):
    if (kind == "worker_state" and isinstance(payload, dict) and payload.get("state") in _ROUTINE_STATES
            and any(field in payload for field in _ROUTINE_UNSTORED)):
        return {key: value for key, value in payload.items() if key not in _ROUTINE_UNSTORED}
    return payload


def _last_event_seq(path: Path) -> int:
    """Recover the sequence if a prior writer appended but died before save()."""
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            position = handle.tell()
            tail = b""
            while position:
                size = min(position, 4096)
                position -= size
                handle.seek(position)
                tail = handle.read(size) + tail
                content = tail.rstrip(b"\r\n")
                if b"\n" in content or position == 0:
                    return json.loads(content.rsplit(b"\n", 1)[-1])["seq"] if content else 0
    except FileNotFoundError:
        pass
    return 0


def _repo_event(kind, payload):
    return (kind.startswith(("watcher_", "herdr_", "hold_", "holds_"))
            or kind == "lane_unattended"
            or (kind == "technical_problem" and not payload.get("worker_id")))


def _route(doc, kind, payload, caller_lane):
    if _repo_event(kind, payload):
        return {"scope": "repo"}
    if kind == "worker_handoff":
        return {"lanes": list(dict.fromkeys((payload["from_lane"], payload["to_lane"])))}
    if kind == "lane_message":
        return {"lanes": [payload["to_lane"]]}
    if kind in {"wyrd_message", "wyrd_card"}:
        return {"lanes": [payload["to_lane"]]}
    if kind == "wyrd_sent":
        return {"lanes": [payload.get("from_lane") or caller_lane]}
    if kind == "issue_refused":
        return {"lanes": [caller_lane]}
    worker_id = payload.get("worker_id")
    worker = doc["workers"].get(worker_id) or next(
        (item for item in doc["queue"] if item.get("worker_id") == worker_id), {})
    return {"lanes": [worker.get("lane", "main")]}


def append_event(kind, payload, *, caller_lane="main") -> int:
    doc = update_with_events(lambda doc, events: events.append((kind, payload)), caller_lane=caller_lane)
    return doc["event_seq"]


def event_lanes(event):
    """The lanes an event is routed to, or None for a repository-wide event."""
    if event.get("scope") == "repo":
        return None
    if "lanes" in event:
        return event["lanes"]
    # Pre-upgrade events have no routing envelope, regardless of today's worker lane.
    return None if _repo_event(event.get("kind", ""), event.get("payload", {})) else ["main"]


# These known kinds can require coordinator action, depending on their payload.
ACTIONABLE_EVENT_KINDS = frozenset({
    "worker_state", "worker_start_failed", "checks_overdue", "worker_handoff", "lane_message",
    "wyrd_message", "wyrd_card",
    "lane_unattended", "herdr_lost", "watcher_lost", "watcher_exit", "watcher_hung",
    "technical_problem", "delivery_unknown", "send_refused", "delivery_failed", "action_superseded",
    "worker_storage", "worker_storage_pending", "relay_queue_dropped",
})

# These known kinds are always bookkeeping; unknown kinds must never be auto-acked.
BOOKKEEPING_EVENT_KINDS = frozenset({
    "worker_starting", "worker_phase", "session_discovered", "entry_action_recorded",
    "action_delivered", "session_changed", "watcher_slow", "holds_cleared", "issue_refused",
    "worker_cleaned", "worker_adopted", "worker_launch_intent", "worker_repointed", "worker_forgotten",
    "wyrd_sent",
    # The coordinator's own relay, queue and resend records (C2, 2026-11-29: an action_recorded
    # woke follow --wake as unknown_event in two lanes right after a relay).
    "action_recorded", "issue_queued", "entry_resent", "relay_queued",
    # A queued relay already typed by hand is dropped from the send, not lost.
    "queued_relay_already_typed",
})


# A fence opens at a line start and runs to its closing fence or, unclosed, to the end;
# then double, then single backtick spans.
_CODE_SPANS = re.compile(r"^[ \t]*```.*?(?:^[ \t]*```[^\n]*$|\Z)|``.*?``|`[^`\n]*`", re.S | re.M)


def followup_reasons(worker) -> list:
    """Why closeout last held this worker open, while the worker is still in the state that check saw.

    Closeout stamps its note with the worker's state_token. Every state change mints a new token,
    so a note outlives the state it was computed for only as a stale record, never as a reason shown
    (c15-build, 2026-12-01: an ended_without_proof hold still showed after Drew answered and the
    worker moved on). A note without a token predates the stamp and is treated as stale.
    """
    note = worker.get("followup") or {}
    token = note.get("token")
    if token is None or token != worker.get("state_token"):
        return []
    return list(note.get("reasons", []))


def lookup_failed(reason) -> bool:
    """A follow-up reason that only says closeout could not look; it is retried, never reported."""
    return reason.startswith("could not check")


def background_turn_asks(payload) -> bool:
    """Whether a waiting_background turn ended on a question rather than a status note.

    A worker writes a progress line every time it waits on its own background work
    ("the reviewers are running"), so a final message alone is no reason to wake
    (example-repo fixer lane, 2026-11-22: eight such wakes in 30 minutes). A question mark
    outside code is; code like `a?.b` is not. A question worded without one is not
    surfaced by this event; workers ask Drew through a form or with a question mark.
    """
    text = payload.get("final_message")
    return isinstance(text, str) and "?" in _CODE_SPANS.sub("", text)


def event_actionable(event) -> bool:
    """Whether this event needs coordinator attention; unknown kinds return False."""
    kind = event.get("kind")
    payload = event.get("payload", {})
    if kind in {"worker_state", "worker_start_failed"}:
        state = payload.get("state")
        return (state in {"question", "done", "start_failed", "start_interrupted", "lost", "stalled"}
                # A turn that ended by messaging its coordinator already woke it, unless it asks.
                or (state == "ended_without_proof"
                    # A handoff always wakes: the coordinator rotates it at once (Drew, 12-13).
                    and (bool(payload.get("handoff_note")) or not payload.get("replied_to_coordinator")
                         or background_turn_asks(payload)))
                or (state == "waiting_background" and background_turn_asks(payload))
                or (state == "awaiting_checks" and bool(payload.get("overdue"))))
    if kind == "technical_problem":
        return not payload.get("failed_iterations")
    if kind == "action_superseded":
        return payload.get("kind") == "relay"
    if kind == "worker_storage":
        return bool(payload.get("reason"))
    return kind in ACTIONABLE_EVENT_KINDS


def _visible(event, lane):
    routed = event_lanes(event)
    return lane is None or routed is None or lane in routed


def read_events(after_seq, *, lane="main") -> list[dict]:
    """Read this lane's events; lane=None is for the shared watcher/notification cursor."""
    with locked():
        load()  # Refuse an unsupported registry before reading its log.
        return _read_events(after_seq, lane)


def _read_events(after_seq, lane):
    events = []
    try:
        with (_home() / "events.jsonl").open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            position = handle.tell()
            tail = b""
            while position:
                size = min(position, 4096)
                position -= size
                handle.seek(position)
                lines = (handle.read(size) + tail).split(b"\n")
                tail = lines.pop(0)
                if position == 0:
                    lines.insert(0, tail)
                for line in reversed(lines):
                    if not line:
                        continue
                    event = json.loads(line)
                    if event["seq"] <= after_seq:
                        return list(reversed(events))
                    if _visible(event, lane):
                        events.append(event)
    except FileNotFoundError:
        return []
    return list(reversed(events))


def lane_event_backlog(acks: dict) -> tuple[dict, int]:
    """Each lane's unacknowledged events in one backward pass, without the lock.

    Returns ({lane: (visible, routed_seqs)}, newest_seq_read): `visible` counts what read_events(ack, lane) returns,
    and `routed_seqs` lists the events routed to that lane by name, as lane_pending_work counts
    them. status used to scan the log once per lane under the lock; with a 194 MB log that held
    the lock for about a minute and timed out every other coordinator (2026-12-14). The log is
    append-only, so a lock-free read is safe; a final line still being written is skipped, and a
    caller that needs it reads past `newest_seq_read` under the lock.
    """
    backlog = {lane: [0, []] for lane in acks}
    newest = None
    if not acks:
        return {}, 0
    floor = min(acks.values())

    def result():
        return ({lane: (count, list(reversed(seqs))) for lane, (count, seqs) in backlog.items()},
                floor if newest is None else newest)
    try:
        with (_home() / "events.jsonl").open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            position = handle.tell()
            tail = b""
            first = True
            while position:
                size = min(position, 1 << 20)
                position -= size
                handle.seek(position)
                lines = (handle.read(size) + tail).split(b"\n")
                tail = lines.pop(0)
                if position == 0:
                    lines.insert(0, tail)
                for line in reversed(lines):
                    if not line:
                        continue
                    try:
                        event = json.loads(line)
                    except ValueError:  # JSONDecodeError, or a torn multibyte character
                        if first:
                            first = False
                            continue  # an append in progress
                        raise
                    first = False
                    if newest is None:
                        newest = event["seq"]
                    if event["seq"] <= floor:
                        return result()
                    routed = event_lanes(event)
                    for lane, entry in backlog.items():
                        if event["seq"] > acks[lane]:
                            if routed is None or lane in routed:
                                entry[0] += 1
                            if routed is not None and lane in routed:
                                entry[1].append(event["seq"])
    except FileNotFoundError:
        pass
    return result()


ARCHIVE_MIN_BYTES = 8 << 20
ARCHIVE_KEEP_SECONDS = 2 * 24 * 60 * 60
ARCHIVE_MIN_EVENTS = 50
REGISTRY_ARCHIVE_MIN_BYTES = 512 << 10
REGISTRY_ARCHIVE_KEEP_SECONDS = 7 * 24 * 60 * 60
REGISTRY_ARCHIVE_KEEP_RECENT_CLEANED = 20
TERMINAL_ACTION_STATUSES = frozenset({"delivered", "confirmed", "superseded", "not_sent", "failed"})


def _archive_dir() -> Path:
    return _home() / "events-archive"


def _registry_archive_dir() -> Path:
    return _home() / "registry-archive"


def archive_events(*, now=None, min_bytes=None, keep_seconds=None, compress=False, min_events=1) -> dict:
    """Move events nobody still needs from events.jsonl into events-archive/, under the lock.

    Every reader walks the log backward to a cursor, and the watcher's unattended check starts
    from the oldest lane's ack, which a closed lane leaves near zero; so each poll read the whole
    197 MB log (example-repo, 2026-12-15). An event stays while it is newer than keep_seconds, past the
    watcher's notification cursor, or unacknowledged by a lane that would act on it: a lane it is
    routed to by name (lane_pending_work and the ownerless checks count those), or any lane for a
    repository-wide event that can wake a coordinator. The newest event always stays, because
    transaction recovery reads the last sequence from the file. Each run writes its moved events
    as one complete segment, durable before the log is replaced; a crash in between leaves the
    same events in two places, never in none. `event <seq>` and `ack` still find an archived event.
    The legacy shared root is never archived: retire-legacy reads its whole log.
    """
    min_bytes = ARCHIVE_MIN_BYTES if min_bytes is None else min_bytes
    keep_seconds = ARCHIVE_KEEP_SECONDS if keep_seconds is None else keep_seconds
    min_events = max(1, min_events)
    now = time.time() if now is None else now
    home = _home()
    path = home / "events.jsonl"
    receipt = {"archived": 0, "kept": 0, "archive": None}
    if os.path.realpath(home) == os.path.realpath(repo_root.base_root()):
        return receipt
    known = ACTIONABLE_EVENT_KINDS | BOOKKEEPING_EVENT_KINDS
    with locked():
        try:
            if path.stat().st_size < min_bytes:
                return receipt
        except FileNotFoundError:
            return receipt
        doc = load()
        cutoff = datetime.fromtimestamp(now - keep_seconds, timezone.utc)
        acks = {name: lane["ack_seq"] for name, lane in doc["lanes"].items()}
        notified = doc.get("notification_seq", 0)

        def needed(event):
            try:
                if datetime.fromisoformat(event["ts"]) >= cutoff:
                    return True
            except (KeyError, TypeError, ValueError):
                return True  # no readable time: keep it rather than guess its age
            if event["seq"] > notified:
                return True
            routed = event_lanes(event)
            if routed is None:
                return ((event_actionable(event) or event.get("kind") not in known)
                        and any(event["seq"] > ack for ack in acks.values()))
            return any(event["seq"] > acks.get(lane, event["seq"]) for lane in routed)

        archive_dir = _archive_dir()
        moved = []
        kept = 0
        temp_path = segment_temp = None
        try:
            archive_dir.mkdir(parents=True, exist_ok=True)
            # Stream it: the first pass over a 197 MB log must not hold the whole log in memory.
            # Record each temp path as soon as it exists, so a failure after it is cleaned up.
            descriptor, name = tempfile.mkstemp(dir=home, prefix="events-", suffix=".tmp")
            temp_path = Path(name)
            os.close(descriptor)
            descriptor, name = tempfile.mkstemp(dir=archive_dir, prefix="segment-", suffix=".tmp")
            segment_temp = Path(name)
            os.close(descriptor)
            with path.open("rb") as source, temp_path.open("wb") as out, segment_temp.open("wb") as staged:
                writer = gzip.GzipFile(filename="", mode="wb", fileobj=staged, mtime=0) if compress else staged
                try:
                    previous = None
                    for line in itertools.chain(source, [None]):
                        if line is not None and not line.strip():
                            continue
                        if previous is not None:
                            event = json.loads(previous)
                            if line is None or needed(event):
                                out.write(previous.rstrip(b"\r\n") + b"\n")
                                kept += 1
                            else:
                                writer.write(previous.rstrip(b"\r\n") + b"\n")
                                moved.append(event["seq"])
                        previous = line
                    if len(moved) < min_events:
                        return receipt
                finally:
                    if compress:
                        writer.close()
                for handle in (out, staged):
                    handle.flush()
                    os.fsync(handle.fileno())
            stamp = datetime.fromtimestamp(now, timezone.utc)
            suffix = ".jsonl.gz" if compress else ".jsonl"
            segment = archive_dir / f"events-{stamp:%Y%m%dT%H%M%S}-{moved[0]}-{moved[-1]}{suffix}"
            replace_with_retry(segment_temp, segment)
            segment_temp = None
            _fsync_directory(archive_dir)
            _fsync_directory(home)
            # The segment is durable before the log loses these lines.
            replace_with_retry(temp_path, path)
            temp_path = None
            _fsync_directory(home)
        finally:
            for leftover in (temp_path, segment_temp):
                if leftover is not None:
                    leftover.unlink(missing_ok=True)
        receipt.update(archived=len(moved), kept=kept, archive=str(segment))
    return receipt


def archive_registry(*, now=None, min_bytes=None, keep_seconds=None, keep_recent_cleaned=None) -> dict:
    """Move old cleaned workers and stale terminal actions from registry.json into registry-archive/.

    Under exclusive lock, writes a durable gzipped archive segment first, then atomically replaces
    registry.json. Never archives active/uncleaned workers, the most recent `keep_recent_cleaned`
    cleaned workers, or any action referenced by a kept worker. Never runs on the legacy shared root.
    """
    min_bytes = REGISTRY_ARCHIVE_MIN_BYTES if min_bytes is None else min_bytes
    keep_seconds = REGISTRY_ARCHIVE_KEEP_SECONDS if keep_seconds is None else keep_seconds
    keep_recent_cleaned = (
        REGISTRY_ARCHIVE_KEEP_RECENT_CLEANED if keep_recent_cleaned is None else keep_recent_cleaned
    )
    now = time.time() if now is None else now
    home = _home()
    path = home / "registry.json"
    receipt = {
        "archived_workers": 0,
        "archived_actions": 0,
        "kept_workers": 0,
        "kept_actions": 0,
        "archive": None,
    }
    if os.path.realpath(home) == os.path.realpath(repo_root.base_root()):
        return receipt
    with locked():
        try:
            if path.stat().st_size < min_bytes:
                return receipt
        except FileNotFoundError:
            return receipt
        doc = load()
        workers = doc.get("workers", {})
        actions = doc.get("actions", {})
        receipt["kept_workers"] = len(workers)
        receipt["kept_actions"] = len(actions)
        cutoff = now - keep_seconds

        # Protect the most recently updated cleaned workers plus anything referenced in decision_queue.
        decision_refs = {
            item.get("worker_id")
            for item in doc.get("decision_queue", [])
            if isinstance(item, dict) and item.get("worker_id")
        }
        cleaned_with_ts = []
        for worker_id, worker in workers.items():
            if worker.get("state") == "cleaned":
                ts = worker.get("last_change")
                sort_ts = float(ts) if isinstance(ts, (int, float)) else float("inf")
                cleaned_with_ts.append((sort_ts, worker_id))
        cleaned_with_ts.sort(reverse=True)
        protected_cleaned = {worker_id for _, worker_id in cleaned_with_ts[:max(0, keep_recent_cleaned)]}

        archived_workers = {}
        for worker_id, worker in list(workers.items()):
            if worker.get("state") != "cleaned":
                continue
            if worker_id in protected_cleaned or worker_id in decision_refs:
                continue
            ts = worker.get("last_change")
            if not isinstance(ts, (int, float)) or ts >= cutoff:
                continue
            archived_workers[worker_id] = worker

        kept_worker_ids = set(workers) - set(archived_workers)
        referenced_actions = set()
        for worker_id in kept_worker_ids:
            worker = workers[worker_id]
            for key in ("pending_action_id", "fresh_action_id", "entry_action_id"):
                aid = worker.get(key)
                if isinstance(aid, str) and aid:
                    referenced_actions.add(aid)
            req = worker.get("relay_request")
            if isinstance(req, dict) and isinstance(req.get("action_id"), str) and req["action_id"]:
                referenced_actions.add(req["action_id"])

        archived_actions = {}
        for action_id, action in list(actions.items()):
            if action_id in referenced_actions:
                continue
            worker_id = action.get("worker_id") if isinstance(action, dict) else None
            status = action.get("status") if isinstance(action, dict) else None
            created_at = action.get("created_at") if isinstance(action, dict) else None
            if worker_id not in kept_worker_ids:
                archived_actions[action_id] = action
            elif status in TERMINAL_ACTION_STATUSES and isinstance(created_at, (int, float)) and created_at < cutoff:
                archived_actions[action_id] = action

        if not archived_workers and not archived_actions:
            return receipt

        archive_dir = _registry_archive_dir()
        segment_temp = None
        try:
            archive_dir.mkdir(parents=True, exist_ok=True)
            descriptor, name = tempfile.mkstemp(dir=archive_dir, prefix="registry-seg-", suffix=".tmp")
            segment_temp = Path(name)
            os.close(descriptor)
            payload = {
                "archived_at": datetime.fromtimestamp(now, timezone.utc).isoformat(),
                "workers": archived_workers,
                "actions": archived_actions,
            }
            with segment_temp.open("wb") as raw:
                with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as gz:
                    gz.write(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
                    gz.write(b"\n")
                raw.flush()
                os.fsync(raw.fileno())
            stamp = datetime.fromtimestamp(now, timezone.utc)
            segment = archive_dir / f"registry-{stamp:%Y%m%dT%H%M%S}-{len(archived_workers)}w-{len(archived_actions)}a.json.gz"
            replace_with_retry(segment_temp, segment)
            segment_temp = None
            _fsync_directory(archive_dir)
            # Archive segment is durable before pruning live registry.json.
            for worker_id in archived_workers:
                doc["workers"].pop(worker_id, None)
            for action_id in archived_actions:
                doc["actions"].pop(action_id, None)
            save(doc)
            _fsync_directory(home)
        finally:
            if segment_temp is not None:
                segment_temp.unlink(missing_ok=True)

        receipt.update(
            archived_workers=len(archived_workers),
            archived_actions=len(archived_actions),
            kept_workers=len(doc["workers"]),
            kept_actions=len(doc["actions"]),
            archive=str(segment),
        )
    return receipt


def _fsync_directory(directory):
    """Make a rename or a new entry durable; Windows has no directory handle to sync."""
    if sys.platform == "win32":
        return
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def archived_event(seq, lane):
    """An archived event visible to this lane, or None; a duplicate from an interrupted run is the same event."""
    prefix = f'{{"seq": {seq},'.encode()
    try:
        archive_dir = _archive_dir()
        files = sorted(
            itertools.chain(archive_dir.glob("events-*.jsonl"), archive_dir.glob("events-*.jsonl.gz")),
            key=lambda p: p.name,
            reverse=True,
        )
    except OSError:
        return None
    for archive in files:
        opener = (lambda p: gzip.open(p, "rb")) if archive.suffix == ".gz" else (lambda p: p.open("rb"))
        try:
            with opener(archive) as handle:
                for line in handle:
                    if line.startswith(prefix):
                        try:
                            event = json.loads(line)
                        except ValueError:  # an archive run still appending this line
                            continue
                        return event if _visible(event, lane) else None
        except (OSError, EOFError):
            continue
    return None


# Unlike watch.TERMINAL_STATES, "cleaning" is still pending here: it is a mutation in flight.
SETTLED_WORKER_STATES = frozenset({"done", "awaiting_merge", "cleaned", "start_failed"})


def lane_pending_work(doc, lane, *, events=None):
    """A lane's unsettled workers, queued items and routed unacknowledged events; read under the lock.

    Pass `events` (already read) to skip scanning the log while the lock is held."""
    workers = [(key, worker) for key, worker in doc["workers"].items()
               if worker.get("lane", "main") == lane and worker.get("state") not in SETTLED_WORKER_STATES]
    queued = [item for item in doc["queue"] if item.get("lane", "main") == lane]
    if events is None:
        events = [event for event in _read_events(doc["lanes"][lane]["ack_seq"], lane)
                  if lane in (event_lanes(event) or [])]
    return workers, queued, events


def lane_has_pending_work(doc, lane):
    """Check an already-loaded lane while the caller holds the update lock."""
    return any(lane_pending_work(doc, lane))


def ack(seq, *, lane="main"):
    if type(seq) is not int or seq < 0:
        raise ValueError("sequence must be a nonnegative integer")

    def advance(doc):
        if lane not in doc["lanes"]:
            raise ValueError(f"Unknown lane: {lane}")
        if seq and not any(event["seq"] == seq for event in _read_events(seq - 1, lane)) and (
                seq > doc["event_seq"] or archived_event(seq, lane) is None):
            raise ValueError(f"Sequence {seq} is not visible to lane {lane}")
        current = doc["lanes"][lane]
        current["ack_seq"] = max(current["ack_seq"], seq)

    update(advance)


def create_lane(name):
    """Create once under the registry lock, starting at the current end of the log."""
    if not isinstance(name, str) or not name.strip():
        raise ValueError("lane name must be nonempty")
    return update(lambda doc: doc["lanes"].setdefault(name, _lane(doc["event_seq"])))


def reconcile(doc, *, workspaces, agents, worktrees) -> list[dict]:
    """Mutate only registered workers; return events ready for append_event().

    Workspace absence is the loss signal for this unit. Agent and worktree lists
    are accepted for consumers' common reconciliation interface.
    """
    workspace_ids = {
        workspace.get("id", workspace.get("workspace_id"))
        if isinstance(workspace, dict) else workspace
        for workspace in workspaces
    }
    events = []
    for worker_id, worker in doc["workers"].items():
        workspace_id = worker.get("workspace_id")
        if not workspace_id or workspace_id in workspace_ids or worker.get("state") == "lost":
            continue
        worker["state"] = "lost"
        events.append({
            "kind": "worker_lost",
            "payload": {"worker_id": worker_id, "workspace_id": workspace_id},
        })
    return events
