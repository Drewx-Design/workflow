# Workflow

My personal AI coding workflow: what I use, how the pieces work, and why I've made these choices.

I'm sharing the setup so you can borrow the parts that make sense for your own work. It evolves as I use it; dated notes distinguish newer changes from the published code snapshots. The examples, source excerpts, and results also give you a way to assess my approach.

These notes cover my personal AI coding workflow. I use agents to investigate and implement changes. That creates coordination work of its own: findings need to become actionable issues, the backlog needs an order, workers need supervision, and unfinished work needs preserving.

Seven tools handle those recurring tasks. They form a working loop, with human decisions between the stages:

**Findings → AI intake → issue backlog → sorter → coordinator → worktrees → polish & cleanup**

| Tool | The problem I use it to solve | Start here |
| --- | --- | --- |
| [AI intake](ai-intake/) | Turn findings into issues without losing their evidence or blindly creating duplicates. | [A finding with conflicting matches](ai-intake/README.md#worked-example) |
| [Sorter](sorter/) | Decide what belongs in the next working set against a concrete product milestone. | [The formula and the rules around it](sorter/METHOD.md) |
| [Herdr coordinator](herdr-coordinator/) | Run parallel workers and bring the decisions that need me back to one place. | [Quickstart & source](herdr-coordinator/README.md) |
| [Neon review skill](neon/) | Invoke Gemini 4 Neon non-interactively via `agy` for independent cross-family plan, diff, and debug reviews. | [Quickstart & source](neon/README.md) |
| [UI Elevate skill](ui-elevate/) | Elevate working web screens with design-system maturity checks, deterministic DOM checks (`measure.js`), Refero + Mobbin references, Nano Banana directions, and Before → After scorecards. | [Quickstart & source](ui-elevate/README.md) |
| [Claude Code guard hooks](hooks/) | Prompt for fresh-session handoffs at 400K tokens (`stage_context_guard.py`) and nudge on missing UI scope inventories (`scope_plan_guard.py`). | [Install & settings snippet](hooks/README.md) |
| [Worktree cleanup](worktree-cleanup/) | Clear abandoned checkouts while preserving work I may still need. | [Quickstart & source](worktree-cleanup/README.md) |

For the method behind these tools, read **[How I use Compound Engineering](compound-engineering/README.md)**: how I divide model responsibilities, review changes, keep product scope explicit, and improve the workflow from experience. To set up the full end-to-end loop yourself with **Gemini 4 Neon + Claude Code** (from `/ce:brainstorm` through `/ce:retro`), follow **[the Neon + Claude Setup Guide](compound-engineering/SETUP.md)** and **[Starter Instructions](compound-engineering/starter-instructions.md)**.

For the research that comes before a change, read [How I investigate product workflows](product-investigation/README.md): choose a bounded question, follow an action through its saved result, and leave evidence another session can use.

## Product code excerpt

[Grantsville funder check](grantsville-funder-check/) is not a workflow tool. It is a read-only excerpt of product code from Grantsville, my grant-application tool for small nonprofits: the rule that decides when its funder check recommends not applying, with its tests.

## How I divide the work

Models assess evidence and propose actions. Code checks what those actions are allowed to change, records attempts, and checks the result. I keep product choices, milestone definitions, exceptional approvals, and merges with the operator. The individual READMEs explain those boundaries; the coordinator, worktree cleanup, Neon skill, and guard hooks folders each publish their source and tests.

The sorter makes one of my tradeoffs explicit: **value gets more weight than ease, milestone blockers get special treatment, and a new score alone does not churn the current working set.** Its [method](sorter/METHOD.md) includes the arithmetic, model agreement rules, capacity limits, and a worked backlog.

## In use

I use and refine this workflow across Windows and macOS. The sorter makes my prioritization rules explicit. Intake carries evidence and acceptance criteria into the backlog. The coordinator manages worker handoffs, and cleanup checks activity and recovery conditions before removing a checkout.

The **Herdr coordinator**, **Worktree cleanup**, **Neon review skill**, **UI Elevate skill**, and **Claude Code guard hooks** folders are published with their current cross-platform (macOS and Windows) source, tests/scripts, and copy-and-use setup guides. Intake and the sorter are published as design notes; their full implementations are private. Intake also includes a [read-only excerpt of its automatic-action qualification rules](ai-intake/excerpt/README.md). A short [usage note](results/2026-10-27.md) records activity from the deployed tools.

The [December 22 setup notes](compound-engineering/README.md) cover model roles, cost controls, engineering discipline rules (design-twice + upfront invariants, an adversarial refuter + 2-source evidence bar on hard bugs, a refactor/perf proof bar, and a two-round revert rule for coordinators), and shared configuration across my two computers. A [five-task worker replay](results/2026-11-24-worker-selection.md) informed the November routine-model decision; a [blind reviewer comparison](results/2026-12-03-reviewer-trial.md) settled a December 6 decision to add Gemini 4 Neon for high-risk review and retire the trial machinery, Kimi was retired on December 14, and GLM-5.4 was retired from standing review and premise seats on December 18. The [coordinator's development notes](herdr-coordinator/README.md#newer-development-workflow) cover issue selection, stage-boundary rotation, queued comments, and immediate merged worktree cleanup. The cleanup folder describes [worktree recovery and transcript backup](worktree-cleanup/CURRENT.md).

The [Windows/macOS migration](compound-engineering/README.md#moving-the-workflow-across-operating-systems) has moved into use. Tools share one configuration repository, while changes to tools and automatic memory sync follow different paths. The setup notes record what was verified and which details still depend on the machine.

## Borrowing and using these tools

I run this workflow across **macOS and Windows 11**. Both **[Herdr coordinator](herdr-coordinator/)** (Python, zero external runtime dependencies) and **[Worktree cleanup](worktree-cleanup/)** (Node.js, zero external runtime dependencies) are packaged so you can copy them straight into your own `~/.claude/` setup and run their test suites locally.

Each tool folder has an overview and worked example; the coordinator and cleanup folders include full source, tests, schedule templates, and installation guides. Their tests use constructed data and documented, sanitized producer captures. Installing or copying files does not schedule background jobs or enable GitHub writes until you explicitly enable them.
