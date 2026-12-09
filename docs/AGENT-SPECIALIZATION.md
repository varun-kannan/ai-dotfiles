# Agent specialization

Ten subagents are defined in `agents/definitions/`. Claude Code installs them to `~/.claude/agents/`. Each has a narrow job, a tool list, and a model.

| Agent | Model | Tools | Job |
|---|---|---|---|
| planner | opus | Read, Grep, Glob | Breaks a non-trivial change into verifiable steps. Does not edit. |
| code-reviewer | sonnet | Read, Grep, Glob, Bash | Reviews a diff for correctness, duplication, error handling, and test gaps. |
| security-reviewer | opus | Read, Grep, Glob, Bash, Write | Audits a diff, staged changes or path against the project's threat model; writes a report and the security part of the review stamp. |
| tester | sonnet | Read, Grep, Glob, Bash, Edit, Write | Writes failing tests first, then makes them pass. |
| architect | opus | Read, Grep, Glob, Write, Edit | Owns the project profile, growth plan and design decisions; explains every option and waits for your pick. Writes only under .harness/. |
| qc-analyst | sonnet | Read, Grep, Glob, Bash, Write | Writes test cases for a change (pass, fail and error, rare), a regression list and coverage. Bash is read-only. |
| performance-optimizer | sonnet | Read, Grep, Glob, Bash, Edit | Measures a baseline, changes one thing, re-measures. |
| documentation-guide | sonnet | Read, Grep, Glob, Write, Edit | Updates docs and checks every claim against the code. |
| clean-code | sonnet | Read, Grep, Glob, Bash, Edit | Removes dead code, duplication and leftovers one refactor at a time, with tests before and after. |
| api-documenter | sonnet | Read, Grep, Glob, Write | Writes OpenAPI 3.1, endpoint pages, TypeScript types and a breaking-change log from the code. |

The agent frontmatter sets the model Claude Code uses. `config/routing-config.json` lists the same choices with token ranges for reference; no code reads it.

Agents are not specialized by language. Language rules and skills are chosen by the loader from the project's detected tags.
