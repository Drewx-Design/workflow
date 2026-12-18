# Neon Review Skill (`ask-neon.sh` / `neon.py`)

A zero-dependency skill that lets Claude Code (or any CLI agent) invoke **Gemini 4 Neon** through the Antigravity CLI (`agy`) for **independent cross-family reviews** — with all tools denied, strict JSON schema output (`findings.schema.json`), line-numbered packets, and run logging.

## Quickstart (copy & use)

Requirements: **`agy`** (Antigravity CLI, signed in with Gemini 4 Neon access), **Python 3.10+**, and `bash`.

### Install (macOS / Linux)

```bash
git clone https://github.com/Drewx-Design/workflow.git ~/CodeProjects/workflow
mkdir -p ~/.agents/skills ~/.claude/skills
ln -s ~/CodeProjects/workflow/neon ~/.agents/skills/neon
ln -s ~/.agents/skills/neon ~/.claude/skills/neon
```

### Usage

```bash
# Review a frozen plan or diff + neighboring code
~/.agents/skills/neon/scripts/neon.py --role reviewer docs/plans/my-plan.md src/auth/guard.ts

# Premise attack before locking in a solution
~/.agents/skills/neon/scripts/neon.py --role premise problem-statement.md

# Escalate a stalled bug after 2 falsified hypotheses
~/.agents/skills/neon/scripts/neon.py --role debug debug-ledger.md src/worker.ts

# Weekly contradiction sweep across your instruction files
~/.agents/skills/neon/scripts/neon.py --role contradictions ~/.claude/CLAUDE.md AGENTS.md
```

### Run tests

```bash
bash ~/.agents/skills/neon/scripts/test_ask_neon.sh
bash ~/.agents/skills/neon/scripts/test_neon.sh
```

See [SKILL.md](SKILL.md) for standing triggers and exit codes, and [compound-engineering/SETUP.md](../compound-engineering/SETUP.md) for how this fits into the full Neon + Claude Code workflow.
