# Pending doc changes from the agents-b job

This job adds two subagents (clean-code, api-documenter) and two slash commands (`/clean`,
`/api-docs`), and widens security-reviewer and `/security`. The counts below assume this
job alone; other jobs add agents and commands too, so add 2 to whatever the merged count is.

## README.md

In the layout block, change the two count lines:

```
  definitions/              nine subagents, installed to ~/.claude/agents
commands/                   nine slash commands, installed to ~/.claude/commands
```

Add two rows to the Harness layer table, after the `/docs` row:

```
| `/clean` | clean-code |
| `/api-docs` | api-documenter |
```

Add this paragraph after the table:

```
`/security` fits its checks to `.harness/profile.md` (card data checks for a payments
project, none of the server checks for a static site), writes a dated report to
`.harness/security/`, and with `--staged` writes the security part of the review stamp in
`.harness/reviews/`. Only open critical or high findings block a commit, so the agent
reserves those levels for issues it can trace to an exploit. `/clean` cleans the changed
files, or a path you name, one refactor at a time with the tests run before and after.
`/api-docs <path>` or `/api-docs --changed` writes an OpenAPI 3.1 file, endpoint pages,
TypeScript types and a breaking-change log to `.harness/api/`.
```

## INSTALL.md

Line 89, change the row to:

```
| `skills/`, `agents/`, `commands/` | All skills, the nine subagents, the nine slash commands |
```

Line 136, change "seven subagents" to "nine subagents".

Lines 468 and 469, replace with:

```
- Subagents (`agents/definitions/*.md`): copied to `~/.claude/agents/` by the claude-code setup. Nine agents: planner, code-reviewer, security-reviewer, tester, architect, performance-optimizer, documentation-guide, clean-code, api-documenter.
- Slash commands (`commands/*.md`): copied to `~/.claude/commands/`. Nine commands: `/plan`, `/review`, `/test`, `/security`, `/architecture`, `/optimize`, `/docs`, `/clean`, `/api-docs`.
```

## docs/ENGINE.md

Add under the section that lists the `.harness/` folders (or at the end if there is none):

```
Three subagents write into `.harness/`: security-reviewer writes
`.harness/security/<date>-<slug>.md` and the `security` key of
`.harness/reviews/<fingerprint>.json`, keeping any `qc` key already there, and appends
repeat findings to the bank's errors file; api-documenter writes `.harness/api/openapi.yaml`,
`.harness/api/endpoints/<group>.md`, `.harness/api/types.ts` and `.harness/api/CHANGELOG.md`.
clean-code writes nothing under `.harness/`; it edits only the files in its scope.
```

## docs/CASCADE.md

No change.

## Files outside this job that should follow (not edited here)

docs/COMMAND-REFERENCE.md, add rows after `/docs` and change the `/security` row:

```
| `/security [scope \| --staged]` | security-reviewer | Audit the current changes, staged changes or a path; `--staged` also writes the review stamp. |
| `/clean [path]` | clean-code | Clean changed files or a path without changing behaviour. |
| `/api-docs <path> \| --changed` | api-documenter | Document an HTTP API into `.harness/api/`. |
```

docs/AGENT-SPECIALIZATION.md, change "Seven subagents" to "Nine subagents", replace the
security-reviewer row and add two rows:

```
| security-reviewer | opus | Read, Grep, Glob, Bash, Write | Audits a diff, staged changes or path against the project's threat model; writes a report and the security part of the review stamp. |
| clean-code | sonnet | Read, Grep, Glob, Bash, Edit | Removes dead code, duplication and leftovers one refactor at a time, with tests before and after. |
| api-documenter | sonnet | Read, Grep, Glob, Write | Writes OpenAPI 3.1, endpoint pages, TypeScript types and a breaking-change log from the code. |
```

config/harness-relevance.json, add under "agents" so the prompt hook can name the new agents:

```
    "clean-code": {
      "tags": ["cleanup", "dead", "unused", "duplication", "lint", "tidy"],
      "weight": 0.7,
      "priority": "medium"
    },
    "api-documenter": {
      "tags": ["api", "openapi", "swagger", "endpoint", "route", "schema"],
      "weight": 0.7,
      "priority": "medium"
    }
```

config/routing-config.json, add under the agents map:

```
    "clean-code": {"complexity": "medium", "suggested_model": "sonnet", "min_tokens": 1000, "max_tokens": 6000},
    "api-documenter": {"complexity": "medium", "suggested_model": "sonnet", "min_tokens": 2000, "max_tokens": 8000}
```
