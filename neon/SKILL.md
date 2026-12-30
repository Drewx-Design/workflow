---
name: neon
description: Ask Gemini 4 Neon for an independent cross-family review via agy. Use for standing triggers (final review of risky/irreversible-set code before Ready, frozen Durable plan review, debug escalation after two falsified hypotheses, weekly instruction contradiction sweep), or when the operator asks for Neon.
---

# Neon

Gemini 4 Neon runs non-interactively through `agy` (the Antigravity CLI) with all tools denied and strict JSON schema enforcement. Use it for high-leverage independent cross-family review rather than routine implementation or brainstorming.

## Standing triggers

- **Final review of irreversible-set code before Ready:** auth, permissions, secrets, money, privacy; schema, migration, backfill, or persistent-data mutation; concurrency.
- **Frozen Durable plan review:** send the frozen plan without other reviewers' conclusions; treat findings with a rebuttable presumption grounded in code, tests, or traces.
- **Debug escalation:** after two falsified hypotheses, send the failing behavior, hypothesis ledger, and relevant code.
- **Weekly contradiction sweep:** check global instruction files (`~/.claude/CLAUDE.md`, `AGENTS.md`, etc.) for conflicting rules.

An empty or failed Neon answer is a **failed review**, never a clean one: retry once, then report the failure to the operator (or fall back to another independent reviewer if configured). Like every reviewer, Neon never implements or mutates the repository.

## Ask

Write the packet as files (the diff or plan, the code it touches, and neighboring handlers), then run:

```bash
~/.agents/skills/neon/scripts/neon.py --role <role> <file>...
```

| Role | Use for |
|---|---|
| `reviewer` | final review of risky/irreversible-set code; frozen Durable plan review |
| `premise` | premise attack on a problem statement, without your proposed solution |
| `debug` | after two falsified hypotheses: failing behavior, hypothesis ledger, and code |
| `contradictions` | weekly sweep of your global instruction files (`~/.claude/CLAUDE.md`, `AGENTS.md`) |

Stdout is a JSON object with a `findings` array, and nothing else. Each finding is one assertion with cited packet lines. Files under the working directory keep their relative path in the packet; any other file is named by its base name. A call takes 2 to 10 minutes.

## Exit codes

- `0`: findings printed. Check each citation against the source, then act on the finding unless code, a test, or a trace contradicts it. For `contradictions`, an empty list is a clean sweep; for `reviewer`, an empty `findings` list is accepted only when `clean_verdict` states what was verified clean.
- `1` (failed) or `3` (no findings from `premise` or `debug`, or from `reviewer` without a `clean_verdict`): a failed review, never a clean one. Retry once; if the retry also fails, report that Neon failed twice rather than treating the artifact as reviewed.
- `2`: Neon unavailable (`agy` missing, signed out, or Gemini 4 Neon not listed). Report unavailability to the operator.
- `4`: optional deny-list scan (`NEON_DENY_SCAN` or sibling `glm-opinion/scripts/deny-scan.sh`) matched a restricted name; nothing was sent. Remove the name and retry.
- `5`: bad call arguments or unreadable file; nothing was sent. Fix the call.

Every call appends a line to `~/.local/share/neon/calls.log` (time, role, outcome, run id); raw runs stay under `~/.local/share/neon/runs/`.
