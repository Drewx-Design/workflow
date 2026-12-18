# Claude Code Guard Hooks

Two lightweight, zero-dependency Python hooks for Claude Code that enforce two hard-won Compound Engineering guardrails automatically:

| Hook | Trigger | What it does | Log file |
| --- | --- | --- | --- |
| [`stage_context_guard.py`](stage_context_guard.py) | `PreToolUse` (`Skill`) and `UserPromptExpansion` | Before launching a stage skill (`ce-brainstorm`, `ce-plan`, `ce-work`, `ce-debug`, `ce-code-review`, `ce-commit-push-pr`, `lfg`), checks session token usage (threshold **400,000 tokens**) and whether compaction happened since the last stage. When over threshold or compacted, pauses the launch and tells the worker to commit/push, write a `/ce:handoff` note (requiring `Verification state` and `Pending stage`), and hand off so `herdr_coord.py fresh` can rotate into a clean session. Attended sessions can release once after writing the note; active coordinator workers stay gated until rotated. | `~/.claude/logs/stage-context.log` |
| [`scope_plan_guard.py`](scope_plan_guard.py) | `PreToolUse` (`Skill`) | Before `ce-work` or `lfg` starts implementing a plan that mentions UI surfaces (outside `Non-goals`), checks whether the plan includes both an **`R-scope`** requirement and a **`Surface Inventory`**. If either is missing, injects `additionalContext` reminding Claude to add the missing section before coding and not invent surfaces outside the inventory. Never hard-blocks; always fails open. | `~/.claude/logs/scope-control.log` |

Both hooks fail open on unexpected input or I/O errors so a hook bug never wedges a session.

---

## Install

### macOS / Linux

```bash
mkdir -p ~/.claude/hooks ~/.claude/logs
ln -s ~/CodeProjects/workflow/hooks/stage_context_guard.py ~/.claude/hooks/stage_context_guard.py
ln -s ~/CodeProjects/workflow/hooks/scope_plan_guard.py ~/.claude/hooks/scope_plan_guard.py
```

### Windows (PowerShell)

```powershell
New-Item -ItemType Directory -Force -Path "$HOME/.claude/hooks", "$HOME/.claude/logs" | Out-Null
Copy-Item "$HOME/CodeProjects/workflow/hooks/stage_context_guard.py" "$HOME/.claude/hooks/stage_context_guard.py"
Copy-Item "$HOME/CodeProjects/workflow/hooks/scope_plan_guard.py" "$HOME/.claude/hooks/scope_plan_guard.py"
```

*(On Windows, use `python` instead of `python3` in `~/.claude/settings.json` below if `python3` is not on your `PATH`.)*

---

## Wire Into `~/.claude/settings.json`

Add (or merge into) the `"hooks"` block of `~/.claude/settings.json`:

```json
{
  "hooks": {
    "PreToolUse": [
      {
        "matcher": "Skill",
        "hooks": [
          {
            "type": "command",
            "command": "python3 -X utf8 ~/.claude/hooks/stage_context_guard.py"
          },
          {
            "type": "command",
            "command": "python3 -X utf8 ~/.claude/hooks/scope_plan_guard.py"
          }
        ]
      }
    ],
    "UserPromptExpansion": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "python3 -X utf8 ~/.claude/hooks/stage_context_guard.py"
          }
        ]
      }
    ]
  }
}
```

- On Windows, replace `~/.claude/hooks/...` with an explicit path like `C:/Users/<you>/.claude/hooks/stage_context_guard.py` (or `%USERPROFILE%\\.claude\\hooks\\...`) and `python -X utf8`.
- `UserPromptExpansion` catches manually typed `/ce:work` slash commands in addition to model-invoked `Skill` tool calls.

---

## Verify (Tests)

Both hooks ship with standalone bash test suites that run in isolated temporary directories and do not touch your real `~/.claude/` state:

```bash
bash ~/CodeProjects/workflow/hooks/tests/test_stage_context_guard.sh
bash ~/CodeProjects/workflow/hooks/tests/test_scope_plan_guard.sh
```
