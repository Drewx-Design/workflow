# How I use Compound Engineering

[Back to the tools](../README.md) · **[Setup Guide: Neon + Claude Code](SETUP.md)** · **[Starter Instructions](starter-instructions.md)**

I use Compound Engineering to move from a product question to a reviewed change. My adaptations divide responsibilities between models, keep implementation within the agreed scope, and carry useful lessons into the next task. I define the product goals and make the decisions that need my judgment.

Want to install and run the full loop yourself with **Gemini 4 Neon + Claude Code** (from `/ce:brainstorm` through `/ce:plan`, `/ce:work`, `/ce:code-review`, `/ce:compound`, `/ce:commit-push-pr`, `/ce:handoff`, and `/ce:retro`)? Start with **[SETUP.md](SETUP.md)** and **[starter-instructions.md](starter-instructions.md)**.

The underlying method and plugin come from [Compound Engineering, maintained by Kieran Klaassen and Trevin Chow](https://every.to/guides/compound-engineering). This page describes my own multi-model setup as reviewed on **December 22, 2026**. The [Herdr coordinator](../herdr-coordinator/README.md), [Worktree cleanup](../worktree-cleanup/README.md), [Neon review skill](../neon/README.md), and [Claude Code guard hooks](../hooks/README.md) folders in this repository include their current cross-platform source and tests; intake and the sorter remain design notes.

## From question to working product

**Frame the problem → ground the plan → implement → verify and review → inspect the product → retain useful lessons**

For substantial changes, I settle the intended outcome, constraints, and acceptance examples before implementation. Repository research checks whether the proposed files, interfaces, and sequencing match the code that exists. A reviewer can challenge the premise before the solution is fixed.

Workers receive a bounded deliverable and reading list, and work in isolated checkouts. The host coordinates the units and checks the result. Small changes take a shorter path; a wording fix does not need the review process for a database migration.

## Who handles which decisions

These are my configured roles, rather than a general ranking of models:

| Responsibility | Current assignment | What I ask it to establish |
| --- | --- | --- |
| Brainstorming, substantial plans, orchestration, and synthesis | Claude | Does the proposed work serve the product goal? |
| Repository research, implementation, debugging, and routine code review | Codex | Does the approach fit the actual code, and does the change work? |
| Consequential architecture and readiness checks | Codex Sol; Astra for the cases below | Is there a material implementation or release problem? |
| Unresolved design and interaction choices | Claude Fable 5.2 | Which alternative best serves the user, and what evidence could reverse that choice? |
| High-risk independent review, premise challenge & coordinator lanes (Herdr coordination via `agy`, final review of irreversible-set code, frozen plans, debug escalations, weekly rule-contradiction sweep) | Gemini 4 Neon | Supervise lanes end-to-end; surface cited defects, architectural blockers, missed root causes, or instruction contradictions |
| Bulk sweeps and history mining *(retired from standing review and premise seats Dec 18, 2026; sunsets Feb 2027)* | GLM-5.4 | Advisory only; no standing review gate |

I select Codex by tier. A helper resolves the newest listed model in that tier, and the job runner records the concrete requested ID for each dispatch. The helper caches the catalog for a day and reports when it falls back to an older catalog or a pinned model. Routine workers request Sol at `high`; senior plan and code judgments usually request Sol at `xhigh`.

The November 20 routine-model decision followed a [replay of five past implementation tasks](../results/2026-11-24-worker-selection.md). That comparison applies to the versions tested. Automatically selecting a newer version does not establish that it performs better. Dispatch records distinguish requested settings from any model identity the service can verify.

If Claude is unavailable, Codex Sol at `xhigh` can fill its planning and synthesis roles, with the substitution recorded and a separate cross-family review for substantial plans. A second model from the same family is still same-family review.

### Matching review cost to the decision

On November 27, I narrowed Astra's role after reviewing its usage cost. It remains available for plan or code reviews involving irreversible consequences, debugging after three falsified Sol hypotheses, or a task where I explicitly request it. It normally runs at `high`; `xhigh` requires my instruction. Other senior reviews use Sol with the separate GLM role retained.

The detached-job runner requires a reason for an Astra start and checks a six-start allowance per local day. Going beyond that allowance requires a recorded override from me; resumed Astra jobs also count as new starts. On December 11, I renewed that hold for one week after a new Astra release changed token consumption, with the daily allowance due for recalibration from job records on December 18.

On December 6, the [blind comparison of Gemini 4 Neon and GLM](../results/2026-12-03-reviewer-trial.md) settled the reviewer question. Neon earned a standing seat for high-risk independent review: final review of irreversible-set code before Ready, frozen Durable plans, debug escalations after two falsified hypotheses, and a weekly contradiction sweep of the global instructions. Because Neon fails roughly one in eight calls, an empty or failed response counts as a failed review, never a clean one: retry once, and record any failed pass rather than treating silence as approval. Once the trial answered its question, I retired the trial machinery (about 3,000 lines of replay, claim-checking, and scoring scripts). On December 18, I retired GLM-5.4 from standing review and premise seats (sunsetting February 2027), reserving remaining quota for bulk sweeps, history mining, or explicit requests.

### Keeping or retiring a reviewer based on what it catches

On November 12, I made Kimi scope review a standing advisory role after an initial five-PR checkpoint where the reviewing host verified findings missed by the other reviewers on four of the five PRs. One example was a Download button that disappeared when a check failed, although the agreed interface required it to remain visible and disabled. The change was corrected after the finding was checked against the plan and source.

On December 14, I retired Kimi from the workflow (no scope audit, no review seat) after repeated monthly-limit interruptions and reassessing whether the extra advisory seat earned its keep alongside the rest of the review setup. The [November 13 evaluation note](../results/2026-11-13-kimi.md) remains as the historical record of the initial checkpoint.

## Rules that shape the work

**Choose the smallest adequate solution — and require proof for refactors or perf fixes.** Before dividing a substantial change into implementation units, I ask what it must handle, what can stay with a person, and when it should stop. A new retry, queue, fallback, or safeguard needs a requirement from me or the task, or a concrete failure case. Narrowing the scope or leaving an uncertain case for inspection can be the better response. Reviewers distinguish observed problems from hypothetical ones; tests and verification still apply. Because agents make cleanups cheap to start but expensive to verify, a cleanup/refactor must name the specific next feature or bug it unlocks — otherwise leave the code alone. A performance optimization must cite two measured numbers first: traffic/frequency on that path, and the measured slowest step.

**Give each rule one home.** A correction belongs where the next relevant task will encounter it: a shared instruction, a repository rule, a skill, or a cheap executable check. I edit or remove the existing wording before adding another rule. On December 14, I moved skill-specific rules out of the global instructions into their skills. An automated ledger script verifies rule references and distinguishes rules enforced by checks from guidance that depends on the model following it, paired with a weekly Neon contradiction sweep across the global instruction files. New workflow machinery must replace or combine something, or explain why nothing can be retired.

**Settle disagreements with evidence — and try to disprove hard root causes.** Product alignment, implementation readiness, and architectural risk receive separate verdicts. Reviewers see the same frozen plan without each other's conclusions. A source-level finding needs a response grounded in code, tests, traces, or the agreed behavior; agreement between models does not settle it. Before accepting a P0/production or multi-file bug's root cause, the workflow requires a falsifying test plus two independent evidence sources, or a fresh-context refuter pass (Neon `debug`) tasked solely with disproving the leading hypothesis; without that bar, the cause is recorded as `inconclusive`.

**Design twice, name invariants up front, and cap patch loops.** For any new module, table, or public API in a Durable plan, the author sketches two genuinely different designs (the second with the first ruled out) to counter anchoring bias, states the key invariants up front, and prefers exhaustive `never` switches on new state unions so unhandled states fail to compile. On the coordination side, a hard **two-round revert rule** stops branch decay: after two failed correction rounds on the same worker defect or behavior, the coordinator stops patching the accumulated branch, abandons/resets to a clean base, tightens the spec and invariants, and restarts fresh.

**Match review to the change.** Permissions, persistent data, concurrency, external interfaces, and irreversible rollout trigger additional scrutiny. Existing review coverage is reused when the artifact is unchanged. An amendment gets a focused review of the affected portion. If repeated amendments keep introducing new findings, the rule calls for a decision table or executable test to settle the contract.

**Check the version being delivered.** Verification records identify the code revision they checked. A source-only review is labeled as such. Workers cannot edit their way past a passing test result and still treat that earlier result as proof of the final change.

**Check that a test can detect the defect.** For a bug fix or new behavior, my test rules require an assertion that fails without the change and passes with it. If the old code cannot load the test, the alternative is a deliberately wrong version that can run. For risky changes, such as permissions or deletion, the rules also require deliberately changing relevant decisions and checking whether the tests notice, with a PR-body hook checking for mutation-run evidence on test-changing product PRs and completion reports checked against session and job records. The PR names what was checked and explains any changes the tests missed. This is my verification standard; a passing test count alone does not establish it.

**Keep product scope explicit.** For hands-off UI work, the plan lists the controls, messages, and interaction states it requires. Workers report missing product decisions rather than adding new features on their own. The PR surfaces additions that cannot be traced to the plan so I can resolve them before merge. This scope-control practice was introduced on October 26; its effect is being evaluated.

## An example: narrowing a review role

On October 15, I reviewed how I was using Fable for design advice. The audit supported keeping it for design, interaction, and product-intent choices, while removing its automatic participation in infrastructure, test-policy, and other technical panels.

The reasoning mattered as much as the routing change. Counting how often I accepted an answer could measure agreement with me rather than quality. A separate review challenged that interpretation. The revised evaluation records an initial preference before consultation and calls for a blind assessment of whether the advice adds value.

The resulting rule is specific: use the design reviewer when a consequential design choice remains, and verify the facts supplied to it. Technical review continues through the repository and risk reviewers. This is a sanitized summary of my private October 15 calibration record; it documents a workflow decision, not a benchmark of model superiority.

## Keeping judgment and learning in the loop

My November 3 update puts the learning attempt before the PR opens when the work exposed an incorrect debugging hypothesis or an addition outside the plan. The PR records the saved lesson or the reason there was nothing durable to keep. This keeps the learning close to the work that produced it.

Product inspection at merge is where I can add my own corrections and preferences. Only a preference I actually state can become guidance; approving a PR does not imply that I want every choice in it repeated. My November update routes a correction to the instruction at the stage that should have prevented the miss. Project memory keeps state and references, rather than accumulating competing copies of behavioral rules.

The weekly explanation of recently merged work and the five-UI-PR trial of an additional exploratory product check remain part of the October 28 update. Explanations help me understand the mechanisms I am delegating. The trial asks whether the extra check finds something existing review and user testing miss. These practices are still being evaluated.

Solved-problem notes retain their context and rationale in the existing knowledge files. A routine change may produce no reusable lesson. The aim is to make the next relevant task easier without filling the instructions with rules that apply everywhere.

Before implementation, I also use a [bounded product-investigation method](../product-investigation/README.md). It follows a user action through the saved result and later reuse, preserves the evidence, and connects a finding to existing work. Continuing research does not itself authorize a product change.

## Development notes

These notes were reviewed on December 18 against my development repositories. [Herdr coordinator](../herdr-coordinator/README.md) and [Worktree cleanup](../worktree-cleanup/README.md) are published here with their current cross-platform source, tests, and setup guides; intake and the sorter are published as design notes. Personal settings and project memory remain private.

**Sorter: explain selection, then follow the outcome.** New reporting has merged into the development repository. It explains why issues stayed out of the working set and follows considered work through eligibility, selection, confirmed board placement, and later outcomes. A replay can test whether removing a particular rule would have changed admission, while reporting the coverage of the evidence.

That gives me a way to investigate an apparently surprising ranking. A high score can still sit outside Now because the work lacks definition, falls outside the milestone, or has no available slot. The [published method](../sorter/METHOD.md) explains those tradeoffs; the newer reports make their effects inspectable. The first outcome scorecard established a baseline. No updated ranking-quality or delivery-effect measurement is published here.

The newer reporting also distinguishes work ready to build from work needing investigation, definition, or a product decision. The [next-action example](../sorter/METHOD.md#from-priority-to-the-next-action-development-update) shows how the same valuable issue moves toward implementation. A standing fixer lane now connects eligible work to workers that finish with draft PRs. Its [limits](../herdr-coordinator/README.md#newer-development-workflow) keep review and merge with me.

**Cleanup: combine immediate merged removal with salvage-first sweep.** I replaced the earlier storage-manager workflow with a machine-wide worktree sweep, and on December 17 split cleanup into two paths after silent worktree accumulation exposed edge cases in relying on a nightly sweep alone. Clean merged worker worktrees are now removed immediately on closeout while keeping their branches; done-marked, abandoned, and 14-day-idle trees go through the scheduled sweep, which preserves eligible unfinished work on a local recovery branch and isolates corrupt entries from blocking sibling repositories. The [current approach](../worktree-cleanup/CURRENT.md) explains those decisions; the cleanup folder also describes the earlier implementation.

**Coordinator: spend my attention on decisions.** The coordinator gives each lane a brief naming its outcomes and authority, supports non-Claude coordinators (including Gemini 4 Neon via `agy`), rotates long-running workers at stage boundaries from handoff notes, and funnels PR stacking and default-branch merge requests through a single dispatch lane. It resolves routine questions within scope and surfaces decisions that need me in a read-only panel with a decision queue. See [herdr-coordinator/README.md](../herdr-coordinator/README.md) and [SETUP.md](SETUP.md).

### Moving the workflow across operating systems

My Mac and Windows setup now uses links into a shared configuration checkout. Tools change through reviewed PRs. A session-start hook separately commits and syncs eligible project memory, checks for credential patterns, and excludes designated local-only projects. Settings, credentials, and schedules have their own setup steps. The old export script has been retired.

Several sessions can save notes while sync is running. The hook prepares the merge separately, checks the affected files before replacing them, and stops on conflicts or unexpected edits. Installation has an undo path that restores the renamed originals. These choices address the particular problem of keeping working files available while another session updates the shared setup.

The worker runner, sweep, and guard hooks share implementations across the two systems; operating-system differences stay in the relevant adapters. Migration review caught Unix-only locking in two scope guards and preserved the existing Windows cancellation restriction against stopping unrelated processes. On December 5, I removed the private configuration repository's GitHub Actions workflow to avoid paying private runner rates for checks nothing gated; the same test suites continue to run locally before PRs on macOS and in Windows sessions.

The December 3 review confirmed the Windows installation links directly, and merged records document the Mac cutover and subsequent use. This update is grounded in private configuration revision `184dfff` (December 18, 2026), with the current cross-platform coordinator and worktree-cleanup packages published directly in this repository.

To adapt this setup, choose one home for each tool, separate automatic note sync from reviewed code changes, and test installation through the links the tools will actually use. Keep a way to restore the previous installation before switching machines.

## How the tools fit

- [AI intake](../ai-intake/) carries source evidence and acceptance criteria from findings into issues.
- [Sorter](../sorter/METHOD.md) applies my milestone priorities and capacity rules to the next working set.
- [Herdr coordinator](../herdr-coordinator/) supervises workers and brings questions back to the operator.
- [Worktree cleanup](../worktree-cleanup/) checks activity and recovery conditions before removing abandoned checkouts.

I built this setup first on Windows and now also work on macOS. Borrow the responsibility boundaries, review rules, or learning practices that fit your work, or follow [SETUP.md](SETUP.md) to install the Neon + Claude Code loop directly with [herdr-coordinator](../herdr-coordinator/) and [worktree-cleanup](../worktree-cleanup/).
