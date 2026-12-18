# Recovery, Ad-hoc Sessions, Worktrees, and Settings

Read this reference when recovering after a reboot/herdr restart, opening or adopting non-issue sessions, inspecting worktree lifecycle details, or changing per-repository settings.

## After a reboot or herdr restart

Work through these steps in order. Each step that needs Drew's word says so.

1. Run `python $hc status`.
   - If the watcher is stale or absent, run `python $hc launch-watcher` and tell Drew in one line.
   - If a hold is open, tell Drew, and run `go` only on his word (see "Holds" in `SKILL.md`).
2. Read the `this lane:` line.
   - **Your lane and tab are shown:** you are bound. A herdr restart keeps tab, pane and session ids (observed 2026-10-21), and a Claude restart in the same tab takes over the tab's lane on the first command. If your `lane:` line has no `contact=`, or shows `contact_stale=`, record it with `lane contact` (see "Start of every session"). Go to step 3.
   - **`unresolved (Orphaned lanes: <lane>: ...)`:** that lane has no live owner but still has work. This happens after the 2026-10-21 upgrade (which created no tab bindings), or when its old session is gone.
     - If you are the coordinator who continues that lane, run `python $hc lane bind <lane>`. Ask Drew first if it is not clearly yours.
     - Otherwise wait until its coordinator claims it, then run `status` again; your own tab then binds its own lane.
3. Settle `lost` workers in your lane, each only on Drew's word:
   - bring one back with `python $hc resume <agent_name>`;
   - record a finished one whose PR merged with `python $hc cleanup --merged-pr <agent_name> <PR>`;
   - drop one with `python $hc cleanup --abandon <agent_name or issue number>`.

   Until it is `cleaned`, a lost worker counts as pending work and keeps an ownerless lane blocking other tabs. If cleanup refuses (for example, the agent is busy), report the reason to Drew.
4. A worker whose Claude session restarted loses any open form; the question is gone from its screen.
   - **Running worker:** the watcher reports its new state; tell Drew.
   - **`start_failed` worker with its session open:** it has no state token, so nothing can be relayed to it, and `restart` refuses because its entry already arrived. Tell Drew he can answer in that pane himself, or on his word close it with `cleanup --abandon <agent_name or issue number>` and start the issue again later. Never type into the pane yourself.
5. Start `follow` last (Start of every session, step 2), once your lane is bound and `status` shows it.

## Sessions without an issue

To open a session without an issue, run `python $hc start-adhoc "<label>" [--branch <name>] [--base <ref>]`. The label is a 2-4 word title only (at most 40 characters); the tool adds the tag and letter, so never put a C-number or letter in it (Drew, 2026-12-05); it refuses a label that starts with a C-number or runs past 40 characters. It enforces the repository's shared worker cap, creates a worktree beside the repository (`<repo>-wt-<tag>-<label>`, branch `<tag>/<label>` from `--base` or `origin/main` after a fast fetch), opens it as a **tab in your own workspace**, starts Claude there and adopts it, in one step. If Claude does not start, it closes the tab, keeps the worktree, and its error carries what the screen showed; handle a folder-trust reason as under `start_failed`. It sends no prompt: give the session its task with `herdr agent prompt <agent_name> "<task>"`. Do not open sessions with `herdr worktree create` or `herdr worktree open`, and never pass `--workspace <your workspace>` to them: herdr groups every worktree workspace under its repository, not under a coordinator, and pointing one at your workspace binds your workspace to that repository so every lane's worktrees of it appear under you. herdr has no command to undo that binding.

A Claude session that `start` or `start-adhoc` did not open, such as one started by hand, is invisible to the watcher until you adopt it. Adopt every such session your lane started, and any Drew asks you to follow:

- `python $hc adopt <agent_name or pane_id> [--label "short title"] [--cross-repo]` registers it to your lane. It sends the session nothing, and it works before the session's first prompt (the watcher picks up the transcript once Claude writes it). It refuses:
  - a session outside this repository and its worktrees, unless you pass `--cross-repo`, which records the session with its own repository (use it only for work Drew asked your lane to follow);
  - your own pane, or another lane's coordinator;
  - an unnamed session; it names the `herdr agent rename` to run first;
  - one already tracked, including by another repository's registry (each repository keeps its own). That refusal prints the two ways on: `adopt <pane> --repo <that repository>` to keep tracking it there, or `forget <name> --repo <that repository>` from that lane, then adopt it here.
- If a session you adopted was resumed in another pane (`claude --resume <session id>` after its old pane closed), run `adopt <new pane_id>`: it moves the existing worker to the new pane and gives that agent the worker's name. It refuses while the old agent is still live, while cleanup is closing the worker, when the new pane is a coordinator's or another worker's, when the session now works in a different worktree, or when another lane tracks the session.
- From then on, `follow` reports its settled turns like a worker's: question, ended_without_proof (an adopted session has no done proof), waiting_background. That includes turns Drew typed in its pane, marked `typed_turn`. Read those for his answer before asking him anything that session raised. A message you send it with SendMessage also reopens it to running, without `typed_turn`.
- The watcher never nudges or resumes it. `relay` still works. Active (`running`/`in_tool`/`question`/`waiting_background`) ad-hoc sessions count toward the shared worker cap; settled (`idle`) ones do not. `status` lists it as `adhoc`, with the state `idle` between turns.
- Closeout closes it once it is finished (see `cleanup --closeout`). **Standing ad-hoc cleanup permission (Drew, 2026-12-17):** coordinators may run `python $hc cleanup --abandon <agent_name>` on an idle ad-hoc worker without asking Drew once its work is provably done (read-only/QA/research delivered, or commits already merged/folded) and its worktree has no uncommitted or unpushed work to keep; otherwise only Drew's word closes it.
  - This ends its idle session: cleanup closes the session's workspace only when herdr reports it as the session's own worktree workspace, and otherwise closes just its pane, so your workspace and tab stay. It then marks the worktree done. The nightly sweep later saves any uncommitted or unmerged work to a `salvage/` branch, then removes the tree; the worker's own branch is kept.
  - `--merged-pr` refuses an adopted session, and a bare `cleanup` never touches one.
- To stop tracking a session that should not be tracked here (a duplicate registration, or one adopted by mistake) while it keeps running, use `python $hc forget <agent_name>`, never `cleanup --abandon`: forget marks the worker cleaned and closes, renames, or marks nothing. Cleanup would end the session.

## Sessions Drew started himself

Prefer adopting these (above). What follows applies to one you have not adopted. `start` needs a GitHub issue and creates its branch from the repository's current HEAD with plain git. Drew may also open a session himself in a herdr tab. That session is not in the registry: it raises no events, `status` does not list it, and `relay`, `nudge` and `resume` cannot reach it. Coordinate it this way:

- Find it with ListAgents (it shows as `<repo>-NN [ref] · interactive`). Read its progress from its transcript, the newest `.jsonl` in `~/.claude/projects/<project slug>/` other than your own session's, rather than by messaging it.
- When it ends a turn on a question or an open form, classify it under "Answering workers". You cannot relay to it, so do not type into its pane: tell Drew the question word for word, that it waits in that tab, and your recommendation (for a non-product question, the answer you would give). He answers in its pane.
- SendMessage reaches it, but a message waits unread behind an open form, and it is not a recorded action. Use it only for information the session lacks (for example a framework change merged after it started), never for an answer to its question, and never while a form is open.
- Check on it when Drew asks, or when you would otherwise report status. No watcher follows it.

## Worktree lifecycle

Starting issue N runs `git worktree add -b issue/<N> <repo>-wt-issue-<N>`, then Herdr opens that exact path with its existing label and no-focus behavior. The registry keeps the path, branch, session, workspace, tab and pane identities. Launch, resume, relay, handoff and watcher reconciliation do not use the retired storage manager; older registry storage bindings are ignored and dropped.

Cleanup records the worker finished (the `cleaned` state and `worker_cleaned` event) and closes its pane or workspace. When the worker's PR is merged (into `main` or a lane bundle branch), its worktree is clean and matches the merged HEAD (or is an ancestor of `origin/main`), no live Herdr pane sits inside it, and it has no nested repo or foreign symlinks, cleanup clears root `node_modules`/`.next` safely (never following symlinks) and runs `git worktree remove` immediately while keeping the branch. For dirty, unpushed, or `--abandon` worktrees, cleanup safely drops ignored root `node_modules`/`.next` caches and marks the tree done with `mark-done.mjs` so the nightly `worktree-sweep` salvages and removes it once quiet for `doneQuietHours` (default 2 hours; unmarked trees still wait 72 hours / 14 days). Run `python $hc gc [--apply]` to prune missing registrations, remove >24h orphan `.push.log` files, and inspect nightly sweep health; `status` also prints a `sweep:` warning if the latest sweep report is stale (>36h) or had run-level failures. Starting a worker records its worktree's owner (herdr, `issue #N`) for the sweep's morning report.

A start interrupted after recording an agent name reuses that agent only when its workspace, pane and checkout identity can be confirmed. A failed Git command or an unverified launch is reported for explicit recovery; the coordinator does not delete an existing branch or tree to retry.

## Settings

Settings are per repository and shared by every lane in it: `cap` (default 3 running workers in this repository, across all lanes), `permission_mode` (default `auto`), `stall_after_seconds` (default 1200), and `no_ci_repos` (normally this repository's own absolute path, when its PRs count as done without checks after a ten-minute grace period; separate several paths with `;`). Change one only when Drew asks:

```powershell
python $hc config show
python $hc config set cap 4
python $hc config set no_ci_repos C:\Users\example-user\CodeProjects\norm
```

Further per-repository settings:
- `draft_guard_check`: the name of a check that always fails on a draft PR (example-repo: `ci`). A worker whose latest open PR is a draft settles as `done` once the PR is ten minutes old, no other check is failing, cancelled or pending, and this guard is not pending. Without the setting, any failing check on a draft still settles as `ended_without_proof`.
- Fixer lane only (see `references/fixer-lane.md`): `fill_command` (a JSON argv list holding `{limit}` and `{exclude}`, run in the primary checkout), `fill_pr_brake` (default 4), `fill_lane_cap` (default 3), `dropbox_repo` (`OWNER/REPO` of the private drop box) and `dropbox_dir` (an absolute path; set only on the computer without the sorter).
- Wyrd bridge (optional per-repo): `wyrd_lane` (default triage lane receiving new `wyrd_message` and `wyrd_card` events; empty string disables polling), `wyrd_employees` (allowlisted employee slugs, e.g. `teammate-a,teammate-b`), and `wyrd_poll_seconds` (default `60`, minimum `10`).

norm has no CI. If norm's coordinator reports a PR as overdue for checks, ask Drew whether to declare norm no-CI with the last command, run from norm.

Never run `herdr update` while workers are running: on Windows it restarts herdr and stops every session.

## Herdr research-session layout preference (moved from the Codex global instructions, 2026-12-14)

Drew confirmed on 2026-10-30: for parallel research in Herdr, create one named nested session under the existing project, then put the category worker tabs inside that session. Example: Norm > AI Design research > Maeda / Websites / Product videos. Keep the coordinator's current session uncluttered; do not create separate top-level spaces per category or add all category tabs to the current session. Use the herdr-coordinator skill, while disclosing any installed Codex support limitations. In the observed Herdr version, `herdr worktree create` produced the linked workspace grouped under the parent repository; `pane move --new-tab --workspace <returned-id> --label <category> --no-focus` moved existing sessions into it without restarting workers. Verify the linked repository and tab placement from command receipts. Use fresh returned IDs rather than reusing this session's IDs. This preference does not authorize unrelated cleanup or coordinator changes.
