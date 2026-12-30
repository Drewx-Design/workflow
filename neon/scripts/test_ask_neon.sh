#!/usr/bin/env bash
# Offline contract tests. The stub is the only agy on the test PATH.
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(mktemp -d)" || exit 1
trap 'rm -rf "$ROOT"' EXIT
mkdir -p "$ROOT"/{bin,home,tmp,caller,inputs}
export STUB_DIR="$ROOT"
PASS=0
FAIL=0

cat > "$ROOT/bin/agy" <<'STUB'
#!/usr/bin/env bash
call="$1"
case " $* " in *" --input-format "*) call=stream ;; esac
printf '%s\n' "$call" >> "$STUB_DIR/calls"
init='{"event": "init", "conversation_id": "c1", "init": {"model": "gemini-4-neon-xhigh", "tools": ["view_file", "run_command", "invoke_subagent"], "permission_mode": "request-review"}}'
user_step='{"event": "step_update", "step_update": {"step_index": 0, "state": "DONE", "step_type": "user_input"}}'
answer_step='{"event": "step_update", "step_update": {"step_index": 1, "state": "DONE", "step_type": "agent_response", "text_delta": "{}"}}'
read_active='{"event": "step_update", "step_update": {"step_index": 2, "state": "ACTIVE", "step_type": "tool", "tool_info": {"name": "read_file", "parameters": {"path": "example.txt"}}}}'
read_denied='{"event": "step_update", "step_update": {"step_index": 2, "state": "ERROR", "step_type": "tool", "tool_info": {"name": "read_file", "parameters": {"path": "example.txt"}, "error": {"type": "TOOL_ERROR", "message": "file does not exist"}}}}'
read_done='{"event": "step_update", "step_update": {"step_index": 2, "state": "DONE", "step_type": "tool", "tool_name": "read_file"}}'
findings_step='{"event": "step_update", "step_update": {"step_index": 4, "state": "DONE", "step_type": "agent_response", "text_delta": "{\"findings\": []}"}}'
emit() { printf '%s\n%s\n' "$init" "$user_step"; for line in "$@"; do printf '%s\n' "$line"; done; }
result() { printf '{"event": "result", "result": %s}' "$1"; }
findings_result() {
  printf '{"event": "result", "result": {"status": "SUCCESS", "structured_output": {"findings": []}, "num_turns": %s}}' "$1"
}
case "$call" in
  models)
    case "$STUB_MODE" in
      slow-models) exec sleep 2 ;;
      absent) printf 'gemini-4-hydrogen-max\tGemini 4 Hydrogen (Max)\n' ;;
      signed-out) echo 'Error: Please sign in to view available models.' >&2; exit 1 ;;
      *) printf '%s\n' 'Fetching available models...'
         printf '%s\t%s\n' \
           gemini-4-neon-high 'Gemini 4 Neon (High)' \
           gemini-4-neon-preview 'Gemini 4 Neon' \
           gemini-4-neon-xhigh 'Gemini 4 Neon (XHigh)' \
           gemini-4-neon-low 'Gemini 4 Neon (Low)' \
           gemini-pro-orchestrator-neon 'Orchestrator (Neon)' \
           gemini-4-hydrogen-max 'Gemini 4 Hydrogen (Max)' ;;
    esac
    ;;
  changelog)
    [ "$STUB_MODE" != slow-changelog ] || exec sleep 2
    printf '1.5.18:\nRelease notes\n' ;;
  stream)
    printf '%s\0' "$@" > "$STUB_DIR/args"
    pwd -P > "$STUB_DIR/workspace"
    ls -A > "$STUB_DIR/workspace-contents"
    cat > "$STUB_DIR/stdin"
    printf '%s\n' 'agy stderr' >&2
    case "$STUB_MODE" in
      error) emit "$(result '{"status": "ERROR", "response": "", "error": "model rejected the request", "finished_reason": "error"}')" ;;
      empty) emit "$(result '{"status": "SUCCESS", "response": " \n\t", "num_turns": 1}')" ;;
      tool-field) emit "$read_active" "$read_denied" "$(result '{"status": "SUCCESS", "response": "{}", "num_turns": 1, "steps": [{"toolCalls": [{"name": "view_file"}]}]}')" ;;
      denied-tool)
        emit "$read_active" "$read_denied" "$findings_step" "$(findings_result 1)" ;;
      tool-event)
        emit "$read_active" "$read_done" "$findings_step" "$(findings_result 1)" ;;
      tool-error-with-output)
        emit "$read_active" \
          '{"event": "step_update", "step_update": {"step_index": 2, "state": "ERROR", "step_type": "tool", "tool_info": {"name": "read_file", "parameters": {"path": "example.txt"}, "error": {"type": "TOOL_ERROR"}, "output": "secret"}}}' \
          "$findings_step" "$(findings_result 1)" ;;
      step-output-on-error)
        emit "$read_active" \
          '{"event": "step_update", "step_update": {"step_index": 2, "state": "ERROR", "step_type": "tool", "output": "secret", "tool_info": {"name": "read_file", "parameters": {"path": "example.txt"}, "error": {"type": "TOOL_ERROR"}}}}' \
          "$findings_step" "$(findings_result 1)" ;;
      tool-done-then-error)
        emit "$read_active" "$read_done" "$read_denied" "$findings_step" "$(findings_result 1)" ;;
      denied-tool-multi-turn)
        emit "$read_active" "$read_denied" \
          '{"event": "step_update", "step_update": {"step_index": 3, "state": "ERROR", "step_type": "tool", "tool_name": "run_command", "tool_info": {"error": {"type": "TOOL_ERROR", "message": "Permission denied"}}}}' \
          "$findings_step" "$(findings_result 2)" ;;
      denied-tool-failed-response)
        emit "$read_active" "$read_denied" \
          '{"event": "step_update", "step_update": {"step_index": 4, "state": "ERROR", "step_type": "agent_response", "error": "backend failed"}}' \
          "$(findings_result 1)" ;;
      subagent-event)
        emit '{"event": "step_update", "step_update": {"step_index": 1, "state": "DONE", "step_type": "subagent", "subagent_info": {"subagents": [{"type_name": "research"}]}}}' \
          "$(result '{"status": "SUCCESS", "response": "{}", "num_turns": 1}')" ;;
      subagent-error)
        emit '{"event": "step_update", "step_update": {"step_index": 2, "state": "ACTIVE", "step_type": "subagent"}}' \
          '{"event": "step_update", "step_update": {"step_index": 2, "state": "ERROR", "step_type": "subagent"}}' \
          "$findings_step" "$(findings_result 1)" ;;
      quoted-tool)
        quoted='{"status": "SUCCESS", "response": "{\"findings\": [{\"assertion\": \"tool_call view_file\", \"type\": \"tool_use\"}]}", "structured_output": {"findings": [{"assertion": "tool_call view_file", "type": "tool_use"}]}, "num_turns": 1}'
        emit "$answer_step" "$(result "$quoted")" ;;
      schema-retry)
        retried='{"status": "SUCCESS", "response": "{bad}\n{\"findings\": []}\n", "structured_output": {"findings": []}, "num_turns": 1}'
        emit '{"event": "step_update", "step_update": {"step_index": 2, "state": "ERROR", "step_type": "finish"}}' \
          '{"event": "step_update", "step_update": {"step_index": 3, "state": "DONE", "step_type": "finish"}}' \
          "$(result "$retried")" ;;
      result-then-null) emit "$(result '{"status": "SUCCESS", "response": "{}", "num_turns": 1}')" '{"event": "result", "result": null}' ;;
      result-not-last) emit "$(result '{"status": "SUCCESS", "response": "{}", "num_turns": 1}')" "$answer_step" ;;
      init-hides-step)
        printf '%s\n' '{"event": "init", "init": {"model": "gemini-4-neon-xhigh"}, "step_update": {"step_type": "tool", "state": "DONE", "tool_name": "view_file"}}'
        printf '%s\n' "$(result '{"status": "SUCCESS", "response": "{}", "num_turns": 1}')" ;;
      error-beside-success) emit "$(result '{"status": "SUCCESS", "response": "{}", "error": "backend failed", "num_turns": 1}')" ;;
      rejected-no-done)
        rejected='{"status": "SUCCESS", "response": "{\"role\": \"reviewer\"}", "structured_output": {"role": "reviewer"}, "num_turns": 1}'
        emit '{"event": "step_update", "step_update": {"step_index": 2, "state": "ERROR", "step_type": "finish"}}' "$(result "$rejected")" ;;
      invalid-utf8-stream) emit "$(printf '{"event": "result", "result": {"status": "SUCCESS", "response": "{\\"a\\": \\"\xff\\"}", "num_turns": 1}}')" ;;
      next-line-in-string) emit "$(printf '{"event": "result", "result": {"status": "SUCCESS", "response": "{\\"a\\": \\"x\xc2\x85y\\"}", "num_turns": 1}}')" ;;
      bad-step-state) emit '{"event": "step_update", "step_update": {"step_index": 2, "state": [], "step_type": "finish"}}' "$(result '{"status": "SUCCESS", "response": "{}", "num_turns": 1}')" ;;
      done-no-structured)
        emit '{"event": "step_update", "step_update": {"step_index": 2, "state": "ERROR", "step_type": "finish"}}' \
          '{"event": "step_update", "step_update": {"step_index": 3, "state": "DONE", "step_type": "finish"}}' \
          "$(result '{"status": "SUCCESS", "response": "{}", "num_turns": 1}')" ;;
      finish-active-last)
        emit '{"event": "step_update", "step_update": {"step_index": 2, "state": "DONE", "step_type": "finish"}}' \
          '{"event": "step_update", "step_update": {"step_index": 3, "state": "ACTIVE", "step_type": "finish"}}' \
          "$(result '{"status": "SUCCESS", "response": "{}", "structured_output": {}, "num_turns": 1}')" ;;
      failed-response-step)
        emit '{"event": "step_update", "step_update": {"step_index": 1, "state": "ERROR", "step_type": "agent_response", "error": "backend failed"}}' \
          "$(result '{"status": "SUCCESS", "response": "{}", "num_turns": 1}')" ;;
      recovered-response-error)
        emit '{"event": "step_update", "step_update": {"step_index": 3, "state": "ERROR", "step_type": "agent_response", "error": "transient backend error"}}' \
          '{"event": "step_update", "step_update": {"step_index": 4, "state": "DONE", "step_type": "error_message"}}' \
          '{"event": "step_update", "step_update": {"step_index": 5, "state": "DONE", "step_type": "agent_response", "text_delta": "{\"findings\": [{\"assertion\": \"p1\", \"citations\": []}]}"}}' \
          '{"event": "step_update", "step_update": {"step_index": 6, "state": "DONE", "step_type": "finish"}}' \
          "$(result '{"status": "SUCCESS", "structured_output": {"findings": [{"assertion": "p1", "citations": []}]}, "num_turns": 1}')" ;;
      unrecovered-after-done)
        emit "$answer_step" \
          '{"event": "step_update", "step_update": {"step_index": 3, "state": "ERROR", "step_type": "agent_response", "error": "late backend error"}}' \
          "$(result '{"status": "SUCCESS", "response": "{}", "num_turns": 1}')" ;;
      duplicate-key-step)
        emit '{"event": "step_update", "step_update": {"step_type": "tool", "state": "DONE", "step_type": "agent_response"}}' \
          "$(result '{"status": "SUCCESS", "response": "{}", "num_turns": 1}')" ;;
      init-echoes-schema)
        printf '%s\n' '{"event": "init", "init": {"model": "gemini-4-neon-xhigh", "tools": ["view_file"], "json_schema": {"properties": {"tool_name": {"type": "string"}}}}}'
        printf '%s\n' "$(result '{"status": "SUCCESS", "response": "{}", "num_turns": 1}')" ;;
      null-step) emit '{"event": "step_update", "step_update": null}' "$(result '{"status": "SUCCESS", "response": "{}", "num_turns": 1}')" ;;
      list-step-type) emit '{"event": "step_update", "step_update": {"step_index": 1, "state": "DONE", "step_type": []}}' "$(result '{"status": "SUCCESS", "response": "{}", "num_turns": 1}')" ;;
      multi-turn) emit "$(result '{"status": "SUCCESS", "response": "{}", "num_turns": 2}')" ;;
      two-results) emit "$(result '{"status": "SUCCESS", "response": "{}", "num_turns": 1}')" "$(result '{"status": "SUCCESS", "response": "{}", "num_turns": 1}')" ;;
      no-result) emit "$answer_step" ;;
      timeout) emit "$(result '{"status": "SUCCESS", "response": "", "finished_reason": "print_timeout"}')" ;;
      stderr-timeout) echo '[agy] print timeout after 20s' >&2; exit 3 ;;
      truncated) emit "$(result '{"status": "SUCCESS", "response": "{}", "finished_reason": "interrupted"}')" ;;
      bad-response) emit "$(result '{"status": "SUCCESS", "response": "plain text", "num_turns": 1}')" ;;
      bad-envelope) emit '{"event": "result", "result": {"status": "SUCCESS"' ;;
      exit-error) emit "$(result '{"status": "ERROR", "response": "", "error": "backend failed"}')"; exit 7 ;;
      reserved-exit) emit "$(result '{"status": "ERROR", "response": "", "error": "backend failed"}')"; exit 2 ;;
      *) emit "$answer_step" "$(result "$(cat "$STUB_DIR/expected-raw")")" ;;
    esac
    ;;
  *) exit 99 ;;
esac
STUB
chmod +x "$ROOT/bin/agy"

printf 'role prompt\n' > "$ROOT/inputs/role prompt.txt"
printf 'bad byte \377 here\n' > "$ROOT/inputs/bad.bin"
printf '  line one\nline two – without a final newline' > "$ROOT/inputs/packet.bin"
printf '%s\n' '{"type":"object","properties":{"findings":{"type":"array"}}}' > "$ROOT/inputs/findings.schema.json"
printf '%s' '{"status": "SUCCESS", "response": "{\"findings\": []}", "num_turns": 1, "tool_calls": []}' > "$ROOT/expected-raw"
{
  cat "$ROOT/inputs/role prompt.txt"
  printf '\n\n'
  cat "$ROOT/inputs/packet.bin"
} > "$ROOT/expected-input"

run() {
  local mode="$1"
  shift
  rm -rf "$ROOT/run"
  rm -f "$ROOT"/{calls,args,workspace,workspace-contents,stdin}
  (
    cd "$ROOT/caller" || exit 99
    env HOME="$ROOT/home" TMPDIR="$ROOT/tmp" STUB_MODE="$mode" \
      PATH="$ROOT/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin" \
      bash "$HERE/ask-neon.sh" --packet ../inputs/packet.bin \
      --role-prompt '../inputs/role prompt.txt' --schema ../inputs/findings.schema.json \
      --run-dir ../run "$@" </dev/null
  ) > "$ROOT/out" 2> "$ROOT/err"
  CODE=$?
}

check() {
  local name="$1"
  shift
  if "$@"; then
    PASS=$((PASS+1))
    printf 'ok   - %s\n' "$name"
  else
    FAIL=$((FAIL+1))
    printf 'FAIL - %s (code=%s, stderr=%s)\n' "$name" "$CODE" "$(cat "$ROOT/err")"
  fi
}

metadata() {
  python3 - "$ROOT/run/metadata.json" "$@" <<'PY'
import json
import sys

try:
    with open(sys.argv[1]) as file:
        data = json.load(file)
    for field, expected in zip(sys.argv[2::2], sys.argv[3::2]):
        assert str(data[field]) == expected, (field, data[field], expected)
except (OSError, ValueError, KeyError, AssertionError) as error:
    sys.exit(str(error))
PY
}

unavailable() {
  [ "$CODE" -eq 2 ] && [ ! -s "$ROOT/out" ] && [ ! -e "$ROOT/args" ] &&
    grep -q '^models$' "$ROOT/calls" && grep -qi unavailable "$ROOT/err" &&
    metadata status unavailable reason unavailable
}

invocation() {
  [ "$CODE" -eq 0 ] && python3 - "$ROOT" "${1:-20s}" <<'PY'
import json
from pathlib import Path
import sys

root = Path(sys.argv[1])
args = (root / "args").read_text().rstrip("\0").split("\0")
assert "--print" not in args and not any(arg.startswith("--print=") for arg in args)
for flag in ("--sandbox", "--disable-slash-commands"):
    assert args.count(flag) == 1, flag
for flag, value in {
    "--input-format": "stream-json",
    "--output-format": "stream-json",
    "--print-timeout": sys.argv[2],
    "--model": "gemini-4-neon-xhigh",
    "--effort": "xhigh",
}.items():
    assert args[args.index(flag) + 1] == value, flag
schema = Path(args[args.index("--json-schema") + 1])
assert schema.is_absolute() and schema.read_bytes() == (root / "inputs/findings.schema.json").read_bytes()
settings = json.loads(args[args.index("--settings") + 1])
assert {"read(*)", "write(*)", "search(*)", "command(*)", "web(*)", "mcp(*/*)"} <= set(settings["permissions"]["deny"])
assert {"read_file", "list_dir", "find_by_name", "grep_search", "view_file"} <= set(settings["permissions"]["deny"])
assert {"invoke_subagent", "define_subagent", "browser_subagent", "manage_subagents"} <= set(settings["permissions"]["deny"])
assert (root / "calls").read_text().splitlines() == ["models", "changelog", "stream"]
lines = (root / "stdin").read_text().splitlines()
assert len(lines) == 1, lines
message = json.loads(lines[0])
assert message["event"] == "user"
assert message["message"]["content"] == (root / "expected-input").read_text()
PY
}

workspace_is_empty() {
  [ "$CODE" -eq 0 ] && [ -s "$ROOT/workspace" ] && [ -f "$ROOT/workspace-contents" ] &&
    [ ! -s "$ROOT/workspace-contents" ] &&
    [ "$(cat "$ROOT/workspace")" != "$(cd "$ROOT/caller" && pwd -P)" ] &&
    [ ! -e "$(cat "$ROOT/workspace")" ]
}

artifacts() {
  [ "$CODE" -eq 0 ] && [ ! -s "$ROOT/out" ] && grep -qi success "$ROOT/err" &&
    [ "$(cat "$ROOT/run/raw.json")" = "$(cat "$ROOT/expected-raw")" ] &&
    grep -q '"event": "init"' "$ROOT/run/raw.jsonl" &&
    [ "$(cat "$ROOT/run/stderr.log")" = 'agy stderr' ] &&
    python3 - "$ROOT" <<'PY'
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
import sys

root = Path(sys.argv[1])
data = json.loads((root / "run/metadata.json").read_text())
assert data["packet_sha256"] == sha256((root / "inputs/packet.bin").read_bytes()).hexdigest()
assert data["agy_version"] == "1.5.18"
assert data["model_id"] == "gemini-4-neon-xhigh"
assert data["effort"] == "xhigh"
assert data["client_resolved_model"] == "gemini-4-neon-xhigh"
assert data["served_model"] == "unverified"
assert data["status"] == "success" and data["agy_exit_code"] == 0
assert data["denied_tool_attempts"] == 0
parse = lambda key: datetime.strptime(data[key], "%Y-%m-%dT%H:%M:%SZ")
assert parse("started_at") <= parse("finished_at")
PY
}

failed() {
  local code="$1" reason="$2"
  shift 2
  [ "$CODE" -eq "$code" ] && [ ! -s "$ROOT/out" ] &&
    grep -q "$reason" "$ROOT/err" && metadata status failed reason "$reason" "$@"
}

preflight_timeout() {
  failed 1 timeout && grep -qx "$1" "$ROOT/calls" && ! grep -qx stream "$ROOT/calls"
}

override_selected() {
  [ "$CODE" -eq 0 ] && metadata model_id gemini-4-neon-low effort low
}

fresh_workspace() {
  workspace_is_empty && [ "$(cat "$ROOT/workspace")" != "$first_workspace" ]
}

rejected_before_agy() {
  [ "$CODE" -eq 1 ] && [ ! -e "$ROOT/calls" ] && grep -q -- "$1" "$ROOT/err"
}

run absent
check 'unavailable when Neon is absent, with zero print calls' unavailable
run signed-out
check 'unavailable on sign-in failure, with zero print calls' unavailable
run slow-models --timeout 1
check 'models timeout fails before print' preflight_timeout models
run slow-changelog --timeout 1
check 'changelog timeout fails before print' preflight_timeout changelog
run ok --timeout 20
check 'highest listed Neon effort, isolation flags, schema and exact input bytes' invocation
check 'print starts in an empty workspace, which is cleaned up' workspace_is_empty
check 'success records raw JSON, stderr, version, model, effort, times and packet hash' artifacts
first_workspace="$(cat "$ROOT/workspace" 2>/dev/null)"
run ok
check 'the default print timeout outlasts an xhigh call with schema retries' invocation 1200s
run ok --model gemini-4-neon-low
check 'explicit listed Neon model overrides automatic selection' override_selected
check 'each invocation gets a fresh workspace' fresh_workspace
run ok --model gemini-4-neon-unknown
check 'unlisted Neon override cannot bypass the model gate' unavailable
run ok --model gemini-4-hydrogen-max
check 'non-Neon override is rejected before agy runs' rejected_before_agy --model
run ok --timeout 0
check 'zero timeout is rejected before agy runs' rejected_before_agy --timeout
run ok --unknown
check 'unknown flag is rejected before agy runs' rejected_before_agy --unknown
run error
check 'ERROR envelope records agy error text with a failure status' failed 1 agy-error error 'model rejected the request'
run empty
check 'whitespace-only SUCCESS response is a failed run' failed 1 empty-response
run tool-field
check 'nested tool-call field fails with tool-use even after a refused step' failed 1 tool-use denied_tool_attempts 1
run denied-tool
check 'a valid answer after a refused read exits successfully' test "$CODE" -eq 0
check 'a valid answer after a refused read records completion and one attempt' metadata status success reason completed denied_tool_attempts 1
run tool-event
check 'a completed tool step fails with tool-use and records zero refusals' failed 1 tool-use denied_tool_attempts 0
run tool-error-with-output
check 'a tool error with output fails with tool-use and records zero refusals' failed 1 tool-use denied_tool_attempts 0
run step-output-on-error
check 'output on the step itself, beside a clean tool_info, fails with tool-use' failed 1 tool-use denied_tool_attempts 0
run tool-done-then-error
check 'a tool step done before an error fails with tool-use and records zero refusals' failed 1 tool-use denied_tool_attempts 0
run denied-tool-multi-turn
check 'two refused steps still fail with tool-use when there are two turns' failed 1 tool-use denied_tool_attempts 2
run denied-tool-failed-response
check 'a failed response after a refused tool step fails with agy-error' failed 1 agy-error denied_tool_attempts 1
run subagent-event
check 'subagent step fails with tool-use' failed 1 tool-use
run subagent-error
check 'an active subagent that errors fails with tool-use and records zero refusals' failed 1 tool-use denied_tool_attempts 0
run quoted-tool
check 'a finding that quotes a tool name is not tool use' bash -c '[ "$1" -eq 0 ]' _ "$CODE"
run schema-retry
check 'schema retry succeeds on structured_output and records attempts' metadata status success schema_attempts 2 schema_rejections 1
run result-then-null
check 'a null result after a valid one is a format failure' failed 1 format
run result-not-last
check 'a result that is not the last event is a format failure' failed 1 format
run init-hides-step
check 'a tool step carried on the init event fails with tool-use' failed 1 tool-use
run error-beside-success
check 'an error beside a SUCCESS status fails the run' failed 1 agy-error
run rejected-no-done
check 'a schema rejection with no accepted answer is a format failure' failed 1 format
run invalid-utf8-stream
check 'invalid UTF-8 in the event stream is a format failure' failed 1 format
run next-line-in-string
check 'a U+0085 inside a JSON string stays one event' bash -c '[ "$1" -eq 0 ]' _ "$CODE"
run bad-step-state
check 'a step with a non-string state is a format failure with metadata' failed 1 format
run ok --packet ../inputs/bad.bin
check 'a non-UTF-8 packet is never sent as a repaired string' failed 1 input
run done-no-structured
check 'a schema-checked run without structured_output is a format failure' failed 1 format
run finish-active-last
check 'a final finish that never completed is a format failure' failed 1 format
run failed-response-step
check 'a failed step beside a SUCCESS status fails the run' failed 1 agy-error
run recovered-response-error
check 'a transient agent_response error recovered by a later DONE response succeeds' metadata status success reason completed recovered_response_errors 1
run unrecovered-after-done
check 'a later agent_response error after an earlier DONE response still fails' failed 1 agy-error
run duplicate-key-step
check 'a duplicate JSON key cannot hide a tool step' failed 1 format
run init-echoes-schema
check 'the schema echoed on the init event is not tool use' bash -c '[ "$1" -eq 0 ]' _ "$CODE"
run null-step
check 'a null step payload is a format failure' failed 1 format
run list-step-type
check 'a non-string step type is a format failure with metadata' failed 1 format
run multi-turn
check 'multiple turns fail with tool-use' failed 1 tool-use
run timeout
check 'print timeout fails even with a SUCCESS status and exit 0' failed 1 timeout agy_exit_code 0
run stderr-timeout
check 'agy timeout warning is recognized without a JSON envelope' failed 3 timeout
run truncated
check 'interrupted finish fails even with parseable response' failed 1 truncated
run bad-response
check 'response that cannot be parsed is a format failure' failed 1 format
run two-results
check 'two result events are a format failure' failed 1 format
run no-result
check 'a stream without a result event is a format failure' failed 1 format
run bad-envelope
check 'envelope that cannot be parsed is a format failure' failed 1 format
run exit-error
check 'agy nonzero exit is preserved with error text' failed 7 agy-error agy_exit_code 7 error 'backend failed'
run reserved-exit
check 'agy exit 2 is recorded and mapped away from unavailable' failed 1 agy-error agy_exit_code 2

printf '%s passed, %s failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
