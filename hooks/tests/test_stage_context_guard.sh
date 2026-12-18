#!/usr/bin/env bash
# Run the command hook against fixture transcripts, state and coordinator registries.
set -u

HERE="$(cd "$(dirname "$0")/.." && pwd)"
HOOK="$HERE/stage_context_guard.py"
TMP="$(mktemp -d)" && [ -d "$TMP" ] || { echo "mktemp failed" >&2; exit 1; }
trap 'rm -rf "$TMP"' EXIT
export HOME="$TMP/home" USERPROFILE="$TMP/home" HERDR_COORD_BASE="$TMP/coordinator"
mkdir -p "$HOME" "$HERDR_COORD_BASE/repos/example"

PASSES=0
FAILS=0
ok() { echo "ok   $1"; PASSES=$((PASSES + 1)); }
bad() { echo "FAIL $1"; FAILS=$((FAILS + 1)); }

record() {
  python3 - "$@" <<'PY'
import json
import sys

path, kind, *args = sys.argv[1:]
with open(path, "ab") as transcript:
    if kind == "invalid":
        transcript.write(b"unparseable\n" + b"x" * int(args[0]) + b"\nunparseable\n")
    elif kind == "padding":
        row = b'{"type":"user","content":""}\n'
        transcript.write(row[:-3] + b"x" * (int(args[0]) - len(row)) + row[-3:])
    elif kind == "compact":
        transcript.write(b'{"type":"system","subtype":"compact_boundary"}\n')
    else:
        input_tokens, cache_creation = (0, 0) if kind == "synthetic" else (2, 553)
        row = {
            "type": "assistant",
            "isSidechain": kind == "sidechain",
            "isApiErrorMessage": kind == "api-error",
            "message": {
                "model": "<synthetic>" if kind == "synthetic" else "claude-opus-5-5",
                "usage": {"input_tokens": input_tokens,
                          "cache_read_input_tokens": int(args[0]) - input_tokens - cache_creation,
                          "cache_creation_input_tokens": cache_creation,
                          "output_tokens": 0 if kind == "synthetic" else 123},
            },
        }
        transcript.write(json.dumps(row).encode("utf-8") + b"\n")
PY
}

# launch SESSION TRANSCRIPT SKILL [EVENT] [AGENT_ID].
launch() {
  SESSION="$1"
  SKILL="${3##*:}"
  EVENT="${4:-PreToolUse}"
  OUT="$(python3 -c '
import json, sys
session, path, skill, event, cwd, *agent = sys.argv[1:]
payload = {"session_id": session, "transcript_path": path, "cwd": cwd, "hook_event_name": event}
if event == "PreToolUse":
    payload.update(tool_name="Skill", tool_input={"skill": skill}, tool_use_id="tool-001")
else:
    payload.update(expansion_type="slash_command", command_name=skill)
if agent:
    payload["agent_id"] = agent[0]
print(json.dumps(payload))
' "$1" "$2" "$3" "$EVENT" "$HERE" "${@:5}" | python3 -X utf8 "$HOOK")"; RC=$?
}

logged() {
  awk -F '\t' -v session="$SESSION" -v event="$EVENT" -v skill="$SKILL" \
      -v tokens="$1" -v measurement="$2" -v decision="$3" -v reason="$4" '
    END {exit !(NF == 8 && $1 ~ /T.*[+]00:00$/ && $2 == session && $3 == event &&
                $4 == skill && $5 == tokens && $6 == measurement && $7 == decision && $8 == reason)}
  ' "$HOME/.claude/logs/stage-context.log"
}

expect_allow() {
  if [ "$RC" -eq 0 ] && [ -z "$OUT" ] && logged "$2" "$3" "$4" "$5"; then
    ok "$1"
  else
    bad "$1"
    echo "     rc=$RC out=$OUT"
  fi
}

expect_prompt() {
  REASON="$(printf '%s' "$OUT" | python3 -c '
import json, sys
row = json.load(sys.stdin)
if sys.argv[1] == "PreToolUse":
    row = row["hookSpecificOutput"]
    assert row["hookEventName"] == "PreToolUse" and row["permissionDecision"] == "deny"
    print(row["permissionDecisionReason"])
else:
    assert row["decision"] == "block"
    print(row["reason"])
' "$EVENT" 2>/dev/null)"
  if [ "$RC" -eq 0 ] && [[ "$REASON" == *"$2"* ]] && logged "$3" "$4" prompt "$5"; then
    ok "$1"
  else
    bad "$1"
    echo "     rc=$RC out=$OUT"
  fi
}

state_value() {
  python3 -c '
import json, sys
with open(sys.argv[1], encoding="utf-8") as state:
    value = json.load(state)
for key in sys.argv[2:]:
    value = value[key]
print(value if isinstance(value, str) else json.dumps(value, sort_keys=True))
' "$HOME/.claude/handoffs/.state/$1.json" "${@:2}" 2>/dev/null
}

write_note() {
  local note
  note="$(state_value "$1" pending note_path)" || return
  # Only the two required headings, as ce-handoff writes them beside its own sections.
  printf '## Summary\n\nVerification state\n------------------\n' > "$note"
  if [ "${2:-complete}" = complete ]; then
    printf '\n## Pending stage\n' >> "$note"
  else
    printf '\nThe pending stage is still to be decided.\n' >> "$note"
  fi
}

HIGH="$TMP/high.jsonl"
LOW="$TMP/low.jsonl"
record "$HIGH" usage 440000
record "$LOW" usage 120000

launch high-one "$HIGH" ce-code-review
expect_prompt "AE1 main Skill denied at 440,000 tokens" "440,000 tokens (usage)" 440000 usage over
REPO_NAME="$(basename "$(git -C "$HERE" rev-parse --show-toplevel 2>/dev/null || printf '%s' "$HERE")")"
FIRST="$(state_value high-one pending note_path)"
if [[ "$FIRST" == "$HOME/.claude/handoffs/$REPO_NAME/"*"-high-one-"*.md && "$REASON" == *"$FIRST"* && "$REASON" == *"Threshold 400,000 tokens"* ]] && [ ! -e "$FIRST" ]; then
  ok "AE1 refusal names a note path without creating the note"
else
  bad "AE1 refusal names a note path without creating the note"
fi

launch low-one "$LOW" ce-code-review
expect_allow "AE2 low-use stage allows silently and logs allow" 120000 usage allow under
record "$TMP/cold.jsonl" padding 128
launch cold-one "$TMP/cold.jsonl" ce-code-review
expect_allow "AE2 small transcript without usage allows as cold-start" unknown none allow cold-start
launch cold-missing "$TMP/missing.jsonl" ce-code-review
expect_allow "AE2 missing transcript allows as cold-start" unknown none allow cold-start

record "$TMP/corrupt.jsonl" usage 120000
record "$TMP/corrupt.jsonl" invalid 8388608
launch corrupt-tail "$TMP/corrupt.jsonl" ce-plan
expect_prompt "AE3 an unparseable tail hides earlier usage" "usage unreadable" unknown unreadable unreadable
record "$TMP/corrupt-small.jsonl" invalid 16
launch corrupt-small "$TMP/corrupt-small.jsonl" ce-plan
expect_prompt "AE3 a wholly unparseable small transcript is unreadable" "usage unreadable" unknown unreadable unreadable

record "$TMP/compact.jsonl" usage 50000
launch compact-one "$TMP/compact.jsonl" ce-plan
expect_allow "AE4 pre-compaction launch records an allowed boundary" 50000 usage allow under
LAST_ALLOWED="$(state_value compact-one last_allowed)"
record "$TMP/compact.jsonl" compact
record "$TMP/compact.jsonl" usage 50000
launch compact-one "$TMP/compact.jsonl" ce-plan
expect_prompt "AE4 compaction after the last launch refuses at 50,000" "compacted since last stage launch" 50000 usage compacted
launch compact-one "$TMP/compact.jsonl" ce-plan
expect_prompt "AE4 retry still refuses after compaction" "compacted since last stage launch" 50000 usage compacted
if [ -n "$LAST_ALLOWED" ] && [ "$(state_value compact-one last_allowed)" = "$LAST_ALLOWED" ]; then
  ok "AE4 refusals keep the previous allowed offset"
else
  bad "AE4 refusals keep the previous allowed offset"
fi

LOG="$HOME/.claude/logs/stage-context.log"
BEFORE="$(wc -l < "$LOG")"
launch subagent "$HIGH" ce-work PreToolUse agent-1
if [ "$RC" -eq 0 ] && [ -z "$OUT" ] && [ "$(wc -l < "$LOG")" = "$BEFORE" ]; then
  ok "AE5 subagent stage call is silent and unlogged"
else
  bad "AE5 subagent stage call is silent and unlogged"
fi
BEFORE="$(wc -l < "$LOG")"
launch nonstage "$HIGH" ce-strategy
if [ "$RC" -eq 0 ] && [ -z "$OUT" ] && [ "$(wc -l < "$LOG")" = "$BEFORE" ]; then
  ok "AE5 non-stage skill is silent and unlogged"
else
  bad "AE5 non-stage skill is silent and unlogged"
fi
launch typed-one "$HIGH" ce-work UserPromptExpansion
expect_prompt "AE5 typed ce-work returns block" "440,000 tokens" 440000 usage over
launch typed-plugin "$HIGH" compound-engineering:ce-work UserPromptExpansion
expect_prompt "AE5 plugin-prefixed typed ce-work normalizes in its block and log" "Stage ce-work paused" 440000 usage over

for kind in synthetic api-error sidechain; do
  record "$TMP/$kind.jsonl" usage 120000
  FIRST_LINE_BYTES="$(wc -c < "$TMP/$kind.jsonl")"
  if [ "$kind" = synthetic ]; then
    record "$TMP/$kind.jsonl" "$kind" 0
  else
    record "$TMP/$kind.jsonl" "$kind" 390000
  fi
  record "$TMP/$kind.jsonl" padding 128
  SIZE="$(wc -c < "$TMP/$kind.jsonl")"
  launch "$kind" "$TMP/$kind.jsonl" ce-debug
  expect_allow "newer $kind usage is skipped" "$((120000 + (SIZE - FIRST_LINE_BYTES) / 4))" usage+tail allow under
done

record "$TMP/estimated.jsonl" usage 390000
record "$TMP/estimated.jsonl" padding 80000
launch estimate "$TMP/estimated.jsonl" ce-plan
expect_prompt "80,000 trailing bytes add 20,000 tokens" "410,000 tokens (usage+tail estimate)" 410000 usage+tail over

record "$TMP/large.jsonl" padding 8388608
record "$TMP/large.jsonl" padding 128
launch large-tail "$TMP/large.jsonl" ce-plan
expect_prompt "budget exhaustion with valid JSON but no usage refuses" "usage unreadable" unknown unreadable unreadable

launch high-two "$HIGH" ce-code-review
SECOND="$(state_value high-two pending note_path)"
if [ "$RC" -eq 0 ] && [ -n "$FIRST" ] && [ -n "$SECOND" ] && [ "$FIRST" != "$SECOND" ] && [[ "$OUT" == *"$SECOND"* ]]; then
  ok "different sessions on the same branch get distinct pending notes"
else
  bad "different sessions on the same branch get distinct pending notes"
fi
write_note high-one incomplete
launch high-one "$HIGH" ce-code-review
expect_prompt "same session reuses its note and a missing heading cannot release" "$FIRST" 440000 usage over
write_note high-one
launch high-one "$HIGH" ce-work
expect_prompt "a different stage cannot release the attended refusal" "$FIRST" 440000 usage over
launch high-one "$HIGH" compound-engineering:ce-work
expect_allow "the release binds to the latest refused skill, normalized, once" 440000 usage release over
if [ "$(state_value high-one pending)" = null ]; then
  ok "release clears the pending refusal"
else
  bad "release clears the pending refusal"
fi
launch high-one "$HIGH" ce-code-review
expect_prompt "the next over-threshold boundary is refused again" "over threshold" 440000 usage over

cat > "$HERDR_COORD_BASE/repos/example/registry.json" <<'JSON'
{"workers":{"w1":{"state":"running","session_id":"worker-live","session_history":[]},
            "w2":{"state":"cleaned","session_id":"worker-cleaned","session_history":[]}},
 "queue":[{"state":"queued","session_id":"worker-new","session_history":["worker-old"]}]}
JSON
for worker in worker-live worker-old worker-cleaned; do
  launch "$worker" "$HIGH" ce-work
  WORKER_NOTE="$(state_value "$worker" pending note_path)"
  write_note "$worker"
  launch "$worker" "$HIGH" ce-work
  if [ "$worker" = worker-cleaned ]; then
    expect_allow "a cleaned worker can release as an attended session" 440000 usage release over
  else
    expect_prompt "coordinator $worker keeps its refusal with a complete note" "$WORKER_NOTE" 440000 usage over
  fi
done

record "$TMP/typed.jsonl" compact
record "$TMP/typed.jsonl" usage 50000
launch typed-offset "$TMP/typed.jsonl" ce-work UserPromptExpansion
expect_prompt "a compaction before the first typed stage prompts" "compacted since last stage launch" 50000 usage compacted
write_note typed-offset
launch typed-offset "$TMP/typed.jsonl" ce-work UserPromptExpansion
expect_allow "attended typed launch releases after compaction" 50000 usage release compacted
TYPED_SIZE=$(( $(wc -c < "$TMP/typed.jsonl") ))
if [ "$(state_value typed-offset last_allowed offset)" = "$TYPED_SIZE" ] &&
   [ "$(state_value typed-offset last_allowed tool_use_id)" = null ]; then
  ok "allowed typed launch records the transcript EOF and no tool use ID"
else
  bad "allowed typed launch records the transcript EOF and no tool use ID"
fi
record "$TMP/typed.jsonl" usage 440000
launch typed-offset "$TMP/typed.jsonl" ce-work
expect_prompt "over-threshold launch sees the typed offset after compaction" "over threshold" 440000 usage over
launch typed-offset "$TMP/typed.jsonl" ce-work
expect_prompt "retry still uses the typed offset" "over threshold" 440000 usage over

launch push-first "$HIGH" ce-commit-push-pr
expect_prompt "ce-commit-push-pr pushes first without opening the PR" \
  "First commit and push this session's work through the ordinary pre-push check. At ce-commit-push-pr, push the branch without opening the PR." \
  440000 usage over
if [[ "$REASON" == "Rotate now:"*"First commit and push"*"Then run ce-handoff create"*"This hook prompts rather than enforces."* ]]; then
  ok "refusal orders the push before the handoff and describes the prompt"
else
  bad "refusal orders the push before the handoff and describes the prompt"
fi

SESSION=unknown EVENT=unknown SKILL=unknown
OUT="$(printf 'not json' | python3 -X utf8 "$HOOK" 2>&1)"; RC=$?
expect_allow "malformed stdin fails open with JSONDecodeError in the log" unknown none crash-allow JSONDecodeError
export HOME="$TMP/broken-home" USERPROFILE="$TMP/broken-home"
mkdir -p "$HOME/.claude/handoffs"
: > "$HOME/.claude/handoffs/.state"
launch state-crash "$HIGH" ce-work
expect_allow "a state path exception fails open and logs crash-allow" unknown none crash-allow NotADirectoryError

echo "$PASSES passed, $FAILS failed"
[ "$FAILS" -eq 0 ]
