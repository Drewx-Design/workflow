# Herdr coordinator

A Claude Code skill that runs parallel Claude Code workers in [herdr](https://herdr.dev), one per GitHub issue. I use it to keep track of workers without repeatedly inspecting each terminal and to bring their questions back to me.

One Claude session acts as coordinator. Given `start #12 #15 #18`, it opens a workspace, branch, and sibling worktree for each issue, starts workers in auto mode, and hands them their entry commands. A detached watcher follows progress and reports questions, finished PRs, stalls, and quota waits. Multiple coordinators can share a repository through separate, session-owned lanes.

The November 11 update also lets a coordinator adopt a session started by hand. Adoption registers the session for supervision without sending it a new prompt. Its questions and completed turns then appear alongside the coordinator's other workers. See [adoption and session handling](SKILL.md).

The watcher acknowledges routine bookkeeping silently and wakes the coordinator when something needs attention. Events from another coordinator's lane do not trigger the same wake. Turns I typed directly in a worker's pane are identified so the coordinator can avoid repeating an answer I have already seen. This keeps supervision useful as the number of sessions grows.

## Worked example

Constructed illustration of the delivery tests, not a live worker conversation.

1. A worker asks whether an export should include archived items. The coordinator surfaces the question and its current state token.
2. I answer “Only active items.” The relay checks that the answer still belongs to that worker, lane, and question.
3. The send is recorded, but delivery cannot be confirmed. The action becomes `delivery_unknown`; it is not automatically sent again.
4. If a later transcript confirms delivery, the existing action is reconciled. Otherwise it remains uncertain and blocks further sends until resolved.

This avoids treating “I did not receive a confirmation” as “the worker did not receive the answer.” See [worker actions](scripts/actions.py) and the tests `test_uncertain_text_step_stays_unknown_and_blocks_later_sends` and `test_relay_confirms_a_delivered_unknown_action_instead_of_refusing` in [test_actions.py](tests/test_actions.py).

## Why it is built this way

- **Read producer evidence, not just screen status.** A pane can look idle while a worker is quota-limited, and completion status can change when viewed. Transcripts carry the authoritative session evidence, with captured form/screen handling where a pending question is absent from the transcript. See [transcript handling](scripts/transcript.py) and [producer observations](tests/fixtures/README.md).
- **Bind answers to the question they answer.** A relay carries a state token. Unsupported forms are refused and open holds stop sends. This makes the boundary mechanical rather than relying only on an instruction to the coordinating model. See [actions](scripts/actions.py) and [lane ownership](scripts/lanes.py).
- **Record uncertainty and restore supervision.** Sends are recorded before delivery; uncertain sends are not blindly retried. `start`, `restart`, and `go` bring up a missing watcher first. A `watcher_lost` hold remains until the operator acknowledges it. See [start](scripts/start.py) and [watcher](scripts/watch.py).

## What I keep manual

In the published snapshot, the coordinator does not perform the worker's task, answer product questions for me, or merge PRs. I supply decisions and authorize continuation after holds. On request, it can close eligible finished worker sessions; it retains their worktrees for the separate [cleanup sweep](../worktree-cleanup/CURRENT.md). The newer version's automatic closeout is described below.

## Implementation evidence

The [fixture notes](tests/fixtures/README.md) document real producer behavior that shaped the implementation, including question forms appearing differently across Claude Code versions. Tests combine sanitized captures with constructed scenarios. Producer-format changes require corresponding integration maintenance.

## Newer development workflow

As of December 17, my private development version includes a standing fixer lane, a decision panel with a decision queue, queued comments, stage-boundary session rotation, bundle-branch stacking, and automatic closeout with immediate merged worktree cleanup. The source in this folder remains the November 11 snapshot; the additions below are not included in it.

**From ranked issue to draft PR.** The fixer lane reads the sorter's ready list and starts up to three workers within the repository's shared capacity. Each start rechecks the live issue and excludes work already claimed or linked to an open PR. Workers use the normal implementation or debugging workflow, add missing acceptance criteria before building, and finish with draft PRs and tests. They ask before building UI. I decide product questions and review and merge the result.

The lane stops starting work when four fixer PRs are waiting, or when it cannot read their state. Workers already running can finish, so four is a start threshold rather than a hard cap on waiting PRs. It fills on session start and coordinator events, without a polling timer. When switching computers, the old computer's workers must finish or stop before the new one starts selecting work.

**A recommendation with the question.** Each coordinator has a short brief describing the lane's outcomes, deferred work, and decisions that need me. It can settle routine technical questions within that scope. For a decision that needs me, it supplies a recommendation and reason in the worker's session. A read-only panel groups pending decisions across repositories owned by that coordinator, including a decision-queue view, and lets me jump to the relevant session.

**Stage-boundary handoffs and fresh session rotation.** A stage-context hook prompts workers to write a structured handoff note at stage boundaries. When a worker finishes a stage or context grows large, the coordinator's `fresh` command rotates it to a new session from that handoff note instead of letting an aging transcript degrade.

**Stacking, multi-lane dispatch, and pre-merge checks.** Lanes now support non-Claude coordinators and cross-lane messages. A single head dispatch lane owns stacking reviewed child PRs onto bundle branches and requesting final default-branch merges, while sub-lanes hand verified PRs to it instead of merging directly. Bundle-wide checks, stand-in user journeys, and cost-guarded exploratory checks run on the bundle tip before merge; final merges into the default branch stay with me.

**Comments can wait for the worker.** If I send a comment while a worker is busy, the coordinator records it as queued. At the next eligible turn boundary, queued comments are combined into one prompt through the normal delivery path. For example, “Keep the existing export format” and then “Add a test for empty exports” can reach the worker together. Queueing does not count as confirmed delivery. Matching conversation evidence confirms receipt, and comments already typed by hand are removed from the queue instead of sent again.

**Names and status follow the session.** Worker labels such as C2-A appear in session names and tabs, and coordinators take their tab's name. Before escalating a decision, the coordinator reads the worker's current screen. Newer checks recognize open forms that are not yet in the transcript and turns started by background work. A follow-up note expires when the worker changes state, so an old request does not keep appearing as a current decision.

**Finished sessions close and clean up merged worktrees.** Automatic closeout covers ad-hoc sessions as well as issue workers. An eligible ad-hoc session can close after its branch's PR merges, or after 72 settled hours when there is no open PR. Pending decisions, queued comments, follow-up work, and other hold conditions keep it open; busy sessions are never closed this way. The threshold followed a recorded audit of 589 resumptions of settled ad-hoc sessions, whose longest interval was 49 hours. On December 17, closeout was extended to remove verified clean, merged worker worktrees immediately (retaining their branches), paired with a `gc` command for pruning stale registrations and a `status` warning when the separate [cleanup sweep](../worktree-cleanup/CURRENT.md) report is stale or failing. Dirty or abandoned worktrees still go through the sweep's salvage path.

**Long sessions notice updates.** The coordinator reports when its skill instructions change. On POSIX, the newer watcher can reload changed code while retaining its process ID and lock. A watcher from before that change needs an initial restart to gain this behavior. These mechanisms keep an old session from silently using an outdated workflow for days.

These changes describe implemented behavior in an evolving personal tool, grounded in private configuration revision `a5ee88b` (December 17, 2026); the coordinator test suite runs locally (1,241 tests passing on macOS, 9 Windows-only skipped). No updated delivery-reliability or completed-work measurement is published here.

## Explore or adapt

This snapshot was built and run on Windows 11; my current workflow spans Windows and macOS. Borrow the coordination patterns and adapt the tool and workflow assumptions. Start with explicit ownership, a distinction between queued and delivered messages, and a rule for when a session may close. [Requirements, installation, tests, state locations, and recovery](ADAPTING.md) for the published snapshot are in the adaptation guide.
