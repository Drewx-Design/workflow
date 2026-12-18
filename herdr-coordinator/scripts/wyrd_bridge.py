"""Closed-loop Wyrd Connect bridge for Herdr coordinators.

Polls `wyrd pull` and `wyrd cards` on a configurable cadence inside the existing per-repo watcher,
routes replies back to the asking coordinator lane (falling back to the configured `wyrd_lane`),
and provides `send()` (`herdr_coord.py wyrd-send`) with allowlist enforcement, thread tracking,
and durable audit events. External employee messages are tagged as untrusted data and never
authorize merges, product decisions, plans, credentials, or external outreach.
"""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import re
import time

import adapters
import lanes
import registry


DEFAULT_POLL_SECONDS = 60.0
MIN_POLL_SECONDS = 10.0
MAX_BACKOFF_SECONDS = 300.0
WYRD_TIMEOUT = 30.0
MAX_SEEN_IDS = 500
MAX_THREADS = 100
LANE_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
EMPLOYEE_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,40}$")
SUBJECT_PREFIX = re.compile(r"^(?:(?:re|fwd|fw)\s*:\s*)+", re.IGNORECASE)
NEVER_AUTHORIZES = ("merge", "product", "plan", "credentials", "outreach")


def config_value(key: str, value):
    """Validate per-repo Wyrd configuration keys."""
    if key == "wyrd_lane":
        if not isinstance(value, str):
            raise ValueError("wyrd_lane must be a lane slug or empty string to disable")
        cleaned = value.strip().lower()
        if cleaned == "":
            return ""
        if not LANE_PATTERN.fullmatch(cleaned):
            raise ValueError("wyrd_lane must be a lowercase lane slug (letters, digits and single hyphens)")
        return cleaned
    if key == "wyrd_employees":
        if isinstance(value, str):
            raw = value.strip()
            if not raw:
                return []
            if raw.startswith("["):
                try:
                    parsed = json.loads(raw)
                except ValueError as exc:
                    raise ValueError(f"wyrd_employees must be a JSON list or comma-separated slugs: {exc}") from exc
            else:
                parsed = [part.strip() for part in re.split(r"[,;]", raw) if part.strip()]
        elif isinstance(value, list):
            parsed = value
        else:
            raise ValueError("wyrd_employees must be a JSON list or comma-separated slugs")
        if not isinstance(parsed, list):
            raise ValueError("wyrd_employees must be a list of employee slugs")
        result = []
        for item in parsed:
            if not isinstance(item, str) or not EMPLOYEE_PATTERN.fullmatch(item.strip().lower()):
                raise ValueError(f"invalid Wyrd employee slug: {item!r}")
            slug = item.strip().lower()
            if slug not in result:
                result.append(slug)
        return result
    if key == "wyrd_poll_seconds":
        try:
            parsed = float(value)
            if math.isfinite(parsed) and parsed >= MIN_POLL_SECONDS:
                return parsed
        except (TypeError, ValueError):
            pass
        raise ValueError(f"wyrd_poll_seconds must be a finite number >= {int(MIN_POLL_SECONDS)}")
    raise ValueError(f"unknown Wyrd configuration key: {key}")


def normalize_subject(subject: str | None) -> str:
    """Strip Re:/Fwd: prefixes and collapse whitespace for thread matching."""
    if not isinstance(subject, str):
        return ""
    stripped = SUBJECT_PREFIX.sub("", subject.strip())
    return " ".join(stripped.split()).casefold()


def _thread_key(employee: str, subject: str | None) -> str | None:
    norm = normalize_subject(subject)
    if not norm:
        return None
    return f"{employee.lower()}:{norm}"


def _employee_slug(record: dict) -> str:
    for field in ("employee", "employee_slug"):
        value = record.get(field)
        if isinstance(value, str) and value.strip():
            return value.strip().lower()
    emp_id = record.get("employee_id")
    if isinstance(emp_id, str) and emp_id.strip():
        return emp_id.strip().rsplit(":", 1)[-1].lower()
    return ""


def _bounded(items: list, limit: int) -> list:
    return items[-limit:] if len(items) > limit else items


def _wyrd_state(doc: dict) -> dict:
    state = doc.setdefault("wyrd", {})
    state.setdefault("cursor", None)
    state.setdefault("bootstrapped", False)
    state.setdefault("seen_ids", [])
    state.setdefault("seen_cards", [])
    state.setdefault("threads", {})
    state.setdefault("consecutive_failures", 0)
    state.setdefault("next_poll_at", 0.0)
    return state


def _trim_threads(threads: dict) -> dict:
    if len(threads) <= MAX_THREADS:
        return threads
    ordered = sorted(threads.items(), key=lambda pair: (pair[1] or {}).get("ts", 0))
    return dict(ordered[-MAX_THREADS:])


def send(employee, text, *, lane="main", subject=None, files=(), wake="next", controller=None, ops=adapters, now=None):
    """Send a message to an allowlisted Wyrd employee, recording thread ownership and an audit event."""
    import actions

    if not isinstance(employee, str) or not employee.strip():
        raise actions.ActionError("Wyrd employee slug is required")
    emp = employee.strip().lower()
    if not isinstance(text, str) or not text.strip():
        raise actions.ActionError("Message text must not be empty")
    body = text.strip()
    if wake not in ("next", "now"):
        raise actions.ActionError("wake must be 'next' or 'now'")
    doc = registry.load()
    allowlist = doc["config"].get("wyrd_employees") or []
    if not allowlist:
        raise actions.ActionError("wyrd_employees is not configured; set it with `config set wyrd_employees teammate-a,teammate-b`")
    if emp not in allowlist:
        raise actions.ActionError(f"Wyrd employee {emp!r} is not in wyrd_employees ({', '.join(allowlist)})")

    resolved_files = []
    for item in files or ():
        path = Path(item)
        if not path.is_file():
            raise actions.ActionError(f"Attachment file not found: {item}")
        resolved_files.append(str(path))

    args = ["send", emp, body, "--from", lane, "--wake", wake, "--json"]
    clean_subject = subject.strip() if isinstance(subject, str) and subject.strip() else None
    if clean_subject:
        args.extend(["--subject", clean_subject])
    for path in resolved_files:
        args.extend(["--file", path])

    try:
        result = ops.wyrd(*args, timeout=WYRD_TIMEOUT)
    except (OSError, TimeoutError) as exc:
        raise actions.ActionError(f"wyrd send failed: {exc}") from exc
    if not result.ok:
        detail = result.error_message or result.stderr.strip() or result.error_code or "wyrd send failed"
        raise actions.ActionError(f"wyrd send failed: {detail}")

    timestamp = time.time() if now is None else now
    tkey = _thread_key(emp, clean_subject)
    from_agent = (controller or {}).get("agent") if isinstance(controller, dict) else None

    def record(doc, events):
        state = _wyrd_state(doc)
        if tkey:
            state["threads"][tkey] = {"lane": lane, "ts": timestamp}
            state["threads"] = _trim_threads(state["threads"])
        payload = {
            "from_lane": lane,
            "employee": emp,
            "subject": clean_subject,
            "wake": wake,
            "attachments": len(resolved_files),
        }
        if isinstance(from_agent, str) and from_agent.strip():
            payload["from_agent"] = from_agent.strip()
        events.append(("wyrd_sent", payload))

    updated = registry.update_with_events(record, caller_lane=lane)
    receipt = {
        "state": "sent",
        "seq": updated["event_seq"],
        "from_lane": lane,
        "employee": emp,
        "wake": wake,
    }
    if clean_subject:
        receipt["subject"] = clean_subject
    if isinstance(result.data, dict):
        for field in ("id", "message_id", "cursor"):
            if field in result.data:
                receipt[field] = result.data[field]
    return receipt


def _cursor_key(item: dict) -> tuple[int, str]:
    cursor = item.get("cursor")
    if not isinstance(cursor, str) or not cursor:
        return (0, "")
    head = cursor.split("|", 1)[0]
    return (int(head), cursor) if head.isdigit() else (0, cursor)


def _resolve_target_lane(doc: dict, default_lane: str, employee: str, subject: str | None, snapshot) -> tuple[str, str]:
    tkey = _thread_key(employee, subject)
    if tkey:
        thread = _wyrd_state(doc)["threads"].get(tkey)
        lane = thread.get("lane") if isinstance(thread, dict) else None
        if lane and lane in doc["lanes"]:
            if snapshot is None:
                return lane, "thread"
            owner = next((binding for binding in doc["tab_bindings"].values()
                          if binding.get("lane") == lane and lanes.owner_live(binding["controller"], snapshot)), None)
            if owner is not None:
                return lane, "thread"
    return default_lane, "default"


def _log_watcher(message: str) -> None:
    try:
        with (registry._home() / "watcher.log").open("a", encoding="utf-8") as handle:
            handle.write(f"{time.time()}: wyrd: {message}\n")
    except OSError:
        pass


def poll(*, ops=adapters, now=None) -> dict:
    """Poll `wyrd pull` and `wyrd cards` if configured and due; never raises into the watcher loop."""
    timestamp = time.time() if now is None else now
    doc = registry.load()
    config = doc.get("config", {})
    default_lane = config.get("wyrd_lane") or ""
    allowlist = config.get("wyrd_employees") or []
    if not default_lane or not allowlist:
        return {"state": "disabled"}

    state = doc.get("wyrd") or {}
    if timestamp < float(state.get("next_poll_at") or 0.0):
        return {"state": "skipped"}

    interval = float(config.get("wyrd_poll_seconds") or DEFAULT_POLL_SECONDS)
    bootstrapped = bool(state.get("bootstrapped"))
    cursor = state.get("cursor")

    pull_args = ["pull", "--no-save-cursor", "--limit", "50", "--json"]
    if bootstrapped and isinstance(cursor, str) and cursor:
        pull_args.extend(["--since", cursor])

    try:
        pull_res = ops.wyrd(*pull_args, timeout=WYRD_TIMEOUT)
        cards_res = ops.wyrd("cards", "--json", timeout=WYRD_TIMEOUT)
    except (OSError, TimeoutError) as exc:
        return _record_failure(str(exc), interval, timestamp)

    if not pull_res.ok or not isinstance(pull_res.data, dict) or not isinstance(pull_res.data.get("items"), list):
        detail = pull_res.error_message or pull_res.stderr.strip() or "invalid wyrd pull response"
        return _record_failure(detail, interval, timestamp)

    items = [item for item in pull_res.data["items"] if isinstance(item, dict)]
    cards = []
    if cards_res.ok and isinstance(cards_res.data, dict) and isinstance(cards_res.data.get("cards"), list):
        cards = [card for card in cards_res.data["cards"] if isinstance(card, dict)]

    allow_set = set(allowlist)
    snapshot = None
    if bootstrapped and items:
        # Take herdr snapshot outside the registry lock to verify thread-lane liveness.
        snapshot = lanes.read_snapshot(ops=ops)

    emitted_messages = 0
    emitted_cards = 0

    def commit(current_doc, events):
        nonlocal emitted_messages, emitted_cards
        wstate = _wyrd_state(current_doc)
        seen_ids = list(wstate["seen_ids"])
        seen_id_set = set(seen_ids)
        seen_cards = list(wstate["seen_cards"])
        seen_card_set = set(seen_cards)

        # Advance cursor to the newest observed item.
        if items:
            newest = max(items, key=_cursor_key)
            if isinstance(newest.get("cursor"), str) and newest["cursor"]:
                if not wstate["cursor"] or _cursor_key(newest) >= _cursor_key({"cursor": wstate["cursor"]}):
                    wstate["cursor"] = newest["cursor"]

        if not wstate["bootstrapped"]:
            # First enable: bookmark current tip without replaying historical inbox items or old cards.
            for item in items:
                item_id = item.get("id")
                if isinstance(item_id, str) and item_id and item_id not in seen_id_set:
                    seen_ids.append(item_id)
                    seen_id_set.add(item_id)
            for card in cards:
                card_id = card.get("id")
                if isinstance(card_id, str) and card_id and card_id not in seen_card_set:
                    seen_cards.append(card_id)
                    seen_card_set.add(card_id)
            wstate["bootstrapped"] = True
        else:
            # Emit new messages in chronological (oldest-first) order.
            ordered = sorted(items, key=lambda item: (item.get("at") or "", _cursor_key(item)))
            for item in ordered:
                item_id = item.get("id")
                if not isinstance(item_id, str) or not item_id or item_id in seen_id_set:
                    continue
                seen_ids.append(item_id)
                seen_id_set.add(item_id)
                emp = _employee_slug(item)
                if emp not in allow_set or item.get("kind") != "reply":
                    continue
                subject = item.get("subject") if isinstance(item.get("subject"), str) else ""
                target_lane, routed_via = _resolve_target_lane(current_doc, default_lane, emp, subject, snapshot)
                current_doc["lanes"].setdefault(target_lane, registry._lane(current_doc["event_seq"]))
                events.append(("wyrd_message", {
                    "id": item_id,
                    "employee": emp,
                    "employee_name": item.get("employee_name") or emp,
                    "subject": subject,
                    "text": item.get("text") if isinstance(item.get("text"), str) else "",
                    "at": item.get("at"),
                    "source": item.get("source"),
                    "to_lane": target_lane,
                    "routed_via": routed_via,
                    "trust": "external_employee",
                    "never_authorizes": list(NEVER_AUTHORIZES),
                }))
                emitted_messages += 1

            for card in cards:
                card_id = card.get("id")
                if not isinstance(card_id, str) or not card_id or card_id in seen_card_set:
                    continue
                seen_cards.append(card_id)
                seen_card_set.add(card_id)
                emp = _employee_slug(card)
                if emp and emp not in allow_set:
                    continue
                current_doc["lanes"].setdefault(default_lane, registry._lane(current_doc["event_seq"]))
                events.append(("wyrd_card", {
                    "id": card_id,
                    "employee": emp or "unknown",
                    "kind": card.get("kind") or card.get("type") or "approval",
                    "title": card.get("title") or card.get("subject") or card.get("summary") or "",
                    "summary": card.get("summary") or card.get("detail") or "",
                    "to_lane": default_lane,
                    "trust": "external_employee",
                }))
                emitted_cards += 1

        wstate["seen_ids"] = _bounded(seen_ids, MAX_SEEN_IDS)
        wstate["seen_cards"] = _bounded(seen_cards, MAX_SEEN_IDS)
        wstate["consecutive_failures"] = 0
        wstate["last_poll_at"] = timestamp
        wstate["next_poll_at"] = timestamp + interval

    registry.update_with_events(commit, caller_lane=default_lane)
    return {
        "state": "bootstrapped" if not bootstrapped else "polled",
        "messages": emitted_messages,
        "cards": emitted_cards,
    }


def _record_failure(detail: str, interval: float, timestamp: float) -> dict:
    failures = 1

    def fail(doc):
        nonlocal failures
        wstate = _wyrd_state(doc)
        failures = int(wstate.get("consecutive_failures") or 0) + 1
        backoff = min(MAX_BACKOFF_SECONDS, interval * (2 ** min(failures - 1, 3)))
        wstate["consecutive_failures"] = failures
        wstate["last_error"] = detail
        wstate["next_poll_at"] = timestamp + backoff

    try:
        registry.update(fail)
    except Exception:
        pass
    _log_watcher(f"poll failed ({failures}): {detail}")
    return {"state": "failed", "failures": failures, "detail": detail}
