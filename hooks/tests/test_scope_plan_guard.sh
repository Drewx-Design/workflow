#!/usr/bin/env bash
# Run scope_plan_guard.py against fixture plan files.
set -u

HERE="$(cd "$(dirname "$0")/.." && pwd)"
HOOK="$HERE/scope_plan_guard.py"
TMP="$(mktemp -d)" && [ -d "$TMP" ] || { echo "mktemp failed" >&2; exit 1; }
trap 'rm -rf "$TMP"' EXIT
export HOME="$TMP/home" USERPROFILE="$TMP/home"
mkdir -p "$HOME" "$TMP/repo/docs/plans"

PASSES=0
FAILS=0
ok() { echo "ok   $1"; PASSES=$((PASSES + 1)); }
bad() { echo "FAIL $1"; FAILS=$((FAILS + 1)); }

run_hook() {
  local skill="$1"
  local args="$2"
  OUT="$(python3 -c '
import json, sys
skill, args, cwd = sys.argv[1:]
print(json.dumps({
    "hook_event_name": "PreToolUse",
    "tool_name": "Skill",
    "tool_input": {"skill": skill, "args": args},
    "cwd": cwd,
}))
' "$skill" "$args" "$TMP/repo" | python3 -X utf8 "$HOOK")"; RC=$?
}

LOG="$HOME/.claude/logs/scope-control.log"

last_log() {
  [ -f "$LOG" ] && tail -n 1 "$LOG" || true
}

# 1. Complete UI plan (has R-scope and surface inventory) -> silent allow
cat > "$TMP/repo/docs/plans/complete-ui.md" <<'MD'
# Plan: Settings Modal

## Requirements
- R-scope: implement only the user-facing surfaces listed in the surface inventory below.

## Surface Inventory
- Settings modal header and save button

## Implementation Units
1. Add the save button inside the settings modal.
MD
run_hook "compound-engineering:ce-work" "plan:docs/plans/complete-ui.md"
if [ "$RC" -eq 0 ] && [ -z "$OUT" ]; then
  ok "complete UI plan passes silently"
else
  bad "complete UI plan passes silently (rc=$RC out=$OUT)"
fi

# 2. UI plan missing both R-scope and surface inventory
cat > "$TMP/repo/docs/plans/missing-both.md" <<'MD'
# Plan: Dashboard Banner

## Implementation Units
1. Add a welcome banner and toast notification to the dashboard page.
MD
run_hook "ce-work" "docs/plans/missing-both.md"
if [ "$RC" -eq 0 ] && [[ "$OUT" == *"missing both (R-scope requirement and surface inventory)"* ]] && [[ "$(last_log)" == *$'\tmissing: both' ]]; then
  ok "UI plan missing both emits additionalContext and logs missing: both"
else
  bad "UI plan missing both emits additionalContext and logs missing: both (rc=$RC out=$OUT log=$(last_log))"
fi

# 3. UI plan missing only R-scope (via lfg)
cat > "$TMP/repo/docs/plans/missing-rscope.md" <<'MD'
# Plan: Edit Dialog

## Surface Inventory
- Edit dialog form

## Implementation Units
1. Wire the edit form button.
MD
run_hook "compound-engineering:lfg" "plan:docs/plans/missing-rscope.md"
if [ "$RC" -eq 0 ] && [[ "$OUT" == *"missing r-scope (R-scope requirement)"* ]] && [[ "$(last_log)" == *$'\tmissing: r-scope' ]]; then
  ok "UI plan missing R-scope emits additionalContext on lfg"
else
  bad "UI plan missing R-scope emits additionalContext on lfg (rc=$RC out=$OUT log=$(last_log))"
fi

# 4. UI plan missing only surface inventory
cat > "$TMP/repo/docs/plans/missing-inventory.md" <<'MD'
# Plan: Tooltip Polish

## Requirements
- R-scope: only the user-facing surfaces explicitly requested.

## Implementation Units
1. Update the tooltip label copy.
MD
run_hook "ce-work" "plan:docs/plans/missing-inventory.md"
if [ "$RC" -eq 0 ] && [[ "$OUT" == *"missing inventory (surface inventory)"* ]] && [[ "$(last_log)" == *$'\tmissing: inventory' ]]; then
  ok "UI plan missing surface inventory emits additionalContext"
else
  bad "UI plan missing surface inventory emits additionalContext (rc=$RC out=$OUT log=$(last_log))"
fi

# 5. Non-UI plan (UI terms only under Non-goals) -> silent allow
cat > "$TMP/repo/docs/plans/backend-only.md" <<'MD'
# Plan: Queue Retry Backoff

## Implementation Units
1. Add exponential backoff to the background job worker.

## Non-goals
- No UI screens, buttons, or modals.
MD
run_hook "ce-work" "plan:docs/plans/backend-only.md"
if [ "$RC" -eq 0 ] && [ -z "$OUT" ]; then
  ok "backend-only plan with UI words only under Non-goals passes silently"
else
  bad "backend-only plan with UI words only under Non-goals passes silently (rc=$RC out=$OUT)"
fi

# 6. Non-work skill ignored
run_hook "ce-plan" "plan:docs/plans/missing-both.md"
if [ "$RC" -eq 0 ] && [ -z "$OUT" ]; then
  ok "non-work skill (ce-plan) is ignored"
else
  bad "non-work skill (ce-plan) is ignored (rc=$RC out=$OUT)"
fi

# 7. Missing plan file fails open and logs plan-not-found
run_hook "ce-work" "plan:docs/plans/does-not-exist.md"
if [ "$RC" -eq 0 ] && [ -z "$OUT" ] && [[ "$(last_log)" == *$'\tplan-not-found' ]]; then
  ok "missing plan file fails open and logs plan-not-found"
else
  bad "missing plan file fails open and logs plan-not-found (rc=$RC out=$OUT log=$(last_log))"
fi

# 8. Malformed stdin fails open
OUT="$(printf 'not json' | python3 -X utf8 "$HOOK" 2>/dev/null)"; RC=$?
if [ "$RC" -eq 0 ] && [ -z "$OUT" ]; then
  ok "malformed stdin fails open"
else
  bad "malformed stdin fails open (rc=$RC out=$OUT)"
fi

echo "$PASSES passed, $FAILS failed"
[ "$FAILS" -eq 0 ]
