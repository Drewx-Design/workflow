#!/usr/bin/env bash
# Offline exit-code contract for neon.py, with stub ask-neon.sh and deny-scan.sh.
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(mktemp -d)" || exit 1
trap 'rm -rf "$ROOT"' EXIT
mkdir -p "$ROOT/skills/neon/scripts" "$ROOT/skills/glm-opinion/scripts" "$ROOT/work"
cp "$HERE/neon.py" "$ROOT/skills/neon/scripts/"
cp -R "$HERE/../references" "$ROOT/skills/neon/"
cat > "$ROOT/skills/neon/scripts/ask-neon.sh" <<'STUB'
#!/usr/bin/env bash
while [ "$#" -gt 0 ]; do [ "$1" = --run-dir ] && run="$2"; shift; done
echo "stub status line"
case "$STUB_NEON" in
  unavailable) exit 2 ;;
  failed) exit 1 ;;
  empty) printf '{"structured_output": {"role": "x", "findings": []}}' > "$run/raw.json" ;;
  clean) printf '{"structured_output": {"role": "reviewer", "findings": [], "clean_verdict": "Verified all lines in a.txt with no defects."}}' > "$run/raw.json" ;;
  *) printf '{"structured_output": {"role": "x", "findings": [{"assertion": "a", "citations": []}]}}' > "$run/raw.json" ;;
esac
STUB
cat > "$ROOT/skills/glm-opinion/scripts/deny-scan.sh" <<'STUB'
#!/usr/bin/env bash
case "$STUB_SCAN" in match) echo "1 name matched (line 2)" >&2; exit 3 ;; broken) exit 4 ;; esac
STUB
printf 'line one\nline two\n' > "$ROOT/work/a.txt"
PASS=0; FAIL=0
run() { # run <expected exit> <description> <env...> -- <args...>
  local want="$1" desc="$2"; shift 2
  local envs=(); while [ "$1" != -- ]; do envs+=("$1"); shift; done; shift
  OUT="$(cd "$ROOT/work" && env NEON_HOME="$ROOT/home" STUB_NEON=ok STUB_SCAN=clean ${envs[@]+"${envs[@]}"} \
    python3 -B "$ROOT/skills/neon/scripts/neon.py" "$@" 2>"$ROOT/err")"
  local code=$?
  if [ "$code" -eq "$want" ]; then PASS=$((PASS+1)); echo "ok   - $desc"; else FAIL=$((FAIL+1)); echo "FAIL - $desc (exit $code)"; fi
}
run 0 "findings: exit 0" -- --role reviewer a.txt
python3 -c 'import json,sys; json.loads(sys.argv[1])' "$OUT" && PASS=$((PASS+1)) && echo "ok   - stdout is only JSON" || { FAIL=$((FAIL+1)); echo "FAIL - stdout is only JSON"; }
grep -q '^=== FILE: a.txt ===$' "$ROOT"/home/runs/*/packet.txt && grep -q '^2: line two$' "$ROOT"/home/runs/*/packet.txt && PASS=$((PASS+1)) && echo "ok   - packet names the file relative to cwd" || { FAIL=$((FAIL+1)); echo "FAIL - packet naming"; }
run 3 "empty reviewer answer is a failed review" STUB_NEON=empty -- --role reviewer a.txt
run 0 "clean reviewer answer with clean_verdict exits 0" STUB_NEON=clean -- --role reviewer a.txt
run 3 "clean_verdict does not exempt premise from findings" STUB_NEON=clean -- --role premise a.txt
run 0 "empty contradictions sweep is clean" STUB_NEON=empty -- --role contradictions a.txt
run 1 "Neon failure: exit 1" STUB_NEON=failed -- --role debug a.txt
run 2 "Neon unavailable: exit 2" STUB_NEON=unavailable -- --role premise a.txt
run 4 "scan match: exit 4" STUB_SCAN=match -- --role reviewer a.txt
run 5 "scan cannot run: exit 5, not a match" STUB_SCAN=broken -- --role reviewer a.txt
run 5 "bad role: exit 5, not unavailable" -- --role brainstorm a.txt
run 5 "missing file: exit 5" -- --role reviewer missing.txt
[ "$(wc -l < "$ROOT/home/calls.log")" -eq 10 ] && PASS=$((PASS+1)) && echo "ok   - every call after argument parsing is logged" || { FAIL=$((FAIL+1)); echo "FAIL - calls.log lines"; }
echo "$PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
