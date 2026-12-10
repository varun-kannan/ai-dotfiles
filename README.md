# ai-dotfiles

One set of rules, skills and enforcement hooks for every AI coding agent on a
machine. Write the rules once, and each installed agent gets them in the file it
actually reads. A git layer blocks bad output from any tool, including ones
with no config at all.

Clone the repository, then from its root:

```bash
./install.sh
./install.sh --existing-repos ~/code    # optional: hook repos you already have
```

The installer is idempotent. Edit anything, run it again.

## Layout

```
rules/
  RULES.md                  the single source of truth
  paste-into-chat-ui.txt    condensed rules for ChatGPT / Claude app settings
  domains/                  per-domain rules: security, testing, nodejs, python, java, kotlin
  detail/                   long sections of RULES.md, loaded only when the core points to them
agents/
  app-setup.sh              shared by the chat apps below
  definitions/              ten subagents, installed to ~/.claude/agents
  claude-code/              agent.env, setup.sh, hooks/
  codex/                    agent.env
  gemini-cli/               agent.env (installed even before Gemini CLI is)
  opencode/                 agent.env (installed even before OpenCode is)
  cursor/                   agent.env, setup.sh (prints the paste step)
  hermes/                   agent.env (skills only)
  devin/                    agent.env, setup.sh (repo AGENTS.md, written by the engine)
  chatgpt-app/              agent.env, setup.sh (prints the paste step; keeps a local copy)
  claude-app/               agent.env, setup.sh (prints the paste step)
commands/                   15 slash commands, installed to ~/.claude/commands
skills/                     23 skills, one folder each with SKILL.md
config/                     token budgets, relevance, decisions, project rules (JSON)
engine/                     project engine: detection, safe file and git access, decisions, generation, doctor
shell/                      zsh cd trigger
tests/                      engine, hook, CLI and installer tests
bin/                        only these six are installed
  commit-gate               pre-commit checks that block: secrets, merge conflict markers, open high review findings
  content-hygiene           scanner: hidden text, invisible chars, placeholders, scaffolding, acrostics, prose tells
  check-deps                imports not declared in the project manifest
  context-manager.py        picks which agents, skills and rules fit a task and tier budget
  gate-excluded             fast answer for the git hooks: is this repository in harness-exclude
  harness                   project engine CLI: status, doctor, tokens, trust, untrust, init, remove, plan, review, eval, learn, context
hooks/git/
  pre-commit                blocks hygiene violations, secrets and conflict markers in the staged content
  commit-msg                strips AI attribution trailers
  pre-applypatch,
  applypatch-msg            hand git am patches to our pre-commit and commit-msg, when those are ours
  post-checkout, post-merge keep a project's setup current after clone, checkout and pull
install.sh
INSTALL.md                  detail: layers, verification, limitations
docs/                       engine, cascade, skill placement, agent roles, command reference, engine plan
```

## Harness layer

Subagents and slash commands work in Claude Code. Each subagent has one job, a
tool list and a model; each slash command hands the request to one of them.

| Command | Subagent |
|---|---|
| `/plan` | planner |
| `/review` | code-reviewer |
| `/test` | tester |
| `/security` | security-reviewer |
| `/design`, `/architecture` | architect |
| `/scope` | architect |
| `/explain-architecture` | architect |
| `/qc` | qc-analyst |
| `/optimize` | performance-optimizer |
| `/docs` | documentation-guide |
| `/clean` | clean-code |
| `/api-docs` | api-documenter |
| `/precommit` | qc-analyst, then security-reviewer; writes the review stamp |
| `/context` | none; runs `harness context` and reads the sections it points to |

The architect owns a project's `.harness/profile.md` (purpose, stage, requirements
marked stated or inferred, growth plan), its design decisions and
`.harness/architecture/overview.md`. It presents each decision as options A to D
with cost, operational load, lock-in and where each breaks at the project's scale,
waits for your pick, and appends the decision with its rejected options to
`.harness/memory/bank/04-decisions.md`. It never writes source code.

The qc-analyst writes the test cases for a change in a fixed order (pass, then fail
and error, then rare) to `.harness/qc/<date>-<slug>.md`, pulling rare cases from the
rare-case-catalogue skill. `/qc` then hands the automatable cases to the tester.

`/security` fits its checks to `.harness/profile.md` (card data checks for a payments
project, none of the server checks for a static site), writes a dated report to
`.harness/security/`, and with `--staged` writes the security part of the review stamp in
`.harness/reviews/`. Only open critical or high findings block a commit, so the agent
reserves those levels for issues it can trace to an exploit. `/clean` cleans the changed
files, or a path you name, one refactor at a time with the tests run before and after.
`/api-docs <path>` or `/api-docs --changed` writes an OpenAPI 3.1 file, endpoint pages,
TypeScript types and a breaking-change log to `.harness/api/`.

Before a commit, `/precommit` (or `harness review` from a terminal or IDE) reviews the
staged changes and writes `.harness/reviews/<fingerprint>.json`. The git pre-commit
hook blocks a commit only on open critical or high security findings, unresolved conflict
markers and secrets, plus its existing hygiene blocks. Every open critical or high finding
the engine sees is copied to a review ledger inside `.git`, so editing, deleting or moving
the stamp lifts nothing: a finding blocks while its file (or the same content under another
name) is staged, until a later review of that file no longer lists it or you accept the risk
in a terminal with `harness review --accept ID`. A missing or out-of-date review with nothing
open only warns. In Claude Code, a separate hook runs the same checks, secrets and conflict
markers included, before any Bash command that may write a commit: `git commit` in any form
(`--no-verify` included), merges, cherry-picks, stash, `commit-tree`, `update-ref`, rebase,
what a push sends, and anything it cannot read, such as `eval`, `sh -c "$x"` or a pipe into a
shell. It holds the command only when a check would block. Any visible way to move git's hooks
(`core.hooksPath`, config includes, `GIT_CONFIG_*`, `HOME` for git, `git push --no-verify`) is
held outright, with variables set earlier in the same command filled in. Where the effective
hooks path skips the engine's pre-commit, it judges commits and pushes itself and holds only a
real finding. Behind it, the git
`reference-transaction` hook checks every branch update for secrets, conflict markers and
open ledger findings, `--no-verify` included, and `pre-push` checks again before commits leave
the machine. Content from upstream gets no exemption: a fetch is free, and what it brought is
checked when it lands on a branch, so a pull whose history holds a fixture that looks like a
secret stops until you run it with `AI_GATE_BYPASS=1` in a terminal. A clone's own updates
pass. Only `AI_GATE_BYPASS=1`, typed by you for one command, skips these hooks. A program that
runs as you can still set a hooks override inside its own code or write inside `.git`, so CI
remains the backstop.
`harness review` runs only in a
repository you trust, without the repository's Claude Code settings, MCP servers or agents.

`harness context QUERY|AREA|--full|--build|--eval` finds the `.harness/` sections a
prompt or area needs, from a local index. Like the prompt hook, it works only in a repository
you trust or a folder the engine saw empty first. The prompt hook runs it in shadow mode (log
only) until you switch it on; see `docs/ENGINE.md`. `/context <area or query> | full`
runs it from a session.

Every project is set up automatically: open a Claude Code session in it, `cd` into it,
or clone it. The engine writes a capped block with the stack and detected frameworks,
brief `packages/*` stacks, Python console scripts, the project's own commands and do's and
don'ts, logs its changes to `.harness/CHANGELOG.md`, and regenerates when
the project changes. In a folder without git the block goes into `AGENTS.md`. A git repo
gets the same once you run `harness trust` in it, when the engine set the folder up
before it had git, or when its first clone checkout matches an account listed in
`~/.ai-rules/trusted-owners`; fieldbook memory is then added in `.harness/memory/` if the
fieldbook binary is installed. Beside the block the engine keeps `.harness/context.md`, a
short index (recent decisions, pitfalls, commands and where to look, at most 700 tokens)
that `CLAUDE.md` imports, and `.claude/rules/<area>.md` for the api, data, tests, ui,
workers and infra folders the memory says something about, each loaded only when Claude
reads a file there. `.harness/README.md` explains the folder. In every other git repo
nothing tracked is touched: the block goes into `.harness/AGENTS.md`, loaded through
`CLAUDE.local.md`, both hidden from git. The engine
does not guess whose a repo is, because commit authors can be forged. Home, container
folders, `~/.ai-rules/harness-exclude` (with the worktrees and submodules of a listed
repo) and `.harness-skip` are left alone. `harness
status`, `harness status --all`, `harness init --all`, `harness doctor` and `harness remove`
are for looking and overriding. Git hooks run a kept `<hook>.local` first, then do nothing
in an excluded repository. Doctor and SessionStart warn when husky, lefthook, pre-commit or another
hooks path replaces the repo's engine pre-commit without calling it; there the Claude Code hook
judges commits and pushes itself and holds only a real finding. `git send-pack` and
`git http-push` run no git hook: the Claude Code hook judges what they send, and in a terminal
only CI catches them. Details:
`docs/ENGINE.md`.

In Claude Code a session starts with a short summary of what changed since the last one
(branch, uncommitted files, new commits and dependencies, decisions recorded, stale memory
sections), and nothing when nothing changed. After a turn that changed files, if no task log
or memory file was written in the last 30 minutes, Claude is asked once to record progress,
decisions and pitfalls; compaction carries the same request. Each subagent starts with a
brief: stack, commands, the area being worked on, and the memory that fits its job.

In Claude Code the prompt hook can suggest a model and an effort level once per
conversation: on the first prompt, or on one of the first three when the kind of task
moves to another tier. A prompt that hands work to a subagent can get its own note later.
It can also name rules, skills or memory a prompt points to. Both are gated by the
decision engine, which logs each choice and recalibrates from what happened next. It
suggests only; it does not switch models. `touch ~/.ai-rules/router.off` turns the notes
off and leaves project setup running.

See `docs/` for the placement policy, agent roles, command reference and the base/project cascade.

## Adding an agent

Create `agents/<name>/agent.env`:

```bash
DETECT="$HOME/.mytool"               # skipped when this path is missing; "" installs always
RULES_FILE="$HOME/.mytool/AGENTS.md" # where the tool reads global instructions
RULES_TITLE="AGENTS.md"
SKILLS_DIR=""                        # set only if the tool loads SKILL.md folders
```

Anything more than rules and skills (hooks, settings) goes in
`agents/<name>/setup.sh`, which the installer runs with `AGENT_DIR` set. See
`agents/claude-code/setup.sh`.

For a tool whose instructions live in account settings rather than a file, leave
`RULES_FILE` empty, set `APP_NAME` and `APP_SETTINGS`, and point `setup.sh` at
`agents/app-setup.sh`, as `claude-app/` does. The installer then prints what to
paste and where.

Check the tool's documentation for the real global instructions path before
adding it. A rules file in a location the tool never reads does nothing.

## Adding a skill

Put a folder with a `SKILL.md` under `skills/`. The frontmatter `name` must equal
the folder name. The installer copies every skill into each agent that has a
`SKILLS_DIR`. Reference material goes in the skill's own folder, and `SKILL.md`
should tell the agent which file to read for which question.

To make the loader select a skill, add it to `config/skill-metadata.json` and
`config/harness-relevance.json`. Without the second entry it is never chosen.
`docs/SKILL-PLACEMENT-POLICY.md` has the full steps.

## What is enforced, and what is only asked

| Layer | Covers | Strength |
|---|---|---|
| Rules files | Every configured agent | Instruction; usually followed |
| Claude Code write hooks | Files Claude Code writes with its Write, Edit and NotebookEdit tools (not through the Bash tool) | Blocks the write |
| git `pre-commit` | Ordinary commits and `git am` patches, from any tool; see [installation limits](INSTALL.md#where-each-layer-lets-things-through) | Blocks the commit |
| git `commit-msg` | Commit messages | Removes attribution |

Chat replies are covered by instructions alone. Tested against fresh sessions,
the model follows the verification, honesty and attribution rules, and slips on
prose style (em dashes, negation-reversal framing) and template placeholders in
drafts. The hooks block unfilled template slots and curly quotes used as code; other
typographic characters are a warning.
Prose style in Markdown is reported only when you run the scanner yourself
(`bin/content-hygiene FILE`); the hooks do not block or show it.

Run the scanner's own tests with `bin/content-hygiene --self-test`, the loader's with
`python3 bin/context-manager.py --self-test`, and the engine's with
`python3 -m unittest discover -s tests`.

## Credits

Sections 1 to 4 of `rules/RULES.md` (Think before coding, Simplicity,
Surgical changes, Goal-driven execution) are adapted from
andrej-karpathy-skills. The attribution, verification, security, hygiene and
forensics material, the scanners and the hooks were built on top of that.
