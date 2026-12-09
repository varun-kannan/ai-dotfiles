# Pending integration steps

Changes the documentation now describes but that live in files the docs job did not edit. Each item lists the exact change. Delete this file when they are done.

## 1. hooks/git/pre-commit: read the review stamp

Add this line after the hygiene block (after the `if [ -n "$report" ]; then ... exit 1; fi` that reports hygiene violations, line 264) and before the advisory `check-deps` section:

```bash
python3 -I -c 'import sys; sys.path.insert(0, sys.argv[1]); from engine.review import stamp_verdict; b, m = stamp_verdict(sys.argv[2]); sys.stderr.write("".join("pre-commit: %s\n" % x for x in m)); sys.exit(3 if b else 0)' "${AI_RULES_HOME:-$HOME/.ai-rules}" "$PWD"; [ $? -eq 3 ] && exit 1
```

Behaviour, checked against `engine/review.py`:

- Exit 3 means blocked, and only that stops the commit. An install without `engine/review.py`, a missing python3 or a crash exits 1 and the commit goes on.
- `stamp_verdict(root)` never raises. It returns `(True, messages)` only for a valid stamp for exactly the staged changes that lists an open critical or high security finding. A missing, stale or malformed stamp is a warning.
- It reads `GIT_INDEX_FILE`, which git sets for the hook, so `git commit -a` and `git commit <paths>` are judged on the index git built for that commit.
- `tests/test_review_gate.py` (`GitHookLine`) runs this exact line as a real pre-commit hook.

## 2. agents/claude-code/setup.sh: install and register the Claude Code hook

Install the script with the others (line 10):

```bash
for f in pre-write-guard.sh post-write-audit.sh prompt-route.py session-start.py pre-commit-review.sh; do
```

Add one row to the registration list (the `for event, matcher, script, timeout in [...]` loop, line 141):

```python
    ("PreToolUse",  "Bash",                    "pre-commit-review.sh", 30),
```

The resulting `~/.claude/settings.json` entry, under `hooks.PreToolUse`:

```json
{
  "matcher": "Bash",
  "hooks": [{"type": "command", "command": "/Users/<you>/.claude/hooks/pre-commit-review.sh", "timeout": 30}]
}
```

Change the final `ok` line (line 194) to name it:

```bash
print("  ok    hooks (write guard, write audit, prompt-route, session-start, pre-commit review), settings.json")
```

The subagent and command copy loops already use globs, so the ten agents and 15 commands need no change there.

## 3. Tests and checks that count hooks

- `tests/test_install.py`, line 52: `len(first["hooks"][event]) == 1` for `PreToolUse` becomes 2 once the Bash group is registered next to the Write, Edit, NotebookEdit group.
- `engine/doctor.py`, line 20: add `"pre-commit-review.sh"` to the `HOOKS` tuple so `harness doctor` checks that it is registered and executable. `docs/ENGINE.md` already says doctor exits 1 when a Claude Code hook is not registered or not executable.
- `tests/test_boundaries.py`, line 646: the tuple of hook names it iterates, if it is meant to cover every installed hook.

## 4. engine/generate.py: context mapper and review stamps

- After it regenerates a project's `.harness/` files, call `mapper.build(root)` so the index is current before the next prompt. The prompt hook already rebuilds incrementally on each prompt, so this only saves the first prompt's re-read.
- In `remove()`: delete `.harness/index/cards.json`, `terms.json` and `.gitignore`, then the folder, before it removes `.harness/`; otherwise `safefs.rmdir` on `.harness` fails once an index exists.
- Keep `.harness/reviews/` out of git, for example by writing `.harness/.gitignore` with `reviews/`. The review fingerprint covers everything staged, so a staged stamp changes the diff it describes and the fingerprint never matches.

## 5. Other open points

- `config/decisions.json`: `decide.learn()` rewrites `~/.ai-rules/data/weights.json` keeping only questions defined in config with `"learn": true`, so a `context_mapper` entry placed there by hand is dropped on the next `harness learn`. Learning the per-kind weights needs either a config entry that `learn()` leaves alone or a separate weights file.
- `agents/claude-code/hooks/prompt-route.py` docstring: mention the context mapper next to the two suggestions.
- Description budget: the repo total of skill, agent and command descriptions must stay within `session.descriptions` (2000) in `config/harness-budgets.json`; `tests/test_architect_qc.py` checks it. The agents-a job measured 1938 estimated tokens with its own additions only, so check the total again with all ten agents and 15 commands.
