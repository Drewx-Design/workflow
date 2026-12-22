# Starter Global & Repo Instructions (Neon + Claude Code + Compound Engineering)

Copy the **Global Instructions** section into `~/.claude/CLAUDE.md` (for Claude Code workers) and mirror the shared rules in your Neon (`agy`) global instructions. Adapt the **Project-Level Rules** section into each repository's root `CLAUDE.md` / `AGENTS.md`. Give every rule **one home** and delete anything that stops earning its keep.

---

## Part 1 — Global Instructions (`~/.claude/CLAUDE.md`)

### Model roles

Preserve Compound Engineering's native stages, commands, artifacts, and gates.

- **Gemini 4 Neon (`agy`) owns coordination and independent cross-family review.** In Herdr, Neon supervises worker lanes via `herdr-coordinator`, answers routine technical questions against the lane brief, rotates long-running workers with `fresh`, and performs independent reviews via the `neon` skill (`~/.agents/skills/neon/scripts/neon.py`) on frozen plans, risky diffs, stalled debug sessions, and weekly instruction contradiction sweeps.
- **Claude Code owns Compound Engineering execution** inside isolated worktrees: `/ce:brainstorm`, `/ce:plan`, `/ce:work`, `/ce:debug`, `/ce:code-review`, `/ce:commit-push-pr`, `/ce:compound`, `/ce:handoff`, and `/ce:retro`.
- **Cross-family independence.** Never treat same-family self-review as independent corroboration on risky changes. Keep reviewer verdicts grounded in code, tests, traces, or the agreed contract — agreement between models alone does not settle a finding.

### Operating boundary (Human vs. AI)

- **The AI team owns technical judgment and routine operator work.** Do not escalate technical choices, file layout, test strategy, sequencing, or steps an agent can execute.
- **Escalate only five decision kinds to the operator:**
  1. `product` — every viable option changes user-visible behavior, pricing, or a settled product rule.
  2. `merge` — marking a PR Ready or merging into the default branch.
  3. `credentials` — unlocking secrets, auth, connectors, or spend caps.
  4. `facts` — personal or business facts not in the repository.
  5. `plan` — approving a finalized plan, or anything that sends data outside.

### Never expand the project (Scope control)

Every run — attended or hands-off — narrows toward the agreed goal and never invents unrequested scope:

1. **Units trace upstream.** Every implementation unit and internal mechanism traces directly to the user request, issue, or brainstorm Product Contract — never to the plan's own decisions. Later stages may **narrow scope** or **park a unit** (one line under `Considered, not built`), **never widen it**.
2. **Surface inventory & `R-scope` for UI work.** Every UI-bearing plan unit lists the exact controls, messages, options, and interaction states it adds or changes (`R-scope`). In hands-off runs, **do not add** user-facing copy, controls, options, modes, or behaviors outside the surface inventory. If something looks missing, record a plan-gap note citing the requirement it would serve — never build it speculatively.
3. **Smallest adequate mechanism (no net growth).** Add an internal retry, queue, fallback, script, lint, hook, or gate **only** for an upstream requirement or a concrete observed failure. When adding new workflow machinery, retire or merge an existing piece in the same change — or state in one line why nothing can go.
4. **Refactors and perf fixes need a proof bar.** Agents make big cleanups cheap to start, not cheap to verify. A cleanup/refactor must name the specific next feature or bug it unlocks — otherwise leave the code alone. A performance optimization must cite two measured numbers first: path traffic or frequency, and the measured slowest step.
5. **Visible scope audit at merge.** Every non-docs PR ends with an `## Additions not traced to plan` block (`(none)` when clean) outside any `<details>` fold so the operator sees every unplanned surface before merging.

### Durable plan protocol

For every substantial plan (skip for trivial edits or wording fixes):
1. **Ground before freeze.** Verify real file paths, interfaces, and existing tests before freezing the plan.
2. **Design twice & name invariants up front.** For any new module, table, or public API, sketch **two genuinely different designs** (the second with the first ruled out) so you break anchoring bias before picking, state the key invariants that must never break up front, and prefer TypeScript discriminated unions with exhaustive `never` switches so future states fail to compile everywhere they aren't handled.
3. **Independent cross-family review before freeze.** Run `~/.agents/skills/neon/scripts/neon.py --role reviewer <plan> <touched-files>` on the frozen plan without showing any other reviewer's output. Treat an empty or failed Neon call as a failed review (retry once; never treat it as clean).
4. **Re-verify deltas, not the whole plan.** Only an accepted change to sequencing, interfaces, persistence, gates, or rollout triggers a bounded delta re-review. After two amendment rounds on the same contract, stop reviewing prose and lock the contract in a decision table or executable test.

### Mechanical risk triggers

Flag these explicitly in plans and PR reviews (any trigger requires independent Neon review before Ready):
- Authentication, authorization, permissions, secrets, money, or privacy
- Schemas, migrations, backfills, durable formats, or persistent-data mutation
- Concurrency, async jobs, retries, leases, idempotency, or distributed state
- Public APIs, external services, dependencies, or compatibility contracts
- Evaluation gates, fail-open/fail-closed safety boundaries, or irreversible rollout

### Implementation, debugging, and verification

- **Defect-detecting tests.** Every bug fix or new behavior requires a test assertion that fails without the change and passes with it. Strengthen an existing assertion first; create a new test file only for a new module or repeated failure class.
- **Debugging ledger & adversarial refuter bar.** Track `hypothesis → test → result`. After two falsified hypotheses, run `~/.agents/skills/neon/scripts/neon.py --role debug <ledger> <files>` instead of guessing a third time. Before accepting a P0/production or multi-file bug's root cause, require a falsifying test plus two independent evidence sources, or a fresh-context refuter pass (`neon.py --role debug`) tasked solely with disproving the leading hypothesis; without that bar, record `inconclusive`.
- **Two-round revert rule (coordinators).** After two failed correction rounds on the same worker defect or behavior, stop patching the accumulated branch — abandon/reset to a clean base, tighten the spec and invariants, and restart fresh instead of a third patch round.
- **Check the version being delivered.** Verification applies to the final commit — never edit past a passing test result and still cite that older run as proof.
- **Safe Git & worktree hygiene.** Never run a Git write in the wrong checkout (`cd <path> || exit 1` or `git -C <path>`). Never run `git checkout -- <path>` or `git restore <path>` over uncommitted work without stashing/committing first. Never delete worktrees by hand (`rm -rf` / force-remove): mark finished worktrees done with `node ~/.claude/scripts/worktree-sweep/mark-done.mjs <path>`.

### PR format, handoffs, and compounding

- **Compound before PR.** Whenever a run hit a falsified debug hypothesis or an unplanned surface addition, run one `/ce:compound` attempt (`mode:non-interactive` in hands-off runs) before opening the PR. Record `Compound: created <path>` or `Compound: skipped <reason>` in the PR body.
- **PR body structure:**
  - Open with 2–3 sentences for the operator explaining the problem and the change.
  - Put `Run notes` inside a `<details>` block containing `## Decisions and open uncertainty`, a `Not run: none` (or `Not run: <check> (<reason>)`) line, and the `Compound:` outcome.
  - End with `## Additions not traced to plan` visible outside the fold.
- **Stage-boundary handoffs.** When context grows large between stages, run `/ce:handoff` (including `Verification state` and `Pending stage`) so the coordinator rotates cleanly to a fresh session via `herdr_coord.py fresh`.
- **Weekly `/ce:retro`.** After a milestone or weekly bundle merges, run `/ce:retro` over the lane's sessions and turn repeated friction into concrete edits to your lane brief, skills, or these instructions (edit or delete existing lines before adding new ones).

---

## Part 2 — Battle-Tested Project Rules (adapt into your repo's `CLAUDE.md`)

Patterns distilled from running this workflow on a production multi-tenant app:

1. **One home per rule, and dated clauses lapse.** Put each rule in one place (global instructions, path-scoped `.claude/rules/`, a skill, or an executable check) — never copy behavioral rules into chat memory. Give prose-only rules a review/expiry date so stale rules don't accumulate forever.
2. **Promote repeated bugs to mechanical checks (sole-writer & per-file ratchets).** If an invariant keeps breaking (e.g. a table written from multiple places, raw DB queries bypassing tenant context, arbitrary CSS units, or hand-mocking internal modules), designate a single sole-writer module or freeze existing call sites in a per-file ratchet that fails only new violations.
3. **No unreasoned internal mocks.** Never mock your own internal modules in a test without a `// mock-boundary: <reason>` comment explaining the external boundary (DB, network, filesystem, third-party API). Test real behavior, not implementation shape.
4. **Enumerate every writer and reader before mutating a shared data shape.** Before drafting a plan that changes a shared record/table/schema, list every producer and consumer in the plan's research section so a missed writer doesn't silently retype rows.
5. **Derive types from the schema.** Never hand-write a duplicate interface for a database row or API schema — infer/derive it directly from the canonical schema definition.
6. **Open every PR as a draft first.** Run fast local verification before push, mark Ready only when verified, and let heavy CI run in the merge queue / on `main` (and bring the branch up to date locally with `origin/main` before Ready).
7. **Falsify false urgency.** Before shipping a "tonight-or-never" rushed change or workaround, name the binary external check that distinguishes real urgency from shape-of-urgency. If it falsifies, wait and do it cleanly.
8. **Audit stacked retries, timeouts, and provider-off UX.** Verify that your job queue, LLM/payment SDKs (many default to 2–3 retries), and app code aren't multiplying retries on the same failing call; put an explicit server-side timeout on every external and streaming call; and verify provider outages surface a clean user-facing error instead of stranding jobs or leaking raw SDK messages.
9. **Write script and hook errors for the agent reading them.** Every custom lint, hook, or CLI error should name the action, the bad value, and the exact command or field that fixes it — so agents self-correct in one turn instead of guessing.
10. **Maintain a `CONCEPTS.md` / `design.md` + `docs/solutions/`.** Keep domain vocabulary in `CONCEPTS.md`, UI/design taste in `design.md`, and durable solved-problem notes from `/ce:compound` in `docs/solutions/` so future sessions start grounded without bloating `CLAUDE.md`.
