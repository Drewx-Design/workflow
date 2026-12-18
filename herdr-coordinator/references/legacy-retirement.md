# Legacy Shared Coordinator State Retirement

Read this only when a command refuses with `"Legacy coordinator state exists; run retire-legacy"` (the machine still holds the pre-2026-10-07 shared state). Tell Drew, and act on it only when he says so:

- `python $hc retire-legacy` archives that state once it is drained. On `{"state": "refused", "blockers": [...]}`, report every blocker's `kind` and the workers, issues, or event numbers it names, and change nothing yourself. Blockers clear like this, each only on Drew's word: unacknowledged events by handling them and `ack --legacy`; owed cleanup by `cleanup --legacy`; a lost worker by `resume --legacy <agent name>`, or by retiring it with `retire-legacy --abandon <agent name>`; a running legacy watcher, an interrupted commit, malformed state, or a `changed_legacy_file` (an original that no longer matches its archived copy) go to Drew to resolve.
- `--legacy` runs `status`, `follow`, `ack`, `cleanup`, `resume`, or `go` against the old shared state; `start` never runs there. Legacy state is the `main` lane only, so `handoff` and `lane bind` refuse it.
- On `{"state": "retired", ...}`, give Drew each entry of the `abandoned` list with its `worktree_path` to remove by hand. If a retirement was interrupted, running it again finishes it and prints the same receipt. `nothing_to_retire` means there is nothing left to do.
