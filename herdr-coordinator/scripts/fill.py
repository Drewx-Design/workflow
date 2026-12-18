"""Fill a bound lane from a ready list, behind the repository's fixer PR brake."""

import json
from pathlib import Path
import re
import shutil

import adapters
import registry
import start


def _ready_list(stdout):
    """Validate the consumed fields before starting any of the returned issues."""
    try:
        data = json.loads(stdout)
    except ValueError as exc:
        raise ValueError(f"fill_command returned invalid JSON: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("ready"), list) or not isinstance(data.get("skipped"), list):
        raise ValueError("fill_command must return one JSON object with ready and skipped lists")
    for item in data["ready"]:
        if (not isinstance(item, dict) or type(item.get("issue")) is not int or item["issue"] <= 0
                or item.get("startCommand") not in ("ce-work", "ce-debug")
                or item.get("horizon") not in ("Now", "Next", "Later")
                or not isinstance(item.get("shape"), dict)
                or any(type(item["shape"].get(key)) is not bool for key in ("acceptanceCriteria", "verifyLine"))):
            raise ValueError("fill_command returned an invalid ready issue")
    for item in data["skipped"]:
        if (not isinstance(item, dict) or type(item.get("issue")) is not int or item["issue"] <= 0
                or not isinstance(item.get("reason"), str)):
            raise ValueError("fill_command returned an invalid skipped issue")
    return data


def fill(repo_path, context, *, ensure_watcher, ops=adapters):
    if context.get("controller") is None:
        return {"state": "refused", "detail": "fill requires a bound lane"}
    repo = str(Path(repo_path).resolve())  # The CLI supplies the primary checkout.
    lane = context["lane"]
    doc = registry.load()
    if doc["holds"]:
        return {"state": "held", "holds": doc["holds"]}

    try:
        result = ops.gh("pr", "list", "--state", "open", "--json", "number,headRefName",
                        "--limit", "200", cwd=repo, timeout=start.COMMAND_TIMEOUT)
    except (OSError, TimeoutError, ValueError) as exc:
        return {"state": "braked", "detail": f"PR lookup failed: {exc}"}
    if not result.ok:
        return {"state": "braked", "detail": f"PR lookup failed: {start._failure(result)}"}
    prs = result.data
    if not isinstance(prs, list) or any(
            not isinstance(pr, dict) or type(pr.get("number")) is not int
            or not isinstance(pr.get("headRefName"), str) for pr in prs):
        return {"state": "braked", "detail": "gh returned invalid PR data"}
    if len(prs) >= 200:
        return {"state": "braked", "detail": "PR lookup returned 200 rows; results may be truncated"}
    waiting = [{"number": pr["number"], "headRefName": pr["headRefName"]} for pr in prs
               if re.fullmatch(r"issue/\d+-fixer", pr["headRefName"])]
    if len(waiting) >= doc["config"].get("fill_pr_brake", 4):
        return {"state": "braked", "waiting": waiting}

    free = start._fill_free_slots(doc, lane)
    if free <= 0:
        return {"state": "full"}
    excluded = {worker["issue"] for worker in doc["workers"].values()
                if worker.get("issue") is not None and worker.get("state") != "cleaned"}
    excluded.update(item["issue"] for item in doc["queue"] if item.get("issue") is not None)
    exclude = ",".join(str(number) for number in sorted(excluded))
    command = doc["config"].get("fill_command")
    if not command:
        return {"state": "failed", "detail": "fill_command is not configured"}
    try:
        argv = [arg.replace("{limit}", str(free)).replace("{exclude}", exclude) for arg in command]
        executable = shutil.which(argv[0])
        if executable is None:
            return {"state": "failed", "detail": f"fill_command executable not found: {argv[0]}"}
        argv[0] = executable
        result = ops.run(argv, cwd=repo, timeout=900)
        if not result.ok:
            return {"state": "failed", "detail": f"fill_command failed: {start._failure(result)}"}
        selection = _ready_list(result.stdout)
    except (OSError, TimeoutError, ValueError) as exc:
        return {"state": "failed", "detail": str(exc)}
    skipped = list(selection["skipped"])
    ready = selection["ready"]
    if not ready:
        receipt = {"state": "empty", "skipped": skipped}
        if "readyUnavailableReason" in selection:
            receipt["readyUnavailableReason"] = selection["readyUnavailableReason"]
        return receipt

    try:
        watcher = ensure_watcher(hold=True)
    except (OSError, TimeoutError) as exc:
        return {"state": "failed", "detail": f"watcher launch failed: {exc}"}
    if watcher is not None and watcher.get("state") == "launch_failed":
        return {"state": "failed", "detail": "watcher launch failed: " + watcher.get("detail", "no watcher is running")}

    started = []
    binding = registry.load()["tab_bindings"].get(context.get("tab_id"), {})
    for item in ready[:free]:
        try:
            summary = start.start_issues(
                repo, [item["issue"]], lane=lane, tag=context.get("tab_label"),
                contact=binding.get("contact"), entry=item["startCommand"], fill=True, ops=ops,
            )[0]
        except Exception as exc:
            return {"state": "failed", "detail": str(exc), "started": started,
                    "skipped": skipped, "start_summaries": getattr(exc, "start_summaries", [])}
        if summary["state"] == "refused":
            skipped.append({"issue": item["issue"], "reason": summary["reason"]})
        else:
            started.append({"issue": item["issue"], "entry": item["startCommand"],
                            "horizon": item["horizon"], "shape": item["shape"], "state": summary["state"]})
    skipped.extend({"issue": item["issue"], "reason": "selection_limit"} for item in ready[free:])
    return {"state": "filled", "started": started, "skipped": skipped}
