#!/bin/bash
# pre-commit-review.sh - Claude Code PreToolUse hook for Bash.
#
# Holds back a `git commit` that Claude runs while open critical or high security findings are
# on record for it: in the review stamp for what it commits (.harness/reviews/<fingerprint>.json,
# written by /precommit or `harness review`) or, without a valid stamp for that, in the newest
# stamp on files still staged. A missing, stale or malformed stamp with nothing open is only a
# note. Exit 2 stops the command and hands the reason to Claude, which can fix the findings or
# run /precommit and try again.
#
# A review gate that breaks must not stop all work, so it fails open: no python3, no engine,
# hook input it cannot read, or any error of its own lets the command run. Errors are logged
# to ~/.ai-rules/logs/pre-commit-review.log. Repos in ~/.ai-rules/harness-exclude or with a
# .harness-skip file of your own (untracked, or in a repo you trust), and an engine switched
# off, are never gated.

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
