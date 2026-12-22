# Setup Guide: Running the Full Compound Engineering Loop with Neon + Claude Code

[Back to How I use Compound Engineering](README.md) · [Starter Instructions](starter-instructions.md) · [Guard Hooks](../hooks/README.md) · [Neon Review Skill](../neon/README.md) · [Herdr Coordinator](../herdr-coordinator/README.md) · [Worktree Cleanup](../worktree-cleanup/README.md)

This guide walks through setting up the end-to-end **Compound Engineering** workflow using **two model families** — **Gemini 4 Neon** (via Antigravity `agy`) and **Claude Code** — orchestrated inside **[Herdr](https://herdr.dev)** with automatic worktree cleanup.

The goal: you start from a product question or `/ce:brainstorm` (or a GitHub issue), and the coordinator drives the work all the way through planning, implementation, cross-family review, PR creation, compounding, cleanup, and `/ce:retro` — interrupting you **only** for decisions that actually require human judgment.

---

## 1. Roles at a Glance (Neon + Claude)

| Role | Tool / Model | What it owns |
| --- | --- | --- |
| **You (Operator)** | Human | Product direction, plan sign-off, genuine product/UX trade-offs, credentials, unknown business facts, and final merges to `main`. |
| **Coordinator** | **Gemini 4 Neon** (`agy` in Herdr) — or Claude Code | Runs [herdr-coordinator](../herdr-coordinator/README.md): spawns workers in isolated Git worktrees, pushes them across stages, answers routine technical/testing/sequencing questions against your lane brief, rotates long sessions at stage boundaries (`fresh`), triggers `ce:retro` after merge, and surfaces only real decisions to you. |
| **Workers** | **Claude Code** (in Herdr tabs) | Runs the [Compound Engineering](https://github.com/EveryInc/compound-engineering-plugin) stages inside isolated worktrees: `/ce:brainstorm`, `/ce:plan`, `/ce:work`, `/ce:debug`, `/ce:code-review`, `/ce:commit-push-pr`, `/ce:compound`, `/ce:handoff`, `/ce:retro`. |
| **Independent Reviewer** | **Gemini 4 Neon** ([neon skill](../neon/README.md)) | Reviews Claude's frozen plans, risky diffs, and 2-hypothesis debug stalls via `neon.py` (tools denied, strict JSON findings) so the author's model family never grades its own homework alone. |
| **Guard Hooks** | **[hooks](../hooks/README.md)** | Two lightweight Claude Code hooks: `stage_context_guard.py` prompts for `/ce:handoff` at 400K tokens or after compaction before stage transitions; `scope_plan_guard.py` nudges before `/ce:work` or `/lfg` when a UI plan is missing `R-scope` or a surface inventory. |
| **Housekeeping** | **[worktree-cleanup](../worktree-cleanup/README.md)** | Removes verified clean, merged worktrees immediately on closeout; salvages dirty/abandoned trees onto local `salvage/` branches nightly so nothing is lost. |

*(Optional later: you can add Codex or GLM as extra implementation or premise-review seats without changing the loop — see [README.md](README.md#who-handles-which-decisions).)*

---

## 2. The End-to-End Loop

```text
/ce:brainstorm  ──►  /ce:plan (+ Neon review)  ──►  /ce:work or /ce:debug
       ▲                                                      │
       │                                                      ▼
   /ce:retro  ◄──  merge + worktree cleanup  ◄──  /ce:commit-push-pr  ◄──  /ce:code-review (+ Neon)
                                                        ▲
                                                   /ce:compound
                                          (plus /ce:handoff + `fresh` at stage boundaries)
```

### Every Compound Engineering Command in the Loop

| Stage / Command | Purpose | Who drives it | Output / Gate |
| --- | --- | --- | --- |
| **`/ce:brainstorm`** | Frame the problem, user outcomes, constraints, and non-goals before touching code. | You + Claude (or coordinator kicks off a worker) | Requirements doc / Product Contract (`docs/plans/...`) |
| **`/ce:plan`** | Ground against the real codebase, split into bounded Implementation Units, add acceptance examples and (for UI work) a **surface inventory** + **R-scope** rule. | Claude authors; **Neon reviews the frozen plan** independently | Frozen plan ready for your one-line approval |
| **`/ce:work`** | Implement the approved plan unit-by-unit with defect-detecting tests (each test must fail without the fix and pass with it). | Claude worker in its own Git worktree | Working commits + passing verification |
| **`/ce:debug`** | Diagnose a bug using an explicit **hypothesis → test → result** ledger; bring in Neon if two hypotheses fail. | Claude worker (escalate to Neon on deadlocks) | Root-cause fix + regression test |
| **`/ce:code-review`** | Review the diff against the frozen plan (`plan:<path>`) and mechanical risk triggers (auth/permissions, persistent data, concurrency, external APIs, irreversible rollout). | Claude + **Neon cross-family review** | Verified findings fixed before opening Ready PR |
| **`/ce:compound`** | Distill a durable lesson into repo docs/instructions **before opening the PR** whenever a run hit a falsified debug hypothesis or unplanned UI addition. | Claude worker (`mode:non-interactive` in hands-off runs) | `Compound: created <path>` or `Compound: skipped <reason>` in PR body |
| **`/ce:commit-push-pr`** | Open the PR with a 2–3 sentence summary, collapsible `Run notes` (`Decisions and open uncertainty`, `Not run:`, `Compound:`), and `Additions not traced to plan` last. | Claude worker | Draft/Ready PR waiting for your merge |
| **`/ce:handoff`** | Write a compact handoff note (`Verification state`, `Pending stage`, etc.) when a session grows large at a stage boundary. | Worker writes note → coordinator runs `herdr_coord.py fresh` | Fresh worker session in the same worktree |
| **`/ce:retro`** | Review recent lane sessions after a merge and propose concrete fixes to lane docs, skills, or global instructions. | Coordinator relays a settled worker after merge (at most weekly per lane) | Small PRs / instruction updates so the system gets smarter |
| **`/lfg`** | Streamlined hands-off pipeline that chains planning, implementation, review, compounding, and PR creation in one run once scope is clear. | Claude worker supervised by coordinator | End-to-end PR |

---

## 3. Step-by-Step Install (macOS & Windows)

### Prerequisites
- **Git**, **GitHub CLI** (`gh`, logged in via `gh auth login`)
- **Python 3.10+** and **Node.js 20+**
- **[Herdr](https://herdr.dev)** (0.9.5+, terminal multiplexer for coding agents)
- **Claude Code** (auto mode enabled)
- **Antigravity (`agy`)** signed in with **Gemini 4 Neon**

### Step 1 — Install the Compound Engineering plugin in Claude Code
Follow [EveryInc/compound-engineering-plugin](https://github.com/EveryInc/compound-engineering-plugin) to install the plugin so `/ce:brainstorm`, `/ce:plan`, `/ce:work`, `/ce:debug`, `/ce:code-review`, `/ce:commit-push-pr`, `/ce:compound`, `/ce:handoff`, `/ce:retro`, and `/lfg` are available in Claude Code.

### Step 2 — Clone this repo and copy skills, hooks & cleanup into place

**macOS / Linux:**
```bash
git clone https://github.com/Drewx-Design/workflow.git ~/CodeProjects/workflow

# 1. Copy the coordinator AND neon review skills for BOTH Claude Code and Antigravity (agy / Neon)
mkdir -p ~/.claude/skills ~/.agents/skills
cp -R ~/CodeProjects/workflow/herdr-coordinator ~/.claude/skills/herdr-coordinator
cp -R ~/CodeProjects/workflow/herdr-coordinator ~/.agents/skills/herdr-coordinator
cp -R ~/CodeProjects/workflow/neon ~/.agents/skills/neon
cp -R ~/CodeProjects/workflow/neon ~/.claude/skills/neon

# 2. Copy the stage context guard & scope plan guard hooks
mkdir -p ~/.claude/hooks ~/.claude/logs
cp ~/CodeProjects/workflow/hooks/stage_context_guard.py ~/.claude/hooks/stage_context_guard.py
cp ~/CodeProjects/workflow/hooks/scope_plan_guard.py ~/.claude/hooks/scope_plan_guard.py

# 3. Copy worktree cleanup and create your config
mkdir -p ~/.claude/scripts ~/.claude/worktree-sweep
cp -R ~/CodeProjects/workflow/worktree-cleanup ~/.claude/scripts/worktree-sweep
cp ~/.claude/scripts/worktree-sweep/config.example.json ~/.claude/worktree-sweep/config.json
```

**Windows (PowerShell):**
```powershell
git clone https://github.com/Drewx-Design/workflow.git "$HOME/CodeProjects/workflow"

New-Item -ItemType Directory -Force -Path "$HOME/.claude/skills", "$HOME/.agents/skills", "$HOME/.claude/hooks", "$HOME/.claude/logs", "$HOME/.claude/scripts", "$HOME/.claude/worktree-sweep" | Out-Null
Copy-Item -Recurse "$HOME/CodeProjects/workflow/herdr-coordinator" "$HOME/.claude/skills/herdr-coordinator"
Copy-Item -Recurse "$HOME/CodeProjects/workflow/herdr-coordinator" "$HOME/.agents/skills/herdr-coordinator"
Copy-Item -Recurse "$HOME/CodeProjects/workflow/neon" "$HOME/.agents/skills/neon"
Copy-Item -Recurse "$HOME/CodeProjects/workflow/neon" "$HOME/.claude/skills/neon"
Copy-Item "$HOME/CodeProjects/workflow/hooks/stage_context_guard.py" "$HOME/.claude/hooks/stage_context_guard.py"
Copy-Item "$HOME/CodeProjects/workflow/hooks/scope_plan_guard.py" "$HOME/.claude/hooks/scope_plan_guard.py"
Copy-Item -Recurse "$HOME/CodeProjects/workflow/worktree-cleanup" "$HOME/.claude/scripts/worktree-sweep"
Copy-Item "$HOME/CodeProjects/workflow/worktree-cleanup/config.example.json" "$HOME/.claude/worktree-sweep/config.json"
```

### Step 3 — Allow coordinator commands, wire hooks & verify tests
1. **Claude Code permissions** (`/permissions` → Allow): add `Bash(python3 *herdr_coord.py*)` (macOS) or `PowerShell(python *herdr_coord.py*)` / `Bash(python *herdr_coord.py*)` (Windows).
2. **Wire the two guard hooks in `~/.claude/settings.json`** — merge this `"hooks"` block into `~/.claude/settings.json` (on Windows, use `python -X utf8` and full paths like `C:/Users/<you>/.claude/hooks/...`):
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
3. **Edit `~/.claude/worktree-sweep/config.json`**: set `"roots"` to the directories holding your Git repos (e.g., `["~/CodeProjects"]`) and remove any paths that don't exist on your machine.
4. **Optional Herdr Insight panel (macOS/Linux):**
   ```bash
   herdr plugin link ~/.claude/skills/herdr-coordinator
   ```
5. **Optional background schedules:**
   - Coordinator reboot recovery: see [herdr-coordinator/README.md](../herdr-coordinator/README.md#enable--verify)
   - Nightly worktree cleanup: see [worktree-cleanup/README.md](../worktree-cleanup/README.md#5-schedule-nightly-runs-optional)
6. **Verify all test suites pass:**
   ```bash
   (cd ~/.claude/skills/herdr-coordinator && pytest -q)
   (cd ~/.claude/scripts/worktree-sweep && node --test test/*.test.mjs)
   bash ~/.agents/skills/neon/scripts/test_ask_neon.sh
   bash ~/.agents/skills/neon/scripts/test_neon.sh
   bash ~/CodeProjects/workflow/hooks/tests/test_stage_context_guard.sh
   bash ~/CodeProjects/workflow/hooks/tests/test_scope_plan_guard.sh
   ```

### Step 4 — Install your global operating instructions
Copy [starter-instructions.md](starter-instructions.md) into:
- `~/.claude/CLAUDE.md` (read by every Claude Code worker session — if you already have one, merge the sections you want instead of overwriting):
  ```bash
  cp ~/CodeProjects/workflow/compound-engineering/starter-instructions.md ~/.claude/CLAUDE.md
  ```
- Your Antigravity / Neon global rules (`~/.gemini/config/GEMINI.md`, mirroring the shared rules alongside any CLI command-shape preferences) or repository `AGENTS.md`

Adjust the wording to match your own preferences — keep rules short and give each rule **one home**.

---

## 4. Running Your First Full Loop

1. **Open Herdr** in your repository workspace and name your coordinator tab (for example `main` or `feature-x`).
2. **Start Antigravity (`agy` on Gemini 4 Neon)** in that coordinator tab and tell it to load the `herdr-coordinator` skill:
   - It runs `status`, opens the optional `Insight` split panel on the right, drafts a 1-page **lane brief** (your `Goal`, `Deferred`, and `Decisions that are yours`), and starts `follow --wake` in the background.
3. **Kick off work — two ways:**
   - **From a fresh idea:** Ask the coordinator to start an ad-hoc worker (`start-adhoc "feature-name"`) and send it `/ce:brainstorm <your goal>`. Answer the brainstorm questions, let Claude write the plan via `/ce:plan`, have **Neon** review the frozen plan, and approve the plan. From there the coordinator pushes the worker straight through `/ce:work` → `/ce:code-review` → `/ce:compound` → `/ce:commit-push-pr`.
   - **From GitHub issues:** Label issues `ce:work`, `ce:debug`, `ce:plan`, `ce:brainstorm`, or `ce:lfg` (or add `CE entry: /ce:work ...` in the issue body) and tell the coordinator: `start #12 #15`.
4. **Stay out of the weeds while it runs:**
   - Routine technical questions (file layout, test approach, sequencing, confirming the next stage) are answered automatically by the coordinator via `relay` against your lane brief.
   - Only **five decision kinds** interrupt you: `product`, `merge`, `credentials`, `facts`, and `plan` approval — always accompanied by the coordinator's recommendation.
   - If a worker hits a context boundary between stages, it writes a `/ce:handoff` note and the coordinator automatically rotates it via `herdr_coord.py fresh` in the same worktree.
   - If a worker fails two correction rounds on the same defect or behavior, the coordinator applies the **two-round revert rule**: stop patching the accumulated branch, abandon/reset to a clean base, tighten the spec/invariants, and restart fresh.
5. **Merge, clean up, and retro:**
   - When the PR is ready, inspect the 2–3 sentence summary and `Additions not traced to plan` block, polish anything UX-facing, and merge.
   - On closeout (`cleanup --closeout`), the coordinator automatically closes the finished tab and removes its verified clean merged worktree (keeping the branch); dirty or abandoned trees are marked done for the nightly `worktree-cleanup` salvage sweep.
   - After a milestone or weekly batch merges, have the coordinator relay a settled worker to run **`/ce:retro`** over the lane's sessions and propose small, concrete improvements to your lane brief, skills, or `CLAUDE.md`.
