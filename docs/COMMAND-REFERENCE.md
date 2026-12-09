# Command reference

Slash commands are installed to `~/.claude/commands/` for Claude Code. Each one hands the request to a subagent.

| Command | Subagent | Use |
|---|---|---|
| `/plan <task>` | planner | Plan before coding. No edits. |
| `/review [scope]` | code-reviewer | Review the current diff or a given path. |
| `/test <target>` | tester | Write or repair tests for a behavior or bug. |
| `/security [path \| ref \| --staged]` | security-reviewer | Audit the current changes, staged changes or a path; `--staged` also writes the security part of the review stamp. |
| `/design <what>` | architect | Design or extend a system one decision at a time; options A to D, you pick. |
| `/architecture <question>` | architect | Same flow as /design. |
| `/scope [facts or stage]` | architect | Update the profile, stage and growth plan; list decisions that no longer fit. |
| `/explain-architecture [area]` | architect | Top-down explanation with diagrams, strengths and next-stage risks. |
| `/qc [path]` | qc-analyst | Test cases for staged changes or a path: pass, fail and error, rare. |
| `/optimize <target>` | performance-optimizer | Measure and fix a slow path. |
| `/docs <target>` | documentation-guide | Update docs to match the code. |
| `/clean [path]` | clean-code | Clean changed files or a path without changing behaviour. |
| `/api-docs <path> \| --changed` | api-documenter | Document an HTTP API into `.harness/api/`. |
| `/precommit [note]` | qc-analyst, then security-reviewer | Review the staged changes and write the review stamp the commit gate reads. |
| `/context <area or query> \| full` | none | Run `harness context` and read the project notes it points to. |

`/context <area or query>` runs `harness context` for that area or query and reads the sections it points to. `/context full` lists every indexed section with its size and reads the files.

`/precommit` writes `.harness/reviews/<fingerprint>.json`. A commit is blocked only by open high or critical security findings in that stamp, unresolved conflict markers and secrets, plus the existing hygiene blocks; a missing or stale review only warns. Claude Code's own commit hook applies the same rule (see `docs/ENGINE.md`, Pre-commit review).

Each command's source is in `commands/`. Other vendors do not get these commands.
