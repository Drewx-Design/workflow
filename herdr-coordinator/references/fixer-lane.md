# Fixer Lane Reference

This reference applies **only** when your lane is `fixer` (a tab named "fixer" in the example-repo workspace). Everywhere else, ignore it. The lane's rules for what it may start, what it never starts, the brake, and how its workers behave live in example-repo's `docs/runbooks/fixer-lane.md`; this file says what you, its coordinator, do.

**Standing permission.** A start made by `fill` is Drew's standing permission under `docs/runbooks/fixer-lane.md`. For fill starts only, this replaces "propose, then stop and wait for Drew's go". Never start anything else in this lane without his go, and never pick an entry command yourself.

The commands below are portable: on the Mac, run them with `python3 "$HOME/.claude/skills/herdr-coordinator/scripts/herdr_coord.py"` from a shell in the example-repo checkout, in place of `python $hc`.

## Start of every fixer session

Do these in order, before anything else in "Start of every session":

1. **Sync the skill.** If `git -C "$HOME/.claude/skills" remote` prints nothing, the skills repository has no remote yet: skip this step. Otherwise note `git -C "$HOME/.claude/skills" rev-parse HEAD`, then run `git -C "$HOME/.claude/skills" pull --ff-only`.
   - If the pull fails, tell Drew, and start neither `follow` nor `fill` until he has reconciled the checkout.
   - If `git -C "$HOME/.claude/skills" diff --name-only <old> HEAD -- herdr-coordinator/scripts/` lists anything, the running watcher still has the old code. On the Mac it restarts itself in place within two polls, keeping its pid and opening no hold. Wait about 30 seconds, then confirm that `watcher.log` in the state root `status` prints has a "restarted in place" line written after the pull: the restarted watcher writes it once it holds the lock. Until that line appears, start neither `follow` nor `fill`. If it does not appear within a minute (on Windows, with a watcher older than the in-place restart, or after an "in-place restart failed" line or `technical_problem`), tell Drew it needs a restart (he ends the watcher's process, then `launch-watcher` starts a fresh one), and start neither until that is done. Merged code that cannot start stops the watcher, which opens a `watcher_lost` hold (see "Holds").
2. **Move the sorter copy.** Read `python $hc config show`.
   - `dropbox_dir` set: this is the computer without the sorter. Run `python $hc dropbox pull`.
   - `dropbox_repo` set and `dropbox_dir` unset: this is the sorter computer. Run `python $hc dropbox push`.
   - Neither set: the drop box does not exist yet; skip this step.

   On `refused` or `failed`, tell Drew once this session, with the receipt's step and reason, and go on. A failed push still lets this computer fill (it reads its own sorter store); a failed pull leaves the last good copy, and with no copy at all `fill` returns `empty` and starts nothing. A push that failed after its upload tells Drew to run `dropbox push` again.
3. **Check the watcher.** Run `status`. If the watcher is stale or absent, run `launch-watcher`, then run `status` again until it shows `watcher: ok (pid N)`, up to 6 times over about a minute. If `launch-watcher` reports `launch_failed`, or `status` never shows `ok`, tell Drew and start neither `follow` nor `fill`. (A `follow` started before the watcher is ready opens a `watcher_lost` hold, and `fill` then does nothing.)
4. Start `follow` (Start of every session, step 2), then run `fill`.

## When to fill

Run `python $hc fill`:
- at the start of the session (above);
- after you have handled and acknowledged the events of each `follow --wake` exit, before starting `follow` again;
- after you answer each message from Drew in this tab.

There is no timer. A merged PR wakes nothing, which is why a word from Drew counts as a wake.

## Reading the fill receipt

`fill` prints one JSON object. Act on its `state`:

| State | What you do |
|---|---|
| `filled` | For each entry in `started`, record a trial row (below). Do not tell Drew about ordinary starts; `status` shows them. A `started` entry whose `state` is `start_failed` or `start_error` is handled like the `start_failed` event. Skipped issues (`skipped`, each with its reason) need nothing, except a reason starting `held:`, which usually means a hold opened during the fill (for example `watcher_lost` when `fill` had to launch the watcher): run `status`, and if it shows an open hold, handle it as `held`. |
| `braked` | The brake is on: 4 or more fixer PRs wait for Drew, or their count could not be read (`detail`). Tell Drew once per brake episode which PRs wait (`waiting`), and that saying anything in this tab after he merges or closes some starts the lane again. Say nothing on later `braked` receipts until a `fill` comes back with another state. |
| `full` | No free slot in the lane or the repository. Nothing to do. |
| `empty` | The ready list had nothing to start. If it carries `readyUnavailableReason`, tell Drew once this session (the sorter's results could not be read). |
| `held` | A hold is open; see "Holds". |
| `refused`, `failed` | Tell Drew the `detail`, once. Do not retry until the next wake or message. |

A fixer worker's branch is `issue/<n>-fixer`. When it opens its draft PR, the watcher settles it as `done` and frees its slot; report that PR to Drew as ready for him, as for any `done`. Its PR still counts toward the brake until Drew merges or closes it.

## The trial log and the weekly tally

The first 10 fill starts, or the first 14 days, are a trial. Keep its log at `docs/audits/fixer-lane/<date>-trial.md` in example-repo, `<date>` being the trial's first day. Edit it in a worktree of your own (`example-repo-wt-fixer-trial` on branch `docs/fixer-lane-trial`, created from `origin/main` once), never in the primary checkout or a worker's tree.
- **For each fill start,** append a row: date, computer (sorter or Mac), issue, entry, Horizon, and the two shape flags from the receipt (`acceptanceCriteria`, `verifyLine`).
- **Weekly, or when Drew asks,** fill the tally from `status`, your lane's events, and GitHub: issues started, PRs merged, and issues closed; questions to Drew per issue, counting both `question` events and questions carried in an `ended_without_proof` final message; reverts on `main` that name a merged fixer PR; PRs waiting. Then offer Drew the docs PR that carries the log and lifts standing calls from fixer PRs' "Decisions and open uncertainty" sections into `docs/decisions/standing-decisions.md`.

## Switching computers

When Drew says he is switching computers:
1. Stop running `fill` in this session.
2. On the sorter computer, run `dropbox push` once more and report its result.
3. Report which example-repo workers, in any lane, still hold a slot or are queued (from `status`), and which are waiting on a question, so Drew can answer or stop them.
4. Keep following worker events until `status` shows none in a slot-holding state or queued. Then tell Drew the other computer may open its fixer tab and this one may be turned off.

You never check the other computer; the one-computer-at-a-time rule is Drew's.
