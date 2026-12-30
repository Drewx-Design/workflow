#!/usr/bin/env bash
# Usage: ask-neon.sh --packet FILE --role-prompt FILE --schema FILE --run-dir DIR
#                    [--model NEON_ID] [--timeout SECONDS]
# Run files: raw.jsonl (agy's event stream), raw.json (its result envelope),
# stderr.log, metadata.json. Exit 0 on success, 2 when unavailable, or another
# nonzero code on failure. The response stays in the run.
# The prompt goes to agy as one stream-json message on stdin: --print takes its
# prompt from argv (capped near 1 MB), and only the event stream shows tool steps.
set -u -o pipefail

die() { printf '%s\n' "$1" >&2; exit "${2:-1}"; }

run_with_timeout() (
  # Job control gives the command and watchdog separate process groups on Bash 3.2+.
  set -m
  "$@" &
  local command_pid=$!
  (
    sleep "$timeout"
    kill -KILL -- "-$command_pid"
  ) >/dev/null 2>&1 &
  local watchdog_pid=$!
  wait "$command_pid" 2>/dev/null
  local status=$?
  kill -KILL -- "-$watchdog_pid" 2>/dev/null || :
  wait "$watchdog_pid" 2>/dev/null || :
  [ "$status" -ne 137 ] || return 124
  return "$status"
)

packet=""
role_prompt=""
schema=""
run_dir=""
requested_model=""
timeout=1200  # xhigh calls with schema retries take 2.5 min or more; 120 s failed every replay arm
while [ "$#" -gt 0 ]; do
  case "$1" in
    --packet|--role-prompt|--schema|--run-dir|--model|--timeout)
      [[ $# -ge 2 && -n "$2" && $2 != --* ]] || die "$1 needs a value."
      case "$1" in
        --packet) packet="$2" ;;
        --role-prompt) role_prompt="$2" ;;
        --schema) schema="$2" ;;
        --run-dir) run_dir="$2" ;;
        --model) requested_model="$2" ;;
        --timeout) timeout="$2" ;;
      esac
      shift 2 ;;
    *) die "Unknown option: $1" ;;
  esac
done

[[ $timeout =~ ^[1-9][0-9]*$ ]] || die "--timeout must be a positive number of seconds."
if [ -n "$requested_model" ]; then
  [[ $requested_model =~ ^[[:alnum:]][[:alnum:]._-]*$ && $requested_model == *gemini-4-neon* ]] ||
    die "--model must be a Gemini 4 Neon ID."
fi
for file in "$packet" "$role_prompt" "$schema"; do
  [[ -f $file && -r $file ]] || die "--packet, --role-prompt and --schema require readable files."
done
[ -n "$run_dir" ] || die "Provide --run-dir."
[[ $schema == /* ]] || schema="$PWD/$schema"

umask 077
mkdir -p -- "$run_dir" || die "Cannot create the run directory."
raw="$run_dir/raw.json"
stream="$run_dir/raw.jsonl"
stderr="$run_dir/stderr.log"
: > "$raw" && : > "$stream" && : > "$stderr" || die "Cannot initialize the run files."
packet_hash="$(shasum -a 256 < "$packet")" || die "Cannot hash the packet."
packet_hash="${packet_hash%% *}"
started_at="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
model=""
effort=""
agy_version=""
agy_exit=""

finish() {
  local reason exit_code
  reason="$(python3 - "$run_dir" "$started_at" "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" \
    "$packet_hash" "$model" "$effort" "$agy_version" "$agy_exit" "${1:-}" "${2:-}" <<'PY'
import json
from pathlib import Path
import re
import sys

run_dir, started, finished, packet_hash, model, effort, version, exit_code, reason, detail = sys.argv[1:]
run = Path(run_dir)
exit_code = int(exit_code) if exit_code else None


def reject_constant(value):
    raise ValueError(f"Invalid JSON constant {value}")


def unique_keys(pairs):
    keys = [key for key, _ in pairs]
    if len(keys) != len(set(keys)):
        raise ValueError("Duplicate JSON key")
    return dict(pairs)


def load_json(text):
    return json.loads(text, parse_constant=reject_constant, object_pairs_hook=unique_keys)


def tool_marker(value):
    normalized = re.sub(r"[^a-z0-9]", "", value.lower())
    return any(marker in normalized for marker in (
        "toolcall", "tooluse", "toolinvocation", "toolresult", "functioncall", "functionresponse",
        "toolname", "toolinfo", "subagent",
    ))


def reports_tools(value):
    if isinstance(value, list):
        return any(reports_tools(item) for item in value)
    if isinstance(value, dict):
        return any(
            (bool(item) and tool_marker(key))
            or (key in {"type", "event"} and isinstance(item, str) and tool_marker(item))
            or (key == "step_type" and isinstance(item, str) and item in {"tool", "subagent"})
            or reports_tools(item)
            for key, item in value.items()
        )
    return False


def read_stream(data):
    # JSONL splits on newline only; a valid JSON string may hold other line breaks.
    try:
        text, malformed = data.decode("utf-8"), False
    except UnicodeDecodeError:
        text, malformed = data.decode("utf-8", "replace"), True
    events = []
    for line in text.split("\n"):
        if not line.strip():
            continue
        try:
            event = load_json(line)
        except ValueError:
            malformed = True
            continue
        if isinstance(event, dict):
            events.append(event)
        else:
            malformed = True
    return events, malformed


def step_index(event):
    step = event.get("step_update")
    if (
        event.get("event") == "step_update"
        and isinstance(step, dict)
        and type(step.get("step_index")) is int
    ):
        return step["step_index"]
    return None


def tool_scan_view(event, denied_tool_steps):
    # The init event lists the tools agy offers and echoes the schema; exempt only those.
    view = {key: item for key, item in event.items() if key != "result"}
    if event.get("event") == "init" and isinstance(view.get("init"), dict):
        view["init"] = {key: item for key, item in view["init"].items() if key not in {"tools", "json_schema"}}
    if step_index(event) in denied_tool_steps:
        del view["step_update"]
    return view


def classify(events, malformed, envelope, result_problem, finishes, failed_steps, denied_tool_steps, stderr):
    turns = envelope.get("num_turns")
    # Skip the answer itself: a finding may quote tool names from the packet.
    used_tools = any(reports_tools(tool_scan_view(event, denied_tool_steps)) for event in events) or reports_tools(
        {key: item for key, item in envelope.items() if key not in {"response", "structured_output", "json_schema"}})
    if used_tools or (isinstance(turns, (int, float)) and turns > 1):
        return "tool-use", "agy reported a tool call or more than one turn."

    finish = envelope.get("finished_reason")
    if finish in ("print_timeout", "timeout") or "[agy] print timeout" in stderr:
        return "timeout", "agy reached the print timeout."
    if finish and finish != "error":
        return "truncated", f"agy finished early ({finish})."

    status = envelope.get("status")
    if status and (status != "SUCCESS" or finish == "error"):
        return "agy-error", f"agy reported {status} (finished_reason: {finish})."
    if envelope.get("error"):
        return "agy-error", "agy reported an error beside a SUCCESS status."
    if failed_steps:
        return "agy-error", "agy reported a failed step beside a SUCCESS status."
    if result_problem:
        return "format", result_problem
    if malformed or not status:
        return "format", "Expected an agy event stream with one result carrying a status field."
    if exit_code:
        return "agy-exit", f"agy exited with code {exit_code}."
    # With --json-schema, agy retries a rejected answer and concatenates every
    # attempt into `response`; `structured_output` holds the one that passed.
    if finishes and finishes[-1]["state"] != "DONE":
        return "format", "agy did not accept a final answer against the schema."
    if isinstance(envelope.get("structured_output"), dict):
        return "completed", None
    if finishes:
        return "format", "agy checked the schema but returned no structured_output."
    response = envelope.get("response")
    if response is None or (isinstance(response, str) and not response.strip()):
        return "empty-response", "agy returned an empty response."
    try:
        load_json(response)
    except (TypeError, ValueError):
        return "format", "The agy response is not parseable JSON."
    return "completed", None


client_model = None
schema_steps = schema_rejected = recovered_response_errors = None
denied_tool_steps = set()
if not reason:
    events, malformed = read_stream((run / "raw.jsonl").read_bytes())
    results = [index for index, event in enumerate(events) if event.get("event") == "result"]
    envelope, result_problem = {}, None
    if len(results) != 1:
        result_problem = f"agy returned {len(results)} result events; expected exactly one."
    elif not isinstance(events[results[0]].get("result"), dict):
        result_problem = "The agy result event carries no result object."
    elif results[0] != len(events) - 1:
        result_problem = "The agy result event is not the last event."
    else:
        envelope = events[results[0]]["result"]
        (run / "raw.json").write_text(json.dumps(envelope) + "\n", encoding="utf-8")
    finishes, failed_steps, refusal_states = [], 0, {}
    response_errors, last_response_done = [], -1
    for event in events:
        init = event.get("init") if event.get("event") == "init" else None
        if isinstance(init, dict) and isinstance(init.get("model"), str):
            client_model = init["model"]
        if "step_update" not in event and event.get("event") != "step_update":
            continue
        step = event.get("step_update")
        index = step_index(event)
        # A disqualifying update stays disqualified even after a later error.
        if index is not None and refusal_states.get(index, "") is not None:
            state = step.get("state")
            tool_info = step.get("tool_info", {})
            if (
                step.get("step_type") == "tool"
                and state in ("ACTIVE", "ERROR")
                and isinstance(tool_info, dict)
                and tool_info.keys() <= {"name", "parameters", "error"}
                # Real refusals carry only these keys; anything else may be output.
                and step.keys() <= {"conversation_id", "duration_seconds", "state", "step_index",
                                    "step_type", "tool_info", "tool_name"}
            ):
                refusal_states[index] = state
            else:
                refusal_states[index] = None
        if not isinstance(step, dict) or not all(isinstance(step.get(key), str) for key in ("step_type", "state")):
            malformed = True
        elif step["step_type"] == "finish":
            finishes.append(step)
        elif step["step_type"] == "agent_response":
            if step["state"] == "DONE" and index is not None:
                last_response_done = max(last_response_done, index)
            elif step["state"] == "ERROR":
                response_errors.append(index)
        elif step["state"] == "ERROR" and (index is None or step["step_type"] not in ("tool", "subagent")):
            failed_steps += 1
    # An internal agy retry emits an ERROR agent_response step before a later DONE
    # agent_response step succeeds. Treat recovered retries as telemetry, not failure;
    # any unrecovered ERROR (no later DONE agent_response) still fails as agy-error.
    recovered_response_errors = sum(
        1 for err_idx in response_errors if err_idx is not None and err_idx < last_response_done
    )
    failed_steps += len(response_errors) - recovered_response_errors
    denied_tool_steps = {index for index, state in refusal_states.items() if state == "ERROR"}
    schema_steps = sum(step["state"] in {"DONE", "ERROR"} for step in finishes)
    schema_rejected = sum(step["state"] == "ERROR" for step in finishes)
    stderr = (run / "stderr.log").read_text(encoding="utf-8", errors="replace")
    reason, detail = classify(events, malformed, envelope, result_problem, finishes, failed_steps, denied_tool_steps, stderr)
    detail = envelope.get("error") or detail

status = {"completed": "success", "unavailable": "unavailable"}.get(reason, "failed")
metadata = {
    "status": status,
    "reason": reason,
    "error": detail,
    "agy_version": version or None,
    "model_id": model or None,
    "client_resolved_model": client_model,
    "served_model": "unverified",
    "effort": effort or None,
    "started_at": started,
    "finished_at": finished,
    "packet_sha256": packet_hash,
    "agy_exit_code": exit_code,
    "schema_attempts": schema_steps,
    "schema_rejections": schema_rejected,
    "denied_tool_attempts": len(denied_tool_steps),
    "recovered_response_errors": recovered_response_errors,
}
(run / "metadata.json").write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
print(reason)
PY
  )" || die "Cannot write the run metadata."

  case "$reason" in
    completed) printf 'Neon success (completed).\n' >&2; exit 0 ;;
    unavailable) die "Neon unavailable. $2" 2 ;;
    *)
      exit_code="${agy_exit:-1}"
      case "$exit_code" in 0|2) exit_code=1 ;; esac
      die "Neon failed ($reason). See metadata.json and stderr.log in the run directory." "$exit_code"
      ;;
  esac
}

agy="$(command -v agy)" || agy="$HOME/.local/bin/agy"
[ -x "$agy" ] || finish unavailable 'The agy executable was not found.'
[[ $agy == /* ]] || agy="$PWD/$agy"
models="$(run_with_timeout "$agy" models </dev/null 2> "$stderr")" || {
  [ "$?" -ne 124 ] || finish timeout 'agy models timed out.'
  finish unavailable 'agy could not list models. Check agy sign-in.'
}

# Rank listed effort variants, keeping an unqualified Neon as a fallback only
# within Neon. With no labeled effort, request the highest agy effort (max).
selection="$(printf '%s\n' "$models" | awk -F '\t' -v override="$requested_model" '
  BEGIN { split("low medium high xhigh max", efforts, " ") }
  NF >= 2 && $1 ~ /^[[:alnum:]][[:alnum:]._-]*$/ && $1 ~ /gemini-4-neon/ && (!length(override) || $1 == override) {
    rank = 0
    for (i = 1; i <= 5; i++) {
      if ($1 ~ ("[-_.]" efforts[i] "$")) rank = i
    }
    if (!rank) {
      for (i = 1; i <= 5; i++) {
        if (tolower($2) ~ ("\\(" efforts[i] "\\)[[:space:]]*$")) rank = i
      }
    }
    if (!length(model) || rank > best) {
      model = $1
      best = rank
    }
  }
  END { if (length(model)) print model, (best ? efforts[best] : "max") }
')" || finish unavailable 'agy model selection failed.'
[ -n "$selection" ] || finish unavailable 'The required Gemini 4 Neon model is not listed by agy.'
read -r model effort <<< "$selection"

agy_version="$(run_with_timeout "$agy" changelog </dev/null 2>> "$stderr" | sed -n '1s/:$//p')" || {
  [ "$?" -ne 124 ] || finish timeout 'agy changelog timed out.'
  finish agy-version 'Cannot read the agy version from its changelog.'
}
[ -n "$agy_version" ] || finish agy-version 'Cannot read the agy version from its changelog.'

workspace="$(mktemp -d "${TMPDIR:-/tmp}/neon.XXXXXX")" ||
  finish workspace 'Cannot create an empty agy workspace.'
trap 'rm -rf -- "$workspace"' EXIT

settings='{
  "permissions": {
    "allow": [],
    "ask": [],
    "deny": [
      "*", "read(*)", "write(*)", "edit(*)", "search(*)", "command(*)", "web(*)", "url(*)", "mcp(*/*)",
      "view_file", "write_to_file", "run_command", "search_web", "read_url_content",
      "read_file", "list_dir", "find_by_name", "grep_search",
      "invoke_subagent", "define_subagent", "browser_subagent", "manage_subagents"
    ]
  }
}'
python3 -c '
import json, sys
text = b"".join(open(path, "rb").read() + sep for path, sep in
                ((sys.argv[1], b"\n\n"), (sys.argv[2], b"")))
try:
    content = text.decode("utf-8")
except UnicodeDecodeError:
    sys.exit("The role prompt and packet must be UTF-8.")
message = {"event": "user", "message": {"content": content}}
sys.stdout.write(json.dumps(message) + "\n")
' "$role_prompt" "$packet" | (
  cd -- "$workspace" || exit 1
  export NEON_RUN=1
  exec "$agy" --sandbox --disable-slash-commands --settings "$settings" \
    --input-format stream-json --output-format stream-json \
    --print-timeout "${timeout}s" --json-schema "$schema" \
    --model "$model" --effort "$effort"
) > "$stream" 2>> "$stderr"
pipeline_status=("${PIPESTATUS[@]}")
agy_exit="${pipeline_status[1]}"
if [[ ${pipeline_status[0]} != 0 && $agy_exit == 0 ]]; then
  finish input 'Cannot send the complete role prompt and packet.'
fi
finish
