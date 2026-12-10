#!/bin/bash
# pre-commit-review.sh - Claude Code PreToolUse hook for Bash.
#
# Holds back a Bash command that may write a commit the commit gate would block: an open
# critical or high security finding in the review stamp for what it commits or in the review
# ledger (engine/review.py), a secret, or an unresolved conflict marker. It reads the command
# for git commit and its aliases, for other git commands that write commits or move branches
# without the pre-commit hook (merge, cherry-pick, stash, commit-tree, update-ref, rebase,
# worktree add...), and for anything that may run git where it cannot be read (eval, sh -c
# "$x", a pipe into a shell, a variable as the program, xargs, inline code). Only those run the
# gate, on every repository the command may reach; everything else costs no more than reading
# the command. Skipping the git hook (--no-verify, core.hooksPath, AI_HYGIENE_SKIP=1) changes
# nothing here. It also holds back what only the owner decides: harness review --accept, the
# ledger file, harness trust, harness-exclude and harness.off. A missing, stale or malformed
# stamp with nothing open is only a note. Exit 2 stops the command and hands the reason to
# Claude, which can fix what is listed or run /precommit and try again.
#
# No python3 or no engine lets the command run (the git hook still checks commits). An error of
# its own lets a plain git commit run, since the git hook still sees it, and holds back a command
# that may commit without it. Errors are logged to ~/.ai-rules/logs/pre-commit-review.log. Repos
# in ~/.ai-rules/harness-exclude are never gated; a .harness-skip of your own (untracked, or in a
# repo you trust) or the engine switched off keeps only the blocks.

# Only absolute PATH entries: an empty or relative one could pick up a program from the repo.
_p=""; _ifs="$IFS"; IFS=:
for _d in $PATH; do case "$_d" in /*) _p="${_p:+$_p:}$_d" ;; esac; done
IFS="$_ifs"; PATH="${_p:-/usr/bin:/bin}"; export PATH

SHARED="${AI_RULES_HOME:-$HOME/.ai-rules}"
[ -f "$SHARED/engine/review.py" ] || exit 0
command -v python3 >/dev/null 2>&1 || exit 0

# Hooks start in the project folder, which may hold look-alike programs and modules: leave it,
# and run Python isolated (-I) so nothing is imported from there. The hook input stays on stdin.
HOOK_CWD="$PWD"
cd / 2>/dev/null || exit 0
HOOK_CWD="$HOOK_CWD" python3 -I -c '
import json, os, sys, time, traceback
sys.path.insert(0, sys.argv[1])
try:
    from engine import review
except Exception:
    try:
        os.makedirs(os.path.join(sys.argv[1], "logs"), exist_ok=True)
        with open(os.path.join(sys.argv[1], "logs", "pre-commit-review.log"), "a") as fh:
            fh.write(json.dumps({"event": "import-error", "error": traceback.format_exc(),
                                 "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}) + "\n")
    except OSError:
        pass
    sys.exit(0)
sys.exit(review.hook(sys.stdin, os.environ.get("HOOK_CWD")))
' "$SHARED"
[ $? -eq 2 ] && exit 2
exit 0
