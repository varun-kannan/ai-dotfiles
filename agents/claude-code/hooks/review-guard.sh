#!/bin/bash
# review-guard.sh - Claude Code hook for the commit gate's own files and records.
#
# PreToolUse on Write, Edit and NotebookEdit: holds back a change to a file only the owner makes
# (the review ledger and the gate's files in a git folder, ~/.ai-rules/harness-exclude, trusted,
# harness.off and ~/.ai-rules/data). The Bash hook never sees these tools, so without this a
# Write call could clear the ledger or exclude a repository.
# PostToolUse on Write and Edit: a review stamp written under .harness/reviews goes into the
# review ledger at once, before anything can delete it.
# SessionStart, Stop and SessionEnd: records what harness-exclude and trusted hold when a
# session starts, so the gate ignores lines a session adds for itself (engine/review.py
# confirmed_lines), and reads the review stamps into the ledger.
# A guardrail, not a wall: a program run as the user can still write any of these files; the
# git reference-transaction and pre-push hooks and CI are the backstop.

# Only absolute PATH entries: an empty or relative one could pick up a program from the repo.
_p=""; _ifs="$IFS"; IFS=:
for _d in $PATH; do case "$_d" in /*) _p="${_p:+$_p:}$_d" ;; esac; done
IFS="$_ifs"; PATH="${_p:-/usr/bin:/bin}"; export PATH

SHARED="${AI_RULES_HOME:-$HOME/.ai-rules}"
[ -f "$SHARED/engine/review.py" ] || exit 0
command -v python3 >/dev/null 2>&1 || exit 0
input="$(cat)"
# Most Write and Edit calls touch none of this: those go on without Python. A file that is a
# symbolic link may lead anywhere, so it gets the full look.
case "$input" in
  *'"PreToolUse"'*)
    file=""
    if [[ "$input" =~ \"(file_path|notebook_path)\"[[:space:]]*:[[:space:]]*\"([^\"]*)\" ]]; then file="${BASH_REMATCH[2]}"; fi
    case "$input" in
      *ai-rules*|*ai-dotfiles-*|*harness-exclude*|*trusted*|*harness.off*) ;;
      *) [ -n "$file" ] && [ ! -L "$file" ] && exit 0 ;;
    esac ;;
  *'"PostToolUse"'*)
    case "$input" in *.harness/reviews/*) ;; *) exit 0 ;; esac ;;
esac
cd / 2>/dev/null || exit 0
python3 -I -c '
import json, os, sys, time, traceback
sys.path.insert(0, sys.argv[1])
try:
    from engine import review
except Exception:
    sys.exit(0)
sys.exit(review.event_hook(sys.stdin))
' "$SHARED" <<HOOKINPUT
$input
HOOKINPUT
[ $? -eq 2 ] && exit 2
exit 0
