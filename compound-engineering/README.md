# How I use Compound Engineering

[Back to the tools](../README.md).

I use Compound Engineering to move from a product question to a reviewed change. My adaptations divide responsibilities between models, keep implementation within the agreed scope, and carry useful lessons into the next task. I define the product goals and make the decisions that need my judgment.

The underlying method and plugin come from [Compound Engineering, maintained by Kieran Klaassen and Trevin Chow](https://every.to/guides/compound-engineering). This page describes my setup as reviewed on **December 3, 2026**. The tools elsewhere in this repository support that workflow; the [development notes](#development-notes) distinguish recent work from the published source snapshots. The full working configuration remains private, but the responsibility boundaries and examples here can be adapted separately.

## From question to working product

**Frame the problem → ground the plan → implement → verify and review → inspect the product → retain useful lessons**

For substantial changes, I settle the intended outcome, constraints, and acceptance examples before implementation. Repository research checks whether the proposed files, interfaces, and sequencing match the code that exists. A reviewer can challenge the premise before the solution is fixed.

Workers receive a bounded deliverable and reading list, and work in isolated checkouts. The host coordinates the units and checks the result. Small changes take a shorter path; a wording fix does not need the review process for a database migration.

## Who handles which decisions

These are my configured roles, rather than a general ranking of models:

| Responsibility | Current assignment | What I ask it to establish |
| --- | --- | --- |
| Brainstorming, substantial plans, orchestration, and synthesis | Claude | Does the proposed work serve the product goal? |
| Repository research, implementation, debugging, and most code review | Codex | Does the approach fit the actual code, and does the change work? |
| Consequential architecture and readiness checks | Codex Sol; Astra for the cases below | Is there a material implementation or release problem? |
| Unresolved design and interaction choices | Claude Fable 5.2 | Which alternative best serves the user, and what evidence could reverse that choice? |
| Premise and risk review | GLM-5.4 | Which assumption, failure case, or alternative has been missed? |
| Advisory scope review of substantial UI plans and final UI changes | Kimi K3.1 Pro | Does the work add unrequested interface elements or omit required ones? |

I select Codex by tier. A helper resolves the newest listed model in that tier, and the job runner records the concrete requested ID for each dispatch. The helper caches the catalog for a day and reports when it falls back to an older catalog or a pinned model. Routine workers request Sol at `high`; senior plan and code judgments usually request Sol at `xhigh`.

The November 20 routine-model decision followed a [replay of five past implementation tasks](../results/2026-11-24-worker-selection.md). That comparison applies to the versions tested. Automatically selecting a newer version does not establish that it performs better. Dispatch records distinguish requested settings from any model identity the service can verify.

If Claude is unavailable, Codex Sol at `xhigh` can fill its planning and synthesis roles, with the substitution recorded and a separate GLM review for substantial plans. A second model from the same family is still same-family review.

### Matching review cost to the decision

On November 27, I narrowed Astra's role after reviewing its usage cost. It remains available for plan or code reviews involving irreversible consequences, debugging after three falsified Sol hypotheses, or a task where I explicitly request it. It normally runs at `high`; `xhigh` requires my instruction. Other senior reviews use Sol with the separate GLM role retained.

The detached-job runner requires a reason for an Astra start and checks a six-start allowance per local day. Going beyond that allowance requires a recorded override from me; resumed Astra jobs also count as new starts. This policy is due for review on December 11 using the job records.

For another possible reviewer, I have built a [blind comparison of Gemini Neon and GLM](../results/2026-12-03-reviewer-trial.md). The trial separates citation validity, useful findings, and overlap between reviewers. Its results do not change the working review process while the comparison is sealed.

### Keeping a reviewer based on what it catches

On November 12, I made Kimi scope review a standing advisory role. At the initial five-PR checkpoint, the reviewing host verified findings missed by the other reviewers on four of the five PRs. One example was a Download button that disappeared when a check failed, although the agreed interface required it to remain visible and disabled. The change was corrected after the finding was checked against the plan and source.

The role now covers substantial UI plans before implementation and the final UI diff after review and fixes. It asks which controls, messages, states, or behaviors exceed the request and which required elements are missing. Each applicable PR records the audit or why it was not run.

I track confirmed findings, false flags, and verification time. The [November 13 evaluation note](../results/2026-11-13-kimi.md) preserves that checkpoint and examples. Subsequent calls are recorded separately; the initial four-of-five result is not a current aggregate. Kimi's findings remain advisory and must be checked against the plan and source.

## Rules that shape the work

**Choose the smallest adequate solution.** Before dividing a substantial change into implementation units, I ask what it must handle, what can stay with a person, and when it should stop. A new retry, queue, fallback, or safeguard needs a requirement from me or the task, or a concrete failure case. Narrowing the scope or leaving an uncertain case for inspection can be the better response. Reviewers distinguish observed problems from hypothetical ones; tests and verification still apply.

**Give each rule one home.** A correction belongs where the next relevant task will encounter it: a shared instruction, a repository rule, a skill, or a cheap executable check. I edit or remove the existing wording before adding another rule. A ledger distinguishes rules enforced by checks from guidance that depends on the model following it. New workflow machinery must replace or combine something, or explain why nothing can be retired.

**Settle disagreements with evidence.** Product alignment, implementation readiness, and architectural risk receive separate verdicts. Reviewers see the same frozen plan without each other's conclusions. A source-level finding needs a response grounded in code, tests, traces, or the agreed behavior; agreement between models does not settle it.

**Match review to the change.** Permissions, persistent data, concurrency, external interfaces, and irreversible rollout trigger additional scrutiny. Existing review coverage is reused when the artifact is unchanged. An amendment gets a focused review of the affected portion. If repeated amendments keep introducing new findings, the rule calls for a decision table or executable test to settle the contract.

**Check the version being delivered.** Verification records identify the code revision they checked. A source-only review is labeled as such. Workers cannot edit their way past a passing test result and still treat that earlier result as proof of the final change.

**Check that a test can detect the defect.** For a bug fix or new behavior, my test rules require an assertion that fails without the change and passes with it. If the old code cannot load the test, the alternative is a deliberately wrong version that can run. For risky changes, such as permissions or deletion, the rules also require deliberately changing relevant decisions and checking whether the tests notice. The PR names what was checked and explains any changes the tests missed. This is my verification standard; a passing test count alone does not establish it.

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

These notes were reviewed on December 3 against my development repositories. Intake, the sorter, and cleanup are published here as design notes; the coordinator also has a dated source snapshot. The current configuration, scripts, and shared skills are maintained in a private repository. These pages summarize selected methods without exporting personal settings or project memory.

**Sorter: explain selection, then follow the outcome.** New reporting has merged into the development repository. It explains why issues stayed out of the working set and follows considered work through eligibility, selection, confirmed board placement, and later outcomes. A replay can test whether removing a particular rule would have changed admission, while reporting the coverage of the evidence.

That gives me a way to investigate an apparently surprising ranking. A high score can still sit outside Now because the work lacks definition, falls outside the milestone, or has no available slot. The [published method](../sorter/METHOD.md) explains those tradeoffs; the newer reports make their effects inspectable. The first outcome scorecard established a baseline. No updated ranking-quality or delivery-effect measurement is published here.

The newer reporting also distinguishes work ready to build from work needing investigation, definition, or a product decision. The [next-action example](../sorter/METHOD.md#from-priority-to-the-next-action-development-update) shows how the same valuable issue moves toward implementation. A standing fixer lane now connects eligible work to workers that finish with draft PRs. Its [limits](../herdr-coordinator/README.md#newer-development-workflow) keep review and merge with me.

**Cleanup: make completion and recovery explicit.** I replaced the earlier storage-manager workflow with a machine-wide worktree sweep. Sessions can record a worktree's owner and mark their work done. The sweep checks whether a checkout can be removed and preserves eligible unfinished work on a local recovery branch, with instructions for restoring it. The [current approach](../worktree-cleanup/CURRENT.md) explains those decisions; the cleanup folder also describes the earlier implementation.

**Coordinator: spend my attention on decisions.** The newer development version gives each lane a brief naming its outcomes and authority. The coordinator resolves routine questions within that scope and brings decisions that need me with a recommendation. A read-only panel collects those decisions across the repositories owned by the same coordinator. The [overview](../herdr-coordinator/README.md) distinguishes this from the November 11 public code snapshot.

### Moving the workflow across operating systems

My Mac and Windows setup now uses links into a shared configuration checkout. Tools change through reviewed PRs. A session-start hook separately commits and syncs eligible project memory, checks for credential patterns, and excludes designated local-only projects. Settings, credentials, and schedules have their own setup steps. The old export script has been retired.

Several sessions can save notes while sync is running. The hook prepares the merge separately, checks the affected files before replacing them, and stops on conflicts or unexpected edits. Installation has an undo path that restores the renamed originals. These choices address the particular problem of keeping working files available while another session updates the shared setup.

The worker runner, sweep, and guard hooks share implementations across the two systems; operating-system differences stay in the relevant adapters. Migration review caught Unix-only locking in two scope guards and preserved the existing Windows cancellation restriction against stopping unrelated processes. CI exercises both systems, including scripts reached through links. Mac Keychain entry-point tests remain Mac-only, and the Windows installer job samples interruption points while macOS tests all of them.

The December 3 review confirmed the Windows installation links directly. Merged records document the Mac cutover and subsequent use. This update is grounded in private repository revision `6f9cebf`. The public coordinator source remains the November 11 snapshot.

To adapt this setup, choose one home for each tool, separate automatic note sync from reviewed code changes, and test installation through the links the tools will actually use. Keep a way to restore the previous installation before switching machines.

## How the tools fit

- [AI intake](../ai-intake/) carries source evidence and acceptance criteria from findings into issues.
- [Sorter](../sorter/METHOD.md) applies my milestone priorities and capacity rules to the next working set.
- [Herdr coordinator](../herdr-coordinator/) supervises workers and brings questions back to the operator.
- [Worktree cleanup](../worktree-cleanup/) checks activity and recovery conditions before removing abandoned checkouts.

I built this setup first on Windows and now also work on macOS. Borrow the responsibility boundaries, review rules, or learning practices that fit your work, and adapt the tools to your environment. The linked tool folders contain design notes and examples; the coordinator folder also contains its source and tests.
