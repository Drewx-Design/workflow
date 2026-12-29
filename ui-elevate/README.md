# UI Elevate Skill (`/ui-elevate`)

A cross-platform (macOS and Windows) visual elevation skill for Claude Code and Antigravity (`agy`) that takes any working web screen from "functional" to high-craft visual design — adapting automatically to your repository's design-system maturity and proving improvement with a **Before → After Scorecard**.

## What it does differently from ad-hoc "polish this UI" prompts

1. **Adapts to your design system's maturity (`Tier 1 / 2 / 3`):** Audits your CSS/tokens and `design.md` before touching a screen. On a nascent repo, it establishes clean foundations first; on a partial system, it proposes token fixes alongside the restyle; on a mature system, it stays strictly on-token while exposing a **Design System Challenge** valve when an existing system rule itself is holding the screen back.
2. **Deterministic DOM checks before opinions (`scripts/measure.js`):** Measures spacing grid adherence, type-scale discipline, alpha-composited text contrast, token-only colors, click-target minimums, and reading line length on the live rendered page — Before and After.
3. **Real visual references + Nano Banana directions:** Pulls real screen/flow references from **Refero** and **Mobbin** MCPs, stitches them side-by-side (`uv run scripts/compose.py`) for your quick visual reaction, then generates **Nano Banana image-to-image visual directions** fed your baseline screenshot + picked references + palette/fonts so directions break out of safe coding-agent Tailwind attractors.
4. **Compounds your taste into `design.md`:** Every visual correction you approve during before/after review gets written back into `design.md` in the same PR.

## Quickstart (copy & use)

Requirements: **`uv`** (auto-installs Pillow for `compose.py` in milliseconds), **[agent-browser](https://github.com/vercel-labs/agent-browser)** (or equivalent browser eval/screenshot CLI), and optionally **Refero MCP**, **Mobbin MCP**, and **Nano Banana** (built into AGY's `image-generator` subagent or via `treg`).

### macOS / Linux

```bash
git clone https://github.com/Drewx-Design/workflow.git ~/CodeProjects/workflow
mkdir -p ~/.claude/skills ~/.agents/skills
cp -R ~/CodeProjects/workflow/ui-elevate ~/.claude/skills/ui-elevate
cp -R ~/CodeProjects/workflow/ui-elevate ~/.agents/skills/ui-elevate
```

### Windows (PowerShell)

```powershell
git clone https://github.com/Drewx-Design/workflow.git "$HOME/CodeProjects/workflow"
New-Item -ItemType Directory -Force -Path "$HOME/.claude/skills", "$HOME/.agents/skills" | Out-Null
Copy-Item -Recurse "$HOME/CodeProjects/workflow/ui-elevate" "$HOME/.claude/skills/ui-elevate"
Copy-Item -Recurse "$HOME/CodeProjects/workflow/ui-elevate" "$HOME/.agents/skills/ui-elevate"
```

### Usage

In any web repository, open an interactive Claude Code or AGY session and invoke:

```text
/ui-elevate <screen or area> on <route or project>
```

### Utility scripts included

- **[scripts/measure.js](scripts/measure.js):** Drop-in browser `eval` script checking spacing scale (`M1`), font-size discipline (`M2`), alpha-composited text contrast (`M3`), CSS `--color-*` token adherence (`M4`), click-target minimums (`M5`), and reading line length (`M6`), returning a compact `summary` count object + failure lists.
- **[scripts/compose.py](scripts/compose.py):** Cross-platform side-by-side screenshot composer with crisp macOS/Windows/Linux labels, optional `--crop`, and PEP 723 metadata (`uv run scripts/compose.py out.png "Before=before.png" "After=after.png"`).

See [SKILL.md](SKILL.md) for the full 10-step workflow and [references/](references/) for the critic prompt, measured-check spec, and pass-record template.
