# How I handle worktree cleanup now

[Earlier implementation](README.md) · [Workflow method](../compound-engineering/README.md)

As reviewed on December 17, worktree cleanup uses two coordinated paths with a shared Windows/macOS implementation (operating-system differences collected in one module). When a worker's branch is cleanly merged and verified safe, the coordinator removes its worktree immediately on closeout while keeping the branch. The scheduled sweep handles everything else: done-marked trees, abandoned or dirty trees, and idle trees across configured roots. This split replaced relying on the nightly sweep alone after edge cases caused silent multi-week worktree accumulation.

The shared configuration repository contains both a Windows Task Scheduler installer and a macOS LaunchAgent configuration, each set for 03:30. Registering the Windows task does not run it; the Mac schedule does not run at login. The shared installation is now in use; the [migration note](../compound-engineering/README.md#moving-the-workflow-across-operating-systems) records the evidence for each computer. After the switch, the sweep was updated to skip the installer's linked project-memory folders when scanning transcript activity. Other unexpected links still stop the scan. This public folder keeps design notes; the implementations remain private.

## Completion and recovery

A session can record who created a worktree and what it was for. On closeout of a clean, merged worker worktree (verified to have no live pane, no nested repository, and no foreign symlinks), the coordinator clears rebuildable caches safely without following links and runs non-force `git worktree remove` immediately, keeping the branch. For abandoned or dirty worktrees, closeout clears untracked rebuildable caches while leaving all code intact and adding a done mark tied to the tree's state for the sweep.

The scheduled sweep removes eligible done-marked trees once they have been quiet for 2 hours (replacing an earlier 72-hour wait), and considers unmarked work whose newest file and HEAD commit are both at least 14 days old. It recognizes PRs merged into lane bundle branches as well as the default branch, and runs with `--prune` on apply to clear stale worktree registrations. Eligible unfinished work takes a recovery path first: tracked and untracked work is committed to a local `salvage/` branch, including otherwise unreachable commits recorded in Git's reflog. Ignored files that are not rebuildable caches are moved into a recovery folder. The report records where the work went. Recovery branches and saved files are not automatically deleted.

To restore that work, create a checkout from the recorded recovery branch and copy back any saved files. This gives preservation a concrete endpoint: a branch and files the operator can inspect and restore.

## Where the sweep stops

Activity, open PRs, locks, incoming links, protected paths, or uncertain state can keep a worktree in place. An eligible retained tree may still have rebuildable caches cleared. Before acting, the sweep checks current Git, process, link, and job evidence again. Transcript activity is refreshed periodically, so that signal has a freshness limit.

December 17 hardening made discovery fault-isolated: broken or missing child `.git` entries warn instead of holding every sibling repository hostage (missing configured roots still fail closed), truncated JSONL lines in transcripts are skipped rather than aborting scans, and dead cache-symlink chains are resolved topologically so two dead worktrees cannot block each other as link targets. Morning reports distinguish removals, cache clearing, preserved work, and holds, and the coordinator's `status` command warns if the latest sweep report is more than 36 hours old or recorded run-level failures. The sweep is still under development; this page describes its design and current local implementation (226 tests passing on macOS, 6 Windows-only skipped, at private revision `a5ee88b`), without claiming sustained unattended reliability or measured time savings.

## Keeping the session history

A separate transcript archive preserves the conversations behind the work. It uses encrypted restic snapshots in Backblaze B2, with an explicit list of transcript stores for Claude Code, Codex, AGY, and Kimi. It keeps snapshots when local files disappear and does not prune them. Credential files beside those stores are outside the include list; transcript contents remain private.

Both machines have a 02:30 schedule configuration. A status file records successful backups, and session start reports a last success more than 48 hours old. The Windows status inspected on December 3 reported a successful backup that morning. A November 29 change also records a successful restore check against an actual Windows snapshot.

That restore check recovers one recent Claude transcript and verifies that the saved bytes match the start of the live, append-only file. It checks a concrete recovery path; it does not establish that every store or every snapshot can be restored. For your own setup, choose the history you need to retain, keep snapshots separately from live files, and verify recovery with a file you can compare.

## Borrowing the approach

The useful pieces to adapt are explicit ownership, immediate deterministic removal for verified clean merged trees, a salvage-first sweep with fault isolation for everything else, and a documented recovery path. This folder keeps design notes only; the source of both the earlier implementation and the current sweep is private. The October usage counts belong to the earlier version.
