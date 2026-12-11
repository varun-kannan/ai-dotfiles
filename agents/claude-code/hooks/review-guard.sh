#!/bin/bash
# review-guard.sh - Claude Code hook for the commit gate's own files and records.
#
# PreToolUse on Write, Edit and NotebookEdit: holds back a change to a file only the owner makes
# (anything under ~/.ai-rules, Claude Code's settings, hooks, agents and commands, the shell
# startup files, ~/.git-templates, the global and XDG git config, and a git folder's config, hooks
# and the gate's records there), a project settings change that turns the guards off, and text
# git would read as config that runs a program. The Bash hook never sees these tools, so without
# this a Write call could clear the ledger, turn the git hooks off or exclude a repository. Every
# call goes to the engine: the file system, not a reading of the path here, decides which file
# a name reaches (case folding, links, JSON escapes).
# PreToolUse on MCP tools that run a command in a terminal: holds them back.
# ConfigChange on project and local settings: blocks a reload that turns the guards off.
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
IFS="$_ifs"; PATH="${_p:-/usr/bin:/bin}"
# System folders come first: a user-writable folder such as /opt/homebrew/bin must not decide
# which python3 judges the call.
PATH="/usr/bin:/bin:/usr/sbin:/sbin:$PATH"; export PATH

SHARED="${AI_RULES_HOME:-$HOME/.ai-rules}"
# A missing engine or python3 holds the call rather than letting it through unchecked: a
# session that points AI_RULES_HOME at an empty folder, or deletes the engine, gains nothing.
_rec="$SHARED"/data/python
# The installer may record the python3 to use (data/python, an owner file like claude-path);
# without one, the first python3 on the system-first PATH.
PY=""; [ -f "${_rec:-}" ] && PY="$(head -n 1 "$_rec")"
[ -x "$PY" ] || PY="$(command -v python3 2>/dev/null)"
if [ ! -f "$SHARED/engine/review.py" ] || [ ! -x "$PY" ]; then
  echo "The commit gate's engine or python3 is missing, so this call was held. Run ./install.sh again from your ai-dotfiles checkout." >&2
  exit 2
fi
input="$(cat)"
case "$input" in
  *'"PostToolUse"'*)
    # A tool call or reload whose own text says "PostToolUse" (a file of that name) is not skipped.
    case "$input" in *.harness/reviews/*|*'"PreToolUse"'*|*'"ConfigChange"'*) ;; *) exit 0 ;; esac ;;
esac
cd / 2>/dev/null || exit 0
"$PY" -I -c '
import json, os, sys, time, traceback
sys.path.insert(0, sys.argv[1])
try:
    from engine import review
except Exception:
    sys.exit(1)
sys.exit(review.event_hook(sys.stdin))
' "$SHARED" <<HOOKINPUT
$input
HOOKINPUT
rc=$?
[ $rc -eq 0 ] && exit 0
# A failure while judging a tool call or a settings reload holds it; elsewhere it is ignored.
case "$input" in *'"PreToolUse"'*|*'"ConfigChange"'*) exit 2 ;; esac
exit 0
