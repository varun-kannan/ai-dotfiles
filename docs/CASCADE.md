# Cascade: base rules, then the project

The base layer is machine-wide and lives in `~/.ai-rules/`. A project adds its own layer on top. Where they conflict, the project wins. Where a project has nothing, the base applies.

## Layers

| Layer | Where | Set by |
|---|---|---|
| Base rules | `~/.claude/CLAUDE.md`, `~/.codex/AGENTS.md`, `~/.gemini/GEMINI.md`, `~/.config/opencode/AGENTS.md`; source copy `~/.ai-rules/RULES.md` | `install.sh` |
| Domain rules | `~/.ai-rules/rules/domains/*.md` | `install.sh`; selected per task by the loader |
| Project rules and memory | In a folder without git, or a git repo you trusted with `harness trust`: `AGENTS.md` (generated block plus your own text), `.harness/context.md`, `.claude/rules/<area>.md` and `.harness/memory/bank/`. In any other git repo: `.harness/AGENTS.md`, `.harness/context.md` and area rules that can be hidden, untracked | the engine, automatically; fieldbook only in trusted repos |
| Project overrides | `.harness/config.json` (`tier`, `exclude`, `pin`, `commit_gate`) | you, optional |

## How each tool reaches the base

- Claude Code loads the global `CLAUDE.md` and the project `CLAUDE.md` together. The engine adds `@AGENTS.md` and `@.harness/context.md` imports to the project `CLAUDE.md`, or in an untrusted repo `@.harness/AGENTS.md` and `@.harness/context.md` to the untracked `CLAUDE.local.md`. Area rules in `.claude/rules/` load only when Claude reads a file under their `paths:`.
- OpenCode: per the OpenCode docs as recorded in `agents/opencode/agent.env`, a project `AGENTS.md` takes priority and the global file is not loaded in that project. Because of this, the engine's block in the project `AGENTS.md` names `~/.ai-rules/RULES.md`.
- Other tools: not verified here. The `AGENTS.md` block is the common path, so any tool that reads `AGENTS.md` is told where the base rules are and to read `.harness/context.md`.

The block sits between `<!-- BEGIN ai-dotfiles:harness -->` and `<!-- END ai-dotfiles:harness -->`. Fieldbook's `sync` only rewrites its own blocks, so ours is left alone. In an untrusted repo other tools do not see the block, because it is not in `AGENTS.md`.

## Enforced and asked

- Asked: the base rules, the generated block, the project index and the area rules. Tools follow them as instructions.
- Added by the session hooks (Claude Code only): a summary of what changed since the last session, a request to record progress after a turn that changed files, and a brief for each subagent.
- Added by the prompt hook (Claude Code only), when the decision engine judges it useful: a short note naming rules, skills, subagents or memory this prompt's words point to and that were not named earlier in the session.
- Enforced: the write hooks, which act on files Claude Code writes with its Write, Edit and NotebookEdit tools (not through the Bash tool), and the git hooks, which act on commits whatever the tool. The review gate is part of this: in Claude Code and in the git pre-commit hook, a commit is blocked on open critical or high security findings in the stamp, or in the newest stamp on files still staged when the staged changes moved since the review, on unresolved conflict markers and secrets, plus its existing hygiene blocks. A missing or stale review with nothing open only warns.

## Calibration

The base rules load in every session in every tool. They are kept to a core of about 1,800 tokens; the long sections live in `~/.ai-rules/rules/detail/` and load only when the core points to them. `harness doctor` checks the core, the project files (with `.harness/context.md` inside them), each area rule, the session summary, the subagent brief and the descriptions against `config/harness-budgets.json`.
