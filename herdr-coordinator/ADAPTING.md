# Adapting herdr-coordinator

[Back to the tool overview](README.md). These are the requirements, configuration knobs, and layout details for running `herdr-coordinator` in your own setup on **macOS, Linux, or Windows 11**.

## Requirements

- **macOS, Linux, or Windows 11.** OS differences (file locking, process liveness, detached watcher spawning, state paths) are isolated in [scripts/oscompat.py](scripts/oscompat.py).
- **herdr 0.9.5+** with agent sessions running inside it (`HERDR_ENV=1`).
- **Claude Code** (auto mode recommended) — coordinators themselves can also run on non-Claude agents such as Antigravity (`agy`).
- **Python 3.10+**, `git`, and an authenticated `gh`. No third-party Python packages are required at runtime (`pytest` is optional for running the test suite; `python3 -m unittest discover -s tests -p "test_*.py"` also works).
- **Entry commands:** Issues name their entry command either via a label (`ce:work`, `ce:debug`, `ce:lfg`, `ce:brainstorm`, `ce:strategy`, `ce:plan`) or a `CE entry: /<command> <args>` line in the body. These map to [Compound Engineering](https://github.com/EveryInc/compound-engineering-plugin) commands. If you use different slash commands, adapt `parse_entry_command` in [scripts/start.py](scripts/start.py).

## Install

See the [Quickstart in README.md](README.md#quickstart-copy--use) for symlinking into `~/.claude/skills/herdr-coordinator` (and `~/.agents/skills/herdr-coordinator` if coordinating from Antigravity), configuring permissions, linking the optional Insight panel plugin, and registering the macOS LaunchAgent or Windows logon task.

## Before your first run (3 things to customize)

1. **Default worker model (`scripts/start.py`):** `AGENT_MODEL` defaults to `"claude-opus-5-6"`. Change it (plus the matching line in `SKILL.md`) if you want workers on another Claude model (e.g., `claude-sonnet-5-6`).
2. **Operator name & repo-specific checks (`SKILL.md`):** `SKILL.md` is published directly from the author's production workflow, so it addresses the human operator as `"Drew"` and includes `example-repo:` parentheticals for optional bundle-wide lint/E2E checks. You can swap `"Drew"` to your name in `SKILL.md` and replace or drop the `example-repo:` checks to match your own repo (leave the Python scripts untouched so the test suite stays green).
3. **Optional Wyrd bridge:** Leave `wyrd_lane` and `wyrd_employees` unset (the default) unless you use Wyrd Connect — the watcher and CLI skip Wyrd automatically when unconfigured.

## Configuration

Per-repository settings live in the repository's `registry.json` and are managed with:

```bash
hc="$HOME/.claude/skills/herdr-coordinator/scripts/herdr_coord.py"
python3 "$hc" config show
python3 "$hc" config set cap 4
python3 "$hc" config set no_ci_repos "$HOME/CodeProjects/my-docs-repo"
```

Key settings:
- `cap` (default `3`): max concurrent slot-holding workers across all lanes in a repository.
- `permission_mode` (default `auto`): Claude permission mode for spawned workers.
- `stall_after_seconds` (default `1200`): idle threshold before automatic nudge.
- `no_ci_repos`: semicolon-separated repo paths whose PRs settle as done without CI checks after a 10-minute grace period.
- `draft_guard_check`: check name that intentionally fails on draft PRs (e.g. `ci`), letting draft PRs settle cleanly once other checks pass.
- `fill_command`, `fill_pr_brake` (default `4`), `fill_lane_cap` (default `3`): optional ready-list command for an automated `fixer` lane (see [references/fixer-lane.md](references/fixer-lane.md)).

## Layout

| Path | Role |
|---|---|
| `SKILL.md` | Core coordinator operating rules (loaded into coordinator sessions) |
| `references/` | On-demand reference docs (`fixer-lane.md`, `recovery-and-sessions.md`, `legacy-retirement.md`) |
| `herdr-plugin.toml` | Herdr plugin manifest for the right-hand `Insight` decision panel |
| `scripts/herdr_coord.py` | CLI: `start`, `start-adhoc`, `adopt`, `forget`, `restart`, `fresh`, `fill`, `launch-watcher`, `watch-run`, `revive-watchers`, `follow`, `event`, `ack`, `status`, `nudge`, `relay`, `resume`, `handoff`, `message`, `decision`, `queue-add/resolve/list`, `lane`, `go`, `cleanup`, `gc`, `config` |
| `scripts/lanes.py` | Caller lane resolution from herdr tab/pane, session-owned tab bindings, skill-read version tracking |
| `scripts/repo_root.py` | Repository resolution (`git common-dir`) and per-repository state roots |
| `scripts/start.py` | Worktree creation (`git worktree add`), entry-command parsing, cap/queue, delivery and mode checks |
| `scripts/watch.py` | Detached single-instance watcher, heartbeat, event follower, hourly archival, in-place code reload on POSIX |
| `scripts/actions.py` | Recorded sends to workers: `nudge`, `relay`, `queued` relays, `resume`, `fresh`, `go` |
| `scripts/finish.py` | Done verification, automatic closeout, immediate verified merged worktree removal, and `mark-done` handoff |
| `scripts/transcript.py` | Transcript discovery by session id and state/form classification |
| `scripts/registry.py` | Locked v3 JSON registry, numbered event log, crash-safe `.jsonl.gz` event archival and `.json.gz` registry archival |
| `scripts/insight_panel.py` | Terminal UI pane listing lane decisions (`NEEDS YOU`) and running workers (`IN FLIGHT`) |
| `scripts/fill.py` | Ready-list consumer behind the open-PR brake for an optional `fixer` lane |
| `scripts/oscompat.py` | Cross-platform locking, process liveness, detached process spawning, and default state roots |
| `scripts/adapters.py` | Argument-list wrappers for `herdr`, `git`, and `gh` (no shell interpolation) |
| `schedule/` | macOS `LaunchAgent` plist (`com.user.herdr-revive.plist`) |
| `tests/` | Full test suite (`pytest -q` from this folder; uses isolated temp directories) |

## State

Each repository gets its own state root under `<state-base>/herdr-coordinator/repos/<slug>-<hash>/` (overridable via `HERDR_COORD_BASE` or `HERDR_COORD_HOME`), holding `registry.json`, `events.jsonl`, `events-archive/`, `registry-archive/`, `heartbeat.json`, `watcher.log`, and per-lane `follow-<lane>.json` heartbeats.

## Recovery

- **Watcher gone:** `herdr_coord.py status` reports it; `launch-watcher` starts a fresh one behind a hold until you run `go`.
- **Herdr restarted:** workers show `lost`; run `go`, then `resume <agent_name>` for each worker to bring back.
- **Uncertain delivery:** recorded as `delivery_unknown` and never resent blindly; read the pane first before resending or clearing.
