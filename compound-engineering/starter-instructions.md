# Starter Global Instructions (Neon + Claude Code + Compound Engineering)

Copy this into `~/.claude/CLAUDE.md` (for Claude Code workers) and mirror the shared rules in your Neon (`agy`) / repository `AGENTS.md` instructions. Edit freely — give every rule **one home** and delete anything that stops earning its keep.

---

## Model roles

Preserve Compound Engineering's native stages, commands, artifacts, and gates.

- **Gemini 4 Neon (`agy`) owns coordination and independent cross-family review.** In Herdr, Neon supervises worker lanes via `herdr-coordinator`, answers routine technical questions against the lane brief, rotates long-running workers with `fresh`, and performs independent reviews on frozen plans, risky diffs, and stalled debug sessions (after two falsified hypotheses).
- **Claude Code owns Compound Engineering execution** inside isolated worktrees: `/ce:brainstorm`, `/ce:plan`, `/ce:work`, `/ce:debug`, `/ce:code-review`, `/ce:commit-push-pr`, `/ce:compound`, `/ce:handoff`, and `/ce:retro`.
- **Cross-family independence.** Never treat same-family self-review as independent corroboration on risky changes. Keep reviewer verdicts grounded in code, tests, traces, or the agreed contract — agreement between models alone does not settle a finding.

## Operating boundary (Human vs. AI)

- **The AI team owns technical judgment and routine operator work.** Do not escalate technical choices, file layout, test strategy, sequencing, or steps an agent can execute.
- **Escalate only five decision kinds to the operator:**
  1. `product` — every viable option changes user-visible behavior, pricing, or a settled product rule.
  2. `merge` — marking a PR Ready or merging into the default branch.
  3. `credentials` — unlocking secrets, auth, connectors, or spend caps.
  4. `facts` — personal or business facts not in the repository.
  5. `plan` — approving a finalized plan, or anything that sends data outside.

## Planning & scope control

For every substantial ("Durable") plan:
1. **Units trace upstream.** Every implementation unit traces to the user request, issue, or brainstorm Product Contract. Later stages may narrow scope or park a unit under `Considered, not built`, never widen it.
2. **Ground before freeze.** Verify real file paths, interfaces, and existing tests before freezing the plan.
3. **Surface inventory for UI work.** Every UI-bearing unit lists the controls, messages, options, and interaction states it adds or changes (`R-scope`). In hands-off runs, do not invent unrequested UI surfaces — record a plan-gap note instead.
4. **Independent review before freeze.** Send the frozen plan to the cross-family reviewer (Neon) without showing any other reviewer's output. Re-verify deltas only when an accepted change touches interfaces, data, sequencing, gates, or rollout.

## Mechanical risk triggers

Flag these explicitly in plans and PR reviews (any trigger requires cross-family review before Ready):
- Authentication, authorization, permissions, secrets, money, or privacy
- Schemas, migrations, backfills, durable formats, or persistent-data mutation
- Concurrency, async jobs, retries, leases, idempotency, or distributed state
- Public APIs, external services, dependencies, or compatibility contracts
- Evaluation gates, fail-open/fail-closed safety boundaries, or irreversible rollout

## Implementation, debugging, and verification

- **Smallest adequate mechanism.** Add internal machinery only for an upstream requirement or a concrete observed failure. Never add ceremony without retiring or simplifying something else.
- **Defect-detecting tests.** Every bug fix or new behavior needs a test assertion that fails without the change and passes with it. Extend an existing test file unless creating a new module.
- **Debugging ledger.** Track `hypothesis → test → result`. After two falsified hypotheses, escalate to a cross-family review (Neon) with the ledger instead of guessing a third time.
- **Safe Git & worktree hygiene.** Never run a Git write in the wrong checkout (`cd <path> || exit 1` or `git -C <path>`). Never delete worktrees by hand (`rm -rf` / force-remove): mark finished worktrees done with `node ~/.claude/scripts/worktree-sweep/mark-done.mjs <path>` so the cleanup sweep salvages unmerged work before removal.

## PR format & compounding loop

- **Compound before PR.** Whenever a run had a falsified debug hypothesis or an unplanned surface addition, run one `/ce:compound` attempt (`mode:non-interactive` in hands-off runs) before opening the PR. Record `Compound: created <path>` or `Compound: skipped <reason>` in the PR body.
- **PR body structure:**
  - Open with 2–3 sentences for the operator explaining the problem and the change.
  - Put `Run notes` inside a `<details>` block containing `## Decisions and open uncertainty`, a `Not run: none` (or `Not run: <check> (<reason>)`) line, and the `Compound:` outcome.
  - End with `## Additions not traced to plan` (`(none)` if clean) visible outside the fold so the operator sees any scope drift at merge time.
- **Stage-boundary handoffs.** When context grows large between stages, run `/ce:handoff` (including `Verification state` and `Pending stage`) so the coordinator can rotate cleanly to a fresh session via `herdr_coord.py fresh`.
- **Weekly `/ce:retro`.** After a milestone or weekly bundle merges, run `/ce:retro` over the lane's sessions and turn repeated friction into concrete edits to your lane brief, skills, or these instructions (edit or delete existing lines before adding new ones).
