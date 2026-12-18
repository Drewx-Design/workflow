"""Read-only insight panel for one coordinator lane.

Up/down (or j/k) select, space expands, Enter jumps to the session, q quits.
A click selects and toggles. Outside a coordinator tab, pass <repo> <lane>.
"""

try:
    import curses
except ModuleNotFoundError:
    curses = None
import json
import os
from pathlib import Path
import subprocess
import sys
import textwrap
import time

from actions import QUEUE_DECISION_KINDS
from lanes import strip_control
from registry import background_turn_asks, followup_reasons
import repo_root


REFRESH_MS = 5000
QUIET_AFTER = 30 * 60
LATE_AFTER = 60 * 60
BUSY = {"starting", "running", "in_tool", "waiting_background", "relay_pending"}
KIND_LABEL = QUEUE_DECISION_KINDS
# herdr 0.9.5's sidebar symbols (status_indicators = "symbols"), so a row reads like herdr's own.
HERDR_SYMBOL = {"blocked": "×", "working": "◐", "done": "✓", "idle": "○", "unknown": "·"}
# Each symbol's colour, as herdr colours its own: blocked red, working cyan, done green, idle grey.
# ⚑ marks standalone decision-queue items in warn colour while keeping their title plain.
SYMBOL_TONE = {"×": "late", "◐": "work", "✓": "ok", "○": "dim", "·": "dim", "⚑": "warn"}


def name_segments(name_line):
    """Split a row's first line into (text, tone) pieces: herdr's symbol in its colour, then the
    name in the default colour (tone None), so colour marks status and never the name."""
    symbol, space, rest = name_line.partition(" ")
    if symbol in SYMBOL_TONE and space:
        return [(symbol, SYMBOL_TONE[symbol]), (" " + rest, None)]
    return [(name_line, None)]


def clean(text):
    text = " ".join(str(text or "").split())
    return strip_control(text, len(text))


def age(seconds):
    minutes = int(max(0, seconds) / 60)
    return (f"{minutes}m" if minutes < 60 else
            f"{minutes // 60}h" if minutes < 2880 else f"{minutes // 1440}d")


def read_json(path):
    """Read a snapshot directly, without taking a registry lock or writing state."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def find_lane(args, base=None, tab=None):
    """Return (state root, repository slug, lane), or None when unresolved."""
    roots = sorted((repo_root.base_root(base) / "repos").glob("*"))
    if len(args) == 2:
        for root in roots:
            if root.is_dir() and root.name.rsplit("-", 1)[0] == args[0]:
                return root, args[0], args[1]
        return None
    if args:
        return None
    tab = os.environ.get("HERDR_TAB_ID") if tab is None else tab
    for root in roots:
        bindings = read_json(root / "registry.json").get("tab_bindings", {})
        if tab in bindings:
            return root, root.name.rsplit("-", 1)[0], bindings[tab]["lane"]
    return None


def lane_doc(home, lane, tab=None, base=None):
    """The home registry's workers, config and decision queue, plus each other repository's where
    the same tab and session also own this lane (a coordinator can start workers with --repo
    elsewhere), tagged with that repository. Each registry is read once, so ownership and workers
    come from one snapshot."""
    tab = os.environ.get("HERDR_TAB_ID") if tab is None else tab
    doc = read_json(home / "registry.json")
    workers = dict(doc.get("workers", {}))
    config = dict(doc.get("config", {}))
    decision_queue = dict(doc.get("decision_queue", {}))
    binding = doc.get("tab_bindings", {}).get(tab)
    owner = binding.get("controller") if isinstance(binding, dict) else None
    for root in sorted((repo_root.base_root(base) / "repos").glob("*")) if owner else []:
        if root == home:
            continue
        other = read_json(root / "registry.json")
        bound = other.get("tab_bindings", {}).get(tab)
        if (not isinstance(bound, dict) or bound.get("lane") != lane
                or bound.get("controller") != owner):
            continue
        repo = root.name.rsplit("-", 1)[0] or root.name
        for worker_id, worker in other.get("workers", {}).items():
            workers[f"{root.name}/{worker_id}"] = {**worker, "panel_repo": repo, "panel_root": root.name}
        for item_id, item in (other.get("decision_queue") or {}).items():
            if isinstance(item, dict):
                decision_queue[f"{root.name}/{item_id}"] = {**item, "panel_repo": repo, "panel_root": root.name}
    return {"workers": workers, "config": config, "decision_queue": decision_queue}


class Activity:
    """Read worktree activity at most once per worker every 30 seconds."""

    def __init__(self):
        self.cache = {}

    def __call__(self, worker):
        last_change = worker.get("last_change")
        if last_change is None:
            last_change = time.time()
        worktree = worker.get("worktree_path")
        if not worktree:
            return last_change
        key = (worker.get("worker_id") or worker.get("agent_name"), str(worktree))
        now = time.monotonic()
        cached = self.cache.get(key)
        if cached is not None and now - cached[0] < 30:
            return max(last_change, cached[1])
        latest = last_change
        try:
            commit = subprocess.run(
                ["git", "-C", str(worktree), "log", "-1", "--format=%ct"],
                capture_output=True, text=True, encoding="utf-8", check=True, timeout=5)
            latest = max(latest, int(commit.stdout.strip()))
            files = subprocess.run(
                ["git", "-C", str(worktree), "ls-files", "-m", "-o", "--exclude-standard", "-z"],
                capture_output=True, text=True, encoding="utf-8", check=True, timeout=5)
            for filename in files.stdout.split("\0"):
                if filename:
                    try:
                        latest = max(latest, (Path(worktree) / filename).stat().st_mtime)
                    except FileNotFoundError:
                        # Deleted tracked files are also listed by ls-files -m.
                        continue
        except (OSError, subprocess.SubprocessError, ValueError):
            latest = last_change
        self.cache[key] = (now, latest)
        return latest


def is_executive(doc, lane, force_all=False):
    """True when the panel should aggregate decisions and active workers across every lane."""
    if force_all:
        return True
    wyrd_lane = (doc.get("config") or {}).get("wyrd_lane")
    return bool(lane and isinstance(wyrd_lane, str) and wyrd_lane == lane)


def build(doc, lane, now, activity, statuses=None, *, all_lanes=None):
    """Build (needs, flight) rows: (section, key, tone, summary, detail, agent).

    `statuses` maps pane ids to herdr's agent status. A summary is two lines, like herdr's own
    sidebar: herdr's status symbol and the session's name, then the coordinator's view of it.
    When `all_lanes` is True (or auto-enabled on `config.wyrd_lane`), aggregates open decision
    queue items and active workers across every lane, tagging cross-lane workers with `[lane]`.
    """
    statuses = statuses or {}
    executive = is_executive(doc, lane, force_all=bool(all_lanes)) if all_lanes is None else bool(all_lanes)
    blocked = {pane for pane, status in statuses.items() if status == "blocked"}
    needs, flight = [], []
    for item_id, item in (doc.get("decision_queue") or {}).items():
        if not isinstance(item, dict):
            continue
        item_lane = item.get("lane", "main")
        if not executive and item_lane != lane:
            continue
        since = item.get("since")
        waited = now - (now if since is None else since)
        label = KIND_LABEL.get(item.get("kind", "product"), "Decision")
        raw_title = clean(item.get("title") or item.get("id") or item_id)
        source = clean(item.get("source") or (item_lane if executive and item_lane != lane else ""))
        title = f"⚑ {raw_title}"
        if item.get("panel_repo"):
            title = f"{title} · {clean(item['panel_repo'])}"
        key = f"queue:{item.get('panel_root') + '/' if item.get('panel_root') else ''}{item.get('id') or item_id}"
        detail = []
        if item.get("detail"):
            detail.append(clean(item["detail"]))
        if item.get("recommendation"):
            detail.append("rec: " + clean(item["recommendation"]))
        if item.get("id") or item_id:
            detail.append(f"id: {clean(item.get('id') or item_id)}")
        status_parts = [label]
        if source:
            status_parts.append(source)
        status_parts.append(age(waited))
        needs.append((waited, ("needs", key, "late" if waited > LATE_AFTER else "warn",
                               f"{title}\n{' · '.join(status_parts)}", detail, item.get("agent"))))
    for worker in doc.get("workers", {}).values():
        worker_lane = worker.get("lane", "main")
        if worker.get("state") in {"cleaned", "lost"}:
            continue
        if not executive and worker_lane != lane:
            continue
        name = clean(worker.get("title") or worker.get("agent_name") or "session")
        symbol = HERDR_SYMBOL.get(statuses.get(worker.get("pane_id")), HERDR_SYMBOL["unknown"])
        lane_prefix = f"[{clean(worker_lane)}] " if executive and worker_lane != lane else ""
        title = f"{symbol} {lane_prefix}" + (f"#{worker['issue']} " if worker.get("issue") is not None else "") + name
        key = worker.get("agent_name") or title
        if worker.get("panel_repo"):
            repo = clean(worker["panel_repo"])
            title, key = f"{title} · {repo}", f"{worker.get('panel_root', repo)}/{key}"
        agent = worker.get("agent_name")
        state = worker.get("state")
        since = worker.get("last_change")
        if since is None:
            since = now
        decision = worker.get("drew_decision")
        question = clean(worker.get("question_text") or worker.get("final_message"))
        if decision and decision.get("state_token") == worker.get("state_token"):
            since = decision.get("since")
            waited = now - (now if since is None else since)
            label = KIND_LABEL.get(decision.get("kind", "product"), "Decision")
            detail = [question] if question else []
            detail.append("coordinator: " + clean(decision.get("recommendation")))
            needs.append((waited, ("needs", key, "late" if waited > LATE_AFTER else "warn",
                                   f"{title}\n⚑ {label} · {age(waited)}", detail, agent)))
        elif state != "question" and worker.get("pane_id") in blocked:
            needs.append((now - since, ("needs", key, "late",
                                        f"{title}\n? asking, not yet seen · {age(now - since)}",
                                        ["herdr shows this session waiting for input, but the coordinator "
                                         "has not been told. Open it to see the question."], agent)))
        elif state == "question":
            needs.append((now - since, ("needs", key, "late",
                                        f"{title}\n? not triaged · {age(now - since)}",
                                        [question, "The coordinator has not looked at this yet."], agent)))
        elif state == "waiting_background" and background_turn_asks(worker):
            # The same test that wakes follow --wake: a hidden question is worse than a stray row.
            needs.append((now - since, ("needs", key, "late",
                                        f"{title}\n? not triaged · {age(now - since)}",
                                        [question, "Asked while its background work runs. "
                                                   "The coordinator has not looked at this yet."], agent)))
        elif state == "awaiting_checks":
            # The worker is done; the watcher waits on its PR's checks (a draft settles 10 minutes
            # after it opens), so this is neither work nor a stall. Late after an hour, like the watcher.
            waited = now - since
            pr = clean(worker.get("pr") or "")
            flight.append(("flight", key, "late" if waited > LATE_AFTER else "dim",
                           f"{title}\n◷ checks" + (f" · PR #{pr}" if pr else "") + f" · {age(waited)}",
                           ["Waiting for the PR's checks. A draft PR settles as done 10 minutes after it "
                            "opened, once only the draft guard fails."], agent))
        elif state in BUSY:
            elapsed = now - activity(worker)
            if elapsed > QUIET_AFTER:
                flight.append(("flight", key, "late", f"{title}\nquiet {age(elapsed)}",
                               ["No change from this worker in a while. It may be stuck."], agent))
            else:
                flight.append(("flight", key, "work", f"{title}\nworking · {age(elapsed)}", [], agent))
        elif state == "ended_without_proof":
            flight.append(("flight", key, "dim", f"{title}\n✉ report · {age(now - since)}", [question], agent))
        elif state == "done":
            pr = clean(worker.get("pr") or "")
            reasons = [clean(reason) for reason in followup_reasons(worker)]
            summary = f"{title}\ndone · " + (f"PR #{pr.lstrip('PR #')}" if pr else "no PR")
            if reasons:
                summary += f" · follow-up: {reasons[0]}"
            flight.append(("flight", key, "warn" if reasons else "ok", summary, reasons, agent))
        else:
            shown = "idle" if worker.get("adhoc") and state == "awaiting_merge" else clean(state).replace("_", " ")
            flight.append(("flight", key, "dim", f"{title}\n{shown} · {age(now - since)}", [], agent))
    return [item for _, item in sorted(needs, key=lambda pair: -pair[0])], flight


def agent_statuses():
    """herdr's status for each agent pane; empty when herdr cannot be asked."""
    try:
        result = subprocess.run(["herdr", "agent", "list"], capture_output=True, text=True,
                                encoding="utf-8", timeout=5)
        agents = json.loads(result.stdout).get("result", {}).get("agents", [])
    except (OSError, subprocess.SubprocessError, ValueError):
        return frozenset()
    return {a.get("pane_id"): a.get("agent_status") for a in agents if a.get("pane_id")}


def watcher_ok(beat, now):
    return beat is not None and now - beat < 120


def jump(agent):
    if agent:
        try:
            subprocess.run(["herdr", "agent", "focus", agent], capture_output=True, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            pass


def main(screen, root, repo, lane, from_tab=False, force_all=False):
    curses.curs_set(0)
    warn = late = ok = dim = work = 0
    if curses.has_colors():
        try:
            curses.use_default_colors()
            for number, colour in enumerate((208 if curses.COLORS > 208 else 3, 1, 2, 8 if curses.COLORS > 8 else 7,
                                             6), start=1):
                curses.init_pair(number, colour, -1)
            warn, late, ok, dim, work = (curses.color_pair(number) for number in (1, 2, 3, 4, 5))
        except curses.error:
            pass
    style = {"warn": warn, "late": late, "ok": ok, "dim": dim, "work": work}
    curses.mousemask(curses.ALL_MOUSE_EVENTS)
    screen.timeout(REFRESH_MS)
    activity, expanded, selected, top = Activity(), set(), 0, 0
    while True:
        if from_tab:
            found = find_lane([])
            if found is not None:
                root, repo, lane = found
        doc = lane_doc(root, lane) if from_tab else read_json(root / "registry.json")
        beat = read_json(root / "heartbeat.json").get("ts")
        now = time.time()
        executive = is_executive(doc, lane, force_all=force_all)
        needs, flight = build(doc, lane, now, activity, agent_statuses(), all_lanes=executive)
        healthy = watcher_ok(beat, now)
        rows = needs + flight
        selected = min(selected, max(0, len(rows) - 1))
        height, width = screen.getmaxyx()
        screen.erase()
        lines, hit = [], {}

        def put(text, attr=0, row=None):
            if row is not None:
                hit[len(lines)] = row
            lines.append((text, attr))

        heading = f"{clean(lane)} (all lanes)" if executive else clean(lane)
        put(f"{heading}  ·  {clean(repo)}", curses.A_BOLD)
        put(f"NEEDS YOU {len(needs)}" if needs else "NOTHING NEEDS YOU",
            (warn if needs else ok) | curses.A_BOLD)
        put("refreshed " + time.strftime("%H:%M:%S", time.localtime(now)), dim)
        put("─" * (width - 1), dim)
        for index, (section, key, tone, summary, detail, _) in enumerate(rows):
            if index == len(needs) and flight:
                put("")
                put("IN FLIGHT", work | curses.A_BOLD)
            name_line, _, status_line = summary.partition("\n")
            chosen = curses.A_REVERSE if index == selected else 0
            put([(text, (style.get(segment_tone, 0) if segment_tone else 0) | curses.A_BOLD | chosen)
                 for text, segment_tone in name_segments(name_line)], row=index)
            marker = "▾" if key in expanded else "▸"
            put(f"  {marker} {status_line}", style.get(tone, 0) | chosen, row=index)
            if key in expanded:
                for text in detail:
                    for chunk in textwrap.wrap(text, max(10, width - 5))[:4]:
                        put(f"    {chunk}", dim if section == "flight" else 0, row=index)
        if not rows:
            put("no active workers or queued decisions" if executive else "no sub-sessions in this lane", dim)
        footer = [("─" * (width - 1), dim),
                  ("watcher checking" if healthy else "watcher NOT checking", dim if healthy else late),
                  ("↑↓ select · space open · enter jump", dim)]
        room = max(0, height - len(footer))
        # Scroll so the selected row's first line stays on screen; the header stays put.
        header = 4
        selected_y = next((y for y, row in hit.items() if row == selected), header)
        if selected_y - top >= room:
            top = selected_y - room + 1
        if selected_y - top < header:
            top = max(0, selected_y - header)
        shown = lines[:header] + lines[header + top:]
        hit = {y - top: row for y, row in hit.items() if y >= header + top}
        visible = list(enumerate(shown[:room]))
        visible += list(enumerate(footer[-height:], start=room))
        for y, (text, attr) in visible:
            # A line is plain text with one attribute, or a list of (text, attribute) pieces.
            x = 0
            for piece, piece_attr in (text if isinstance(text, list) else [(text, attr)]):
                if width - 1 - x > 0:
                    screen.addnstr(y, x, piece, width - 1 - x, piece_attr)
                    x += len(piece)
        screen.refresh()

        key = screen.getch()
        if key in (ord("q"), 27):
            return
        if key in (curses.KEY_DOWN, ord("j")):
            selected = min(selected + 1, max(0, len(rows) - 1))
        elif key in (curses.KEY_UP, ord("k")):
            selected = max(selected - 1, 0)
        elif key == ord(" ") and rows:
            expanded ^= {rows[selected][1]}
        elif key in (curses.KEY_ENTER, 10, 13) and rows:
            jump(rows[selected][5])
        elif key == curses.KEY_MOUSE:
            try:
                _, _, y, _, _ = curses.getmouse()
            except curses.error:
                continue
            if y < room and y in hit:
                selected = hit[y]
                expanded ^= {rows[selected][1]}


if __name__ == "__main__":
    raw_args = sys.argv[1:]
    force_all = "--all" in raw_args
    pos_args = [arg for arg in raw_args if arg != "--all"]
    found = find_lane(pos_args)
    if found is None:
        print("Not in a coordinator's tab. Pass: <repo> <lane> [--all]")
        sys.exit(1)
    if curses is None:
        sys.exit("Insight panel needs curses.")
    curses.wrapper(main, *found, from_tab=not pos_args, force_all=force_all)
