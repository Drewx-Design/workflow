# Herdr coordinator

A cross-platform (macOS and Windows) Claude Code skill that runs parallel Claude Code workers in [herdr](https://herdr.dev), one per GitHub issue. Use it to supervise multiple workers without babysitting every terminal and bring only the decisions that need you back to one place.

One session acts as coordinator. Given `start #12 #15 #18`, it opens a branch and sibling worktree for each issue, starts workers in auto mode, and hands them their entry commands. A detached watcher follows progress and surfaces questions, finished PRs, stalls, and quota waits. Multiple coordinators can share a repository through separate, session-owned lanes, and an optional Insight plugin pane groups pending decisions in a right-hand split.

## Quickstart (copy & use)

Requirements: **Python 3.10+**, `git`, authenticated `gh`, [herdr](https://herdr.dev) (`HERDR_ENV=1`), and Claude Code (or another Herdr-supported agent). Zero external Python runtime dependencies.

### macOS / Linux

```bash
git clone https://github.com/Drewx-Design/workflow.git ~/CodeProjects/workflow
mkdir -p ~/.claude/skills
ln -s ~/CodeProjects/workflow/herdr-coordinator ~/.claude/skills/herdr-coordinator
```

### Windows (PowerShell)

```powershell
git clone https://github.com/Drewx-Design/workflow.git "$HOME/CodeProjects/workflow"
New-Item -ItemType Directory -Force -Path "$HOME/.claude/skills" | Out-Null
New-Item -ItemType Junction -Path "$HOME/.claude/skills/herdr-coordinator" -Target "$HOME/CodeProjects/workflow/herdr-coordinator"
```

### Enable & verify

1. **Allow the CLI in Claude Code** (`/permissions` → Allow): add `Bash(python3 *herdr_coord.py*)` (macOS) or `PowerShell(python *herdr_coord.py*)` / `Bash(python *herdr_coord.py*)` (Windows).
   - **Using Antigravity (`agy`) as the coordinator?** Also symlink `ln -s ~/CodeProjects/workflow/herdr-coordinator ~/.agents/skills/herdr-coordinator`, allow `command(python3 ...herdr_coord.py)` in `~/.gemini/antigravity-cli/settings.json`, and tell `agy` in `~/.gemini/config/GEMINI.md` to run `herdr_coord.py` with `BypassSandbox: true` on the first try (it reads/writes outside the repo workspace).
2. **Optional Insight panel (macOS/Linux):** `herdr plugin link ~/.claude/skills/herdr-coordinator`
3. **Optional reboot recovery schedule:**
   - macOS: edit `YOUR_USERNAME` in [schedule/com.user.herdr-revive.plist](schedule/com.user.herdr-revive.plist), copy it to `~/Library/LaunchAgents/`, and run `launchctl load -w ~/Library/LaunchAgents/com.user.herdr-revive.plist`.
   - Windows: run `powershell -File scripts/install_logon_task.ps1` (remove with `-Remove`).
4. **Run the test suite:**
   ```bash
   cd ~/.claude/skills/herdr-coordinator
   pytest -q
   ```
5. Open a Claude Code session inside herdr in any GitHub repository and say `"start #12"` or `"what's the status?"`.

See [ADAPTING.md](ADAPTING.md) for full configuration options, entry-command customization, layout details, and recovery steps, and [SKILL.md](SKILL.md) (plus [references/](references/)) for the full coordinator operating rules.

## Worked example

Constructed illustration of the delivery tests, not a live worker conversation.

1. A worker asks whether an export should include archived items. The coordinator surfaces the question and its current state token.
2. You answer "Only active items." The relay checks that the answer still belongs to that worker, lane, and question.
3. The send is recorded, but delivery cannot be confirmed. The action becomes `delivery_unknown`; it is not automatically sent again.
4. If a later transcript confirms delivery, the existing action is reconciled. Otherwise it remains uncertain and blocks further sends until resolved.

This avoids treating "I did not receive a confirmation" as "the worker did not receive the answer." See [scripts/actions.py](scripts/actions.py) and `test_uncertain_text_step_stays_unknown_and_blocks_later_sends` in [tests/test_actions.py](tests/test_actions.py).

## Why it is built this way

- **Read producer evidence, not just screen status.** A pane can look idle while a worker is quota-limited, and completion status can change when viewed. Transcripts carry the authoritative session evidence, with captured form/screen handling where a pending question is absent from the transcript. See [scripts/transcript.py](scripts/transcript.py) and [tests/fixtures/README.md](tests/fixtures/README.md).
- **Bind answers to the question they answer.** Every relay carries a state token. Unsupported forms are refused and open holds stop sends mechanically instead of relying on prompt discipline alone. See [scripts/actions.py](scripts/actions.py) and [scripts/lanes.py](scripts/lanes.py).
- **Record uncertainty and restore supervision.** Sends are recorded before delivery; uncertain sends are never blindly retried. `start`, `restart`, and `go` bring up a missing watcher first. A `watcher_lost` hold stays open until you explicitly run `go`.
- **Keep state compact over time.** The watcher automatically archives settled old events (`.jsonl.gz`) and cleaned historical workers/actions (`registry-archive/*.json.gz`) on an hourly cadence with crash-safe write-archive-first ordering.
- **Pair with safe worktree cleanup.** Verified clean, merged worktrees are removed immediately on closeout (retaining their branches), while dirty or abandoned trees are marked done for the separate [worktree-cleanup](../worktree-cleanup/README.md) salvage sweep.
