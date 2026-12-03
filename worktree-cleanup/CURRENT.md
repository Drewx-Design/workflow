# How I handle worktree cleanup now

[Earlier implementation](README.md) · [Workflow method](../compound-engineering/README.md)

As reviewed on December 3, the replacement sweep has a shared Windows/macOS implementation, with operating-system differences collected in one module. It discovers repositories under configured roots and examines their registered worktrees. Agents mark finished work; the sweep owns removal. This keeps each worker from having to manage its own cleanup process.

The shared configuration repository contains both a Windows Task Scheduler installer and a macOS LaunchAgent configuration, each set for 03:30. Registering the Windows task does not run it; the Mac schedule does not run at login. The shared installation is now in use; the [migration note](../compound-engineering/README.md#moving-the-workflow-across-operating-systems) records the evidence for each computer. After the switch, the sweep was updated to skip the installer's linked project-memory folders when scanning transcript activity. Other unexpected links still stop the scan. This public folder keeps design notes; the implementations remain private.

## Completion and recovery

A session can record who created a worktree and what it was for. When the work is finished, it can add a done mark tied to the tree's state. The sweep also considers work whose newest file and HEAD commit are both at least 14 days old, subject to its activity and preservation checks.

Merged, clean, inactive worktrees can be removed while their branches remain. Eligible unfinished work takes a recovery path first: tracked and untracked work is committed to a local `salvage/` branch, including otherwise unreachable commits recorded in Git's reflog. Ignored files that are not rebuildable caches are moved into a recovery folder. The report records where the work went. Recovery branches and saved files are not automatically deleted.

To restore that work, create a checkout from the recorded recovery branch and copy back any saved files. This gives preservation a concrete endpoint: a branch and files the operator can inspect and restore.

## Where the sweep stops

Activity, open PRs, locks, incoming links, protected paths, or uncertain state can keep a worktree in place. An eligible retained tree may still have rebuildable caches cleared. Before acting, the sweep checks current Git, process, link, and job evidence again. Transcript activity is refreshed periodically, so that signal has a freshness limit.

Morning reports distinguish removals, cache clearing, preserved work, and holds. I use those reports to inspect exceptions. The sweep is still under development; this page describes its design and current local implementation, without claiming sustained unattended reliability or measured time savings.

## Keeping the session history

A separate transcript archive preserves the conversations behind the work. It uses encrypted restic snapshots in Backblaze B2, with an explicit list of transcript stores for Claude Code, Codex, AGY, and Kimi. It keeps snapshots when local files disappear and does not prune them. Credential files beside those stores are outside the include list; transcript contents remain private.

Both machines have a 02:30 schedule configuration. A status file records successful backups, and session start reports a last success more than 48 hours old. The Windows status inspected on December 3 reported a successful backup that morning. A November 29 change also records a successful restore check against an actual Windows snapshot.

That restore check recovers one recent Claude transcript and verifies that the saved bytes match the start of the live, append-only file. It checks a concrete recovery path; it does not establish that every store or every snapshot can be restored. For your own setup, choose the history you need to retain, keep snapshots separately from live files, and verify recovery with a file you can compare.

## Borrowing the approach

The useful pieces to adapt are explicit ownership, a completion signal, one place responsible for removal, and a documented recovery path. This folder keeps design notes only; the source of both the earlier implementation and the replacement sweep is private. The October usage counts belong to the earlier version.
