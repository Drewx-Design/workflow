"""UserPromptSubmit hook: name a coordinator's Claude session after its herdr tab.

SKILL.md's frontmatter declares it, so it runs only in sessions that loaded this skill. Claude
applies `sessionTitle` as a rename, which also changes the messaging name (the ref stays).
It speaks only when the tab name differs from both the session's title and the title it last
set for this session, so a manual /rename holds until the tab itself is renamed. Worker panes
are skipped: workers are named at launch. It never blocks the prompt: any error is silent.
"""

import json
import os
import re
import sys


def wanted_title(label, current, last_set):
    """The title to set for a tab named for a numbered lane, or None."""
    import lanes

    label = lanes.strip_control(label, 100).strip()
    if not lanes.C_NUMBER.match(label) or label in (current, last_set):
        return None
    return label


def worker_pane(pane_id, base):
    """True when any repository's registry holds an uncleaned worker in this pane."""
    for path in [base / "registry.json", *base.glob("repos/*/registry.json")]:
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        workers = doc.get("workers") if isinstance(doc, dict) else None
        for worker in (workers.values() if isinstance(workers, dict) else ()):
            if (isinstance(worker, dict) and worker.get("pane_id") == pane_id
                    and worker.get("state") != "cleaned"):
                return True
    return False


def run(event, *, ops=None):
    """Return the hook's stdout text ("" for nothing)."""
    import lanes
    import repo_root

    if os.environ.get("HERDR_ENV") != "1" or not isinstance(event, dict):
        return ""
    session_id = event.get("session_id")
    current = event.get("session_title")
    if not isinstance(session_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", session_id):
        return ""
    context = lanes.read_caller_context(ops=ops)
    if context is None:
        return ""
    base = repo_root.base_root()
    state = base / "session-titles" / session_id
    try:
        last_set = state.read_text(encoding="utf-8")
    except OSError:
        last_set = None
    title = wanted_title(context["tab_label"], current if isinstance(current, str) else None, last_set)
    if title is None or worker_pane(context["pane_id"], base):
        return ""
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(title, encoding="utf-8")
    return json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "sessionTitle": title}})


def main():
    try:
        out = run(json.load(sys.stdin))
        if out:
            sys.stdout.write(out)
    except Exception:  # noqa: BLE001 - a prompt hook must never block the prompt or print an error
        pass
    return 0


if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    sys.exit(main())
