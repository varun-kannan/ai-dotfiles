# Pending doc and config changes from the agents-a job

This job adds one subagent (qc-analyst), four slash commands (/design, /scope, /explain-architecture, /qc), one skill (rare-case-catalogue), and rewrites the architect and /architecture. Other jobs change the same counts, so the numbers below are this job's share; add them to whatever the other jobs bring.

## README.md

In the layout block, change the counts:

- `definitions/` line: one more subagent than before (eight from this job alone).
- `commands/` line: four more slash commands (eleven from this job alone).
- `skills/` line: one more skill (23 from this job alone).

In the "Harness layer" command table, replace the `/architecture` row and add rows:

```
| `/design`, `/architecture` | architect |
| `/scope` | architect |
| `/explain-architecture` | architect |
| `/qc` | qc-analyst |
```

After the table, add:

```
The architect owns a project's `.harness/profile.md` (purpose, stage, requirements
marked stated or inferred, growth plan), its design decisions and
`.harness/architecture/overview.md`. It presents each decision as options A to D
with cost, operational load, lock-in and where each breaks at the project's scale,
waits for your pick, and appends the decision with its rejected options to
`.harness/memory/bank/04-decisions.md`. It never writes source code.

The qc-analyst writes the test cases for a change in a fixed order (pass, then fail
and error, then rare) to `.harness/qc/<date>-<slug>.md`, pulling rare cases from the
rare-case-catalogue skill. /qc then hands the automatable cases to the tester.
```

## INSTALL.md

Line 89 (`skills/`, `agents/`, `commands/` row) and line 136: update "seven subagents" and "seven slash commands" to the merged counts.

Lines 468-469, replace with (names from this job; add the other jobs' names):

```
- Subagents (`agents/definitions/*.md`): copied to `~/.claude/agents/` by the claude-code setup. Agents: planner, code-reviewer, security-reviewer, tester, architect, qc-analyst, performance-optimizer, documentation-guide.
- Slash commands (`commands/*.md`): copied to `~/.claude/commands/`. Commands: `/plan`, `/review`, `/test`, `/security`, `/architecture`, `/design`, `/scope`, `/explain-architecture`, `/qc`, `/optimize`, `/docs`.
```

## docs/ENGINE.md

No change needed for this job. The architect writes decisions to `.harness/memory/bank/04-decisions.md` and falls back to `.harness/decisions.md` when the bank folder does not exist, which matches the "Decisions recorded in" row once the memory layout job lands.

## docs/CASCADE.md

No change.

## docs/COMMAND-REFERENCE.md (not owned by this job)

Replace the `/architecture` row and add:

```
| `/design <what>` | architect | Design or extend a system one decision at a time; options A to D, you pick. |
| `/architecture <question>` | architect | Same flow as /design. |
| `/scope [facts or stage]` | architect | Update the profile, stage and growth plan; list decisions that no longer fit. |
| `/explain-architecture [area]` | architect | Top-down explanation with diagrams, strengths and next-stage risks. |
| `/qc [path]` | qc-analyst | Test cases for staged changes or a path: pass, fail and error, rare. |
```

## docs/AGENT-SPECIALIZATION.md (not owned by this job)

Change "Seven subagents" to the merged count, replace the architect row and add the qc-analyst row:

```
| architect | opus | Read, Grep, Glob, Write, Edit | Owns the project profile, growth plan and design decisions; explains every option and waits for your pick. Writes only under .harness/. |
| qc-analyst | sonnet | Read, Grep, Glob, Bash, Write | Writes test cases for a change (pass, fail and error, rare), a regression list and coverage. Bash is read-only. |
```

## config/skill-metadata.json (not owned by this job)

Add under `skills`:

```
"rare-case-catalogue": {
  "tier": "universal",
  "cost": "low",
  "relevance": "code-changes"
}
```

## config/harness-relevance.json (not owned by this job)

Without these entries the loader never selects the new agent or skill. Add under `agents`:

```
"qc-analyst": {
  "tags": ["qc", "test", "case", "regression", "edge"],
  "weight": 0.8,
  "priority": "medium"
}
```

Add `"profile"` and `"scope"` to the architect's tags. Add under `skills`:

```
"rare-case-catalogue": {
  "tags": ["qc", "edge", "network", "payment", "offline", "retry", "race"],
  "weight": 0.7,
  "priority": "medium"
}
```

## config/routing-config.json (reference only, not owned by this job)

Add under `agents`, matching the agent's frontmatter:

```
"qc-analyst": {
  "complexity": "medium",
  "suggested_model": "sonnet",
  "min_tokens": 2000,
  "max_tokens": 6000
}
```

## Description budget

Repo total of skill, agent and command descriptions after this job: 1938 estimated tokens against the 2000 cap in `config/harness-budgets.json` (`session.descriptions`); it was 1839 at base. The other jobs' new agents and commands will likely push the merged total past 2000, so either the cap or some descriptions need trimming at merge time. `tests/test_architect_qc.py` checks the repo total against the cap.
