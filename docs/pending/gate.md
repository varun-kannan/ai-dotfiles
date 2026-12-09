# Pending: pre-commit review gate

Text and integration steps for files this job does not own. Merge by hand.

New files from this job: `engine/review.py`, `agents/claude-code/hooks/pre-commit-review.sh`,
`commands/precommit.md` (installed by the existing `commands/*.md` glob),
`tests/test_review_gate.py`, and a `review` subcommand in `bin/harness`.

## 1. hooks/git/pre-commit: the stamp reader

Add this one line after the hygiene block (after the `if [ -n "$report" ]; then ... exit 1; fi`
that reports hygiene violations) and before the advisory `check-deps` section:

```bash
python3 -I -c 'import sys; sys.path.insert(0, sys.argv[1]); from engine.review import stamp_verdict; b, m = stamp_verdict(sys.argv[2]); sys.stderr.write("".join("pre-commit: %s\n" % x for x in m)); sys.exit(3 if b else 0)' "${AI_RULES_HOME:-$HOME/.ai-rules}" "$PWD"; [ $? -eq 3 ] && exit 1
```

How it behaves:
- Exit 3 means blocked, and only that stops the commit. An older install without
  `engine/review.py`, a missing python3 or a crash exits 1 and the commit goes on (fail open).
- `stamp_verdict(root)` never raises. It returns `(True, messages)` only for a valid stamp for
  exactly the staged changes that lists an open critical or high security finding. A missing
  stamp, a stale one (for other changes) or a malformed one is a warning.
- It reads `GIT_INDEX_FILE`, which git sets for the hook, so `git commit -a` and
  `git commit <paths>` are judged on the index git built for that commit.
- Excluded repos (harness-exclude, `.harness-skip`) and `harness.off` give no messages; the
  hook already exits earlier for excluded repos.
- `tests/test_review_gate.py` (`GitHookLine`) runs this exact line as a real pre-commit hook.

## 2. agents/claude-code/setup.sh: register the Claude Code hook

Install the script with the others:

```bash
for f in pre-write-guard.sh post-write-audit.sh prompt-route.py session-start.py pre-commit-review.sh; do
```

and add one row to the registration list:

```python
    ("PreToolUse",  "Bash",                    "pre-commit-review.sh", 30),
```

The resulting `~/.claude/settings.json` entry:

```json
{
  "matcher": "Bash",
  "hooks": [{"type": "command", "command": "/Users/<you>/.claude/hooks/pre-commit-review.sh", "timeout": 30}]
}
```

under `hooks.PreToolUse`. Update the final `ok` line of setup.sh to name it, and the test in
the install suite that counts registered hooks, if there is one.

## 3. README.md

In "Harness layer", add a row to the command table:

```
| `/precommit` | qc-analyst, then security-reviewer; writes the review stamp |
```

and after the table:

```
Before a commit, `/precommit` (or `harness review` from a terminal or IDE) reviews the
staged changes and writes `.harness/reviews/<fingerprint>.json`. In Claude Code, a
`git commit` is held back until that stamp exists for exactly what is being committed, and
while it lists an open critical or high security finding. The git pre-commit hook blocks
only on those findings; a missing or out-of-date review is a warning there.
```

## 4. INSTALL.md

In "What gets installed where", Claude Code table, add:

```
| `hooks/pre-commit-review.sh` | PreToolUse on Bash: holds back `git commit` until the staged changes have a review stamp, and while it lists open critical or high findings |
```

and change the `settings.json` row's "The four hooks" to "The five hooks". In "Harness layer",
the commands line becomes eight commands, adding `/precommit`.

In "Verify", after the write hook example:

````
Review gate (in a repo with something staged and no review yet):

```bash
printf '{"tool_name":"Bash","tool_input":{"command":"git commit -m x"},"cwd":"%s"}' "$PWD" \
  | ~/.claude/hooks/pre-commit-review.sh; echo "exit $?"
```

Expect "Commit held back" and exit 2. `harness review --status` prints the fingerprint and
the verdict without running anything.
````

In "Hook behaviour", add:

```
**`pre-commit-review.sh`** acts on `git commit` run through Claude Code's Bash tool, in any
of its forms: with -m, -am, env assignments, `git -C dir`, `git -c k=v`, after `cd` or `&&`,
inside `bash -c`. It does not act on `git commit-tree`, `echo git commit` or a commit message
that mentions one. It computes the fingerprint of what the commit would record (a `git add`
earlier in the same command, `-a` and paths included) and looks for
`.harness/reviews/<fingerprint>.json`. No valid stamp: the command is stopped and Claude is
told to run /precommit. A stamp with open critical or high findings: stopped, with the list.
Another index-changing git command before the commit in the same command (rm, mv, reset,
restore, stash, apply, merge, pull, rebase and similar) is stopped with a request to run it on
its own first, since its effect cannot be replayed in advance. Nothing staged, `--dry-run`,
excluded repos and `harness.off`: no effect. Any error of its own lets the command run and is
logged to `~/.ai-rules/logs/pre-commit-review.log`. `--no-verify` does not get past it; it
only skips git's own hooks.
```

In "Limitations", add:

```
- The review gate does not resolve git aliases (`git ci`), `--pathspec-from-file`, or a
  commit started from a script file. Each git call it makes has a 10 second limit; past that
  it lets the commit run.
- `harness review` runs `claude -p`, which skips Claude Code's workspace trust dialog. Run it
  only in repositories you trust.
```

## 5. docs/ENGINE.md

New section before "Switches":

````
## Pre-commit review

A review stamp records that the staged changes were checked by the qc-analyst and
security-reviewer agents. It lives at `.harness/reviews/<fingerprint>.json`, where the
fingerprint is the sha256 of `git diff --cached --binary --no-color --no-ext-diff`:

```json
{"version": 1, "fingerprint": "<sha256>", "created": "2026-01-31T14:05:00Z",
 "qc": {"status": "done", "report": ".harness/qc/<file>.md", "counts": {"pass": 0, "fail": 0, "rare": 0}},
 "security": {"status": "done", "report": ".harness/security/<file>.md",
              "findings": [{"id": "S1", "severity": "high", "title": "...", "file": "app.py", "line": 3, "status": "open"}]}}
```

`status` is done or skipped; severity is critical, high, medium, low or info; a finding is
open, fixed or accepted. Only an open critical or high finding blocks a commit.

- `/precommit` in Claude Code runs both agents and writes the stamp.
- `harness review [DIR]` does the same from a terminal or IDE through
  `claude -p <prompt> --permission-prompts none --allowedTools <list>`: reads, `git diff`,
  `git log`, `git show`, `git ls-files`, `git status` and `shasum`, subagents, and edits
  under `.harness/` only, so the review cannot change the code it checks. Afterwards it
  checks that the staged changes did not move and validates the stamp; a malformed stamp is
  renamed `<fingerprint>.json.rejected`. Exit 0 ok, 1 blocked or no valid stamp, 2 Claude
  Code missing or without those flags, 3 not a git repository. In an excluded repo, or with
  nothing staged, it does nothing.
- `harness review --status [DIR]` prints the fingerprint, the stamp path and the verdict,
  and runs nothing (exit 1 when the stamp blocks).
- The git pre-commit hook blocks on open critical or high findings and warns on everything
  else, including a missing review.
- The Claude Code hook `pre-commit-review.sh` holds back `git commit` until a valid stamp
  exists for what that commit records.
````

In "Files under ~/.ai-rules", `logs/` row: add `pre-commit-review.log` (errors of the review
gate hook, cut back at about 1 MB) to the list.

## 6. docs/CASCADE.md

In "Enforced and asked", add to the "Enforced" item:

```
and the review gate: in Claude Code a `git commit` waits for a review stamp, and the git
pre-commit hook blocks open critical or high security findings whatever the tool.
```

## Open points for whoever merges

- The fingerprint covers everything staged, `.harness/` included. If `.harness/reviews/` can
  be staged (a trusted repo that commits `.harness/`), `git add -A` after a review puts the
  stamp into the diff it describes, and the fingerprint never matches. The `.harness/`
  layout job should keep `.harness/reviews/` (and probably the review reports) out of git,
  for example with a `.harness/.gitignore` holding `reviews/`.
- `harness review` relies on the qc-analyst agent (another job) and on the security-reviewer
  writing the `security` key. If either is missing, the prompt tells Claude to mark that
  section skipped, which warns but does not block.
- Permission rule names in the `--allowedTools` list (`Edit(.harness/**)`,
  `Write(.harness/**)`, `Bash(git diff:*)`, `Agent`) follow Claude Code's rule syntax as
  documented elsewhere; only the flags themselves were checked against `claude --help`.
