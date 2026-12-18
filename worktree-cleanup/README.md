# Worktree cleanup (`worktree-sweep`)

A zero-dependency, cross-platform (**macOS and Windows**) Node.js tool that discovers Git worktrees across configured roots, clears rebuildable caches (`node_modules`, `.next`) on idle trees, salvages dirty/abandoned work onto local `salvage/` branches before removing checkouts, and deletes verified clean, merged worktrees while retaining their branches.

Pairs directly with [herdr-coordinator](../herdr-coordinator/README.md) (which calls `mark-done.mjs` and `record-hook.mjs`), or runs standalone on any multi-worktree Git workflow.

## Quickstart (copy & use)

Requirements: **Node.js 20+**, `git`, and (optional, for PR-status checks) authenticated `gh`. **Zero npm dependencies.**

### 1. Copy or link the scripts

**macOS / Linux:**
```bash
git clone https://github.com/Drewx-Design/workflow.git ~/CodeProjects/workflow
mkdir -p ~/.claude/scripts ~/.claude/worktree-sweep
ln -s ~/CodeProjects/workflow/worktree-cleanup ~/.claude/scripts/worktree-sweep
cp ~/.claude/scripts/worktree-sweep/config.example.json ~/.claude/worktree-sweep/config.json
```

**Windows (PowerShell):**
```powershell
git clone https://github.com/Drewx-Design/workflow.git "$HOME/CodeProjects/workflow"
New-Item -ItemType Directory -Force -Path "$HOME/.claude/scripts", "$HOME/.claude/worktree-sweep" | Out-Null
New-Item -ItemType Junction -Path "$HOME/.claude/scripts/worktree-sweep" -Target "$HOME/CodeProjects/workflow/worktree-cleanup"
Copy-Item "$HOME/.claude/scripts/worktree-sweep/config.example.json" "$HOME/.claude/worktree-sweep/config.json"
```

### 2. Edit `~/.claude/worktree-sweep/config.json`

Keep only `roots` that actually exist on your machine (a missing configured root fails discovery closed and holds worktrees):

```json
{
  "roots": ["~/CodeProjects"],
  "protected": [],
  "idleDays": 14,
  "abandonDays": 14,
  "transcriptHours": 72,
  "doneQuietHours": 2,
  "jobLogMinutes": 60
}
```

### 3. Dry run first, then apply

```bash
# Dry run (read-only; writes markdown report beside config.json)
node ~/.claude/scripts/worktree-sweep/sweep.mjs --config ~/.claude/worktree-sweep/config.json

# Apply removals, cache clearing, salvage, and stale-registration pruning
node ~/.claude/scripts/worktree-sweep/sweep.mjs --config ~/.claude/worktree-sweep/config.json --apply --prune
```

### 4. Mark a finished worktree done (optional)

Instead of deleting a worktree by hand, mark it done so the next sweep salvages any leftovers and removes it once quiet for `doneQuietHours` (default 2 hours):

```bash
node ~/.claude/scripts/worktree-sweep/mark-done.mjs /path/to/worktree --note "PR merged"
```

### 5. Schedule nightly runs (optional)

- **macOS:** edit `YOUR_USERNAME` in [schedule/com.user.worktree-sweep.plist](schedule/com.user.worktree-sweep.plist), copy it to `~/Library/LaunchAgents/`, and run:
  ```bash
  launchctl load -w ~/Library/LaunchAgents/com.user.worktree-sweep.plist
  ```
- **Windows:** run `powershell -File schedule/install-windows.ps1` (registers a 03:30 daily task without running it immediately).

### 6. Run the test suite

```bash
cd ~/.claude/scripts/worktree-sweep
node --test test/*.test.mjs
```

## Configuration keys

| Key | Meaning | Default |
| --- | --- | --- |
| `roots` | Directories searched (depth 3) for Git repositories and incoming symlinks/junctions | Required |
| `protected` | Paths never cleared or removed | `[]` |
| `idleDays` | Days of file inactivity before clearing root `node_modules`/`.next` on a retained tree | `14` |
| `abandonDays` | Days of file & HEAD inactivity before salvaging and removing an unmerged tree | `14` |
| `transcriptHours` | Recent Claude/Codex transcript & regular-file activity window (hours) | `72` |
| `doneQuietHours` | Quiet window for valid done-marked worktrees (hours) | `2` |
| `jobLogMinutes` | Recent Codex-job log activity window (minutes) | `60` |

## Safety & salvage guarantees

- **Unknown holds, never deletes.** Active processes (`ps`/`lsof` on macOS, CIM on Windows), recent transcripts, open PRs, Git locks, incoming symlinks/junctions, nested repositories, and configured `protected` paths all hold a worktree.
- **Fault-isolated discovery.** A broken child `.git` or truncated JSONL transcript line warns/skips rather than holding every sibling repository hostage; a missing configured root still fails closed.
- **Salvage-first for unfinished work.** Eligible dirty or unmerged trees commit all tracked and untracked files (plus reflog-only commits) to a local `salvage/<date>/<name>-<hash>` branch and move non-cache ignored files to `<stateDir>/salvage/<date>/files/<name>-<hash>/` before removing the checkout. Salvage branches and saved files are never deleted automatically.
- **Re-checks at the destructive boundary.** Immediately before clearing or removing each tree, the sweep re-reads live processes, links, Git status, HEAD, and files so a newly active tree is never touched.

### Restoring salvaged work

Find the branch in `<stateDir>/reports/latest.md` (or `git branch --list 'salvage/*'`), then:

```bash
git worktree add ../restored salvage/<date>/<name>-<hash>
```

The salvage commit message records the original path, branch, and HEAD. Copy back any ignored files from `<stateDir>/salvage/<date>/files/<name>-<hash>/`.

## Layout

| Path | Role |
| --- | --- |
| `sweep.mjs` | Main CLI (`--config`, `--apply`, `--prune`) |
| `mark-done.mjs` | Records an explicit completion mark tied to the worktree's current HEAD |
| `record-hook.mjs` | Optional Claude Code `PostToolUse` hook that records creator/purpose in `sweep-owner.json` |
| `lib/` | `discover.mjs`, `links.mjs`, `activity.mjs`, `classify.mjs`, `salvage.mjs`, `act.mjs`, `owner.mjs`, `platform.mjs`, `report.mjs` |
| `schedule/` | macOS `LaunchAgent` plist and Windows Task Scheduler installer |
| `test/` | Full Node test suite (`node --test test/*.test.mjs`) |

For background on how this replaced the earlier storage-manager workflow, see [CURRENT.md](CURRENT.md).
