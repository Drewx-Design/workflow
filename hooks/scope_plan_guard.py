"""Annotate hands-off plan launches when scope sections are missing."""

from __future__ import annotations

import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

LOG_PATH = Path.home() / ".claude" / "logs" / "scope-control.log"
RULE = (
    "Rule: CLAUDE.md, Scope control in hands-off runs. "
    "Add the missing section before implementing; "
    "do not add surfaces the inventory does not name."
)
UNITS_HEADING = re.compile(
    r"^[ \t]*#{1,6}[ \t]+[^\r\n]*Implementation Units[^\r\n]*(?:\r?\n|$)"
    r"|<h[1-6]\b[^>]*>[^<]*Implementation Units[^<]*</h[1-6]\s*>"
    r"|^[^\r\n]*Implementation Units[^\r\n]*\r?\n"
    r"[ \t]*(?:={3,}|-{3,})[ \t]*(?:\r?\n|$)",
    re.IGNORECASE | re.MULTILINE,
)
UI_TERMS = re.compile(
    r"\b(?:UI|screens?|pages?|buttons?|forms?|modals?|dialogs?|copy|labels?|"
    r"components?|layouts?|navigation|banners?|toasts?|tooltips?)\b",
    re.IGNORECASE,
)
NON_GOALS_HEADING = re.compile(
    r"^[ \t]*#{1,6}[ \t]+[^\r\n]*Non[- ]goals[^\r\n]*(?:\r?\n|$)"
    r"|<h[1-6]\b[^>]*>[^<]*Non[- ]goals[^<]*</h[1-6]\s*>"
    r"|^[^\r\n]*Non[- ]goals[^\r\n]*\r?\n"
    r"[ \t]*(?:={3,}|-{3,})[ \t]*(?:\r?\n|$)",
    re.IGNORECASE | re.MULTILINE,
)


def log_decision(plan_path: str, decision: str) -> None:
    try:
        timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        path_field = plan_path.replace("\t", " ").replace("\r", " ").replace("\n", " ")
        decision_field = decision.replace("\t", " ").replace("\r", " ").replace("\n", " ")
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a", encoding="utf-8", newline="\n") as log:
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
                log.write(f"{timestamp}\tplan_guard\t{path_field}\t{decision_field}\n")
                log.flush()
            finally:
                if os.name == "nt":
                    log.seek(0)
                    msvcrt.locking(log.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(log.fileno(), fcntl.LOCK_UN)
    except Exception as exc:
        try:
            print("scope hook warning: log write failed: " + " ".join(str(exc).splitlines()),
                  file=sys.stderr)
        except Exception:
            pass


def find_plan(args: str) -> str | None:
    explicit = re.search(r'''(?:^|\s)plan:(?:"([^"]+)"|'([^']+)'|(\S+))''', args)
    if explicit:
        return next(value for value in explicit.groups() if value is not None)
    for token in re.findall(r"\"[^\"]*\"|'[^']*'|\S+", args):
        path = token.strip("\"'")
        if "plans" in path.lower() and path.lower().endswith((".md", ".html")):
            return path
    return None


def file_path(value: str) -> Path:
    drive = re.match(r"^/([A-Za-z])(?:/|$)", value) if os.name == "nt" else None
    if drive:
        value = drive.group(1).upper() + ":/" + value[drive.end():]
    return Path(value)


def main() -> int:
    try:
        sys.stdin.reconfigure(encoding="utf-8")
        payload = json.loads(sys.stdin.read())
        if not isinstance(payload, dict) or payload.get("tool_name") != "Skill":
            return 0
        tool_input = payload.get("tool_input")
        if not isinstance(tool_input, dict):
            return 0
        skill = tool_input.get("skill")
        args = tool_input.get("args")
        if not isinstance(skill, str) or skill.split(":", 1)[-1] not in {"ce-work", "lfg"}:
            return 0
        if not isinstance(args, str):
            return 0
        plan_path = find_plan(args)
        if not plan_path:
            return 0
        path = file_path(plan_path)
        session_cwd = payload.get("cwd")
        if not path.is_absolute() and isinstance(session_cwd, str) and session_cwd:
            path = file_path(session_cwd) / path
        if not path.is_file():
            log_decision(plan_path, "plan-not-found")
            return 0

        text = path.read_text(encoding="utf-8", errors="replace")
        heading = UNITS_HEADING.search(text)
        units = text[heading.end():] if heading else text
        non_goals = NON_GOALS_HEADING.search(units)
        if non_goals:
            units = units[:non_goals.start()]
        if not UI_TERMS.search(units):
            return 0
        has_requirement = bool(re.search(r"R-scope|only the user-facing surfaces", text, re.I))
        has_inventory = "surface inventory" in text.lower()
        if has_requirement and has_inventory:
            return 0

        if not has_requirement and not has_inventory:
            missing = "both"
            detail = "both (R-scope requirement and surface inventory)"
        elif not has_requirement:
            missing = "r-scope"
            detail = "r-scope (R-scope requirement)"
        else:
            missing = "inventory"
            detail = "inventory (surface inventory)"
        context = f"Plan {plan_path}: missing {detail}. {RULE}"
        print(json.dumps({
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "additionalContext": context,
            }
        }, ensure_ascii=True))
        log_decision(plan_path, f"missing: {missing}")
        return 0
    except Exception as exc:
        try:
            print("scope hook error: " + " ".join(str(exc).splitlines()), file=sys.stderr)
        except Exception:
            pass
        return 0


if __name__ == "__main__":
    sys.exit(main())
