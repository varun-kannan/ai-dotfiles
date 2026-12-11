#!/bin/bash
# pre-commit-review.sh - Claude Code PreToolUse hook for Bash.
#
# Holds back a Bash command that may write a commit the commit gate would block: an open
# critical or high security finding in the review stamp for what it commits or in the review
# ledger (engine/review.py), a secret, or an unresolved conflict marker. It reads the command
# for git commit and its aliases, for other git commands that write commits or move branches
# without the pre-commit hook (merge, cherry-pick, commit-tree, update-ref, rebase,
# worktree add...), and for anything that may run git where it cannot be read (eval, sh -c
# "$x", a pipe into a shell, a variable as the program, xargs, inline code). Only those run the
# gate, on every repository the command may reach; everything else costs no more than reading
# the command. Skipping the git hook (--no-verify, core.hooksPath, AI_HYGIENE_SKIP=1) changes
# nothing here. It also holds back what only the owner decides: harness review --accept, the
# ledger file, harness trust, harness-exclude and harness.off, any setting that moves git's
# hooks (core.hooksPath, --template, init.templateDir) or names a program git runs (core.pager,
# diff.external, a filter), AI_RULES_HOME, writes to the owner's setup (~/.ai-rules, Claude
# Code's settings and hooks, ~/.git-templates, the global git config) or to a git folder's config
# and hooks, a commit in the ai-dotfiles checkout the engine was installed from, and opening a
# real terminal (open of a .command file, osascript). For
# update-ref, reset, merge, cherry-pick, rebase, checkout -B and branch -f it judges the commits
# the branch is moved to, as the reference-transaction hook will. A missing, stale or malformed
# stamp with nothing open is only a note. Exit 2 stops the command and hands the reason to
# Claude, which can fix what is listed or run /precommit and try again.
#
# No python3 or no engine holds the command. An error of
# its own, or running out of time, holds the command back, and the hook entry in settings.json
# blocks when the hook itself fails. Errors are logged to ~/.ai-rules/logs/pre-commit-review.log.
# Repos in ~/.ai-rules/harness-exclude are never gated, short of a change to the owner's setup; a
# .harness-skip of your own (untracked, or in a repo you trust) or the engine switched off keeps
# only the blocks.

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

# Python decides by default. Two kinds of command skip it, as Claude wrote them in plain words
# (no quote, backslash, variable, substitution, glob, home folder, history or input redirect):
# - simple commands joined by ; && || | whose programs only read, print or make folders, with
#   no word that names git, the gate or the owner's setup. Every program that may run another
#   (a shell, an editor, an interpreter, a task runner, a script by its path) goes to Python.
# - one git command that reads, stages, switches branch or fetches into remote-tracking refs:
#   git's own commands cannot be aliased, a program git runs from config (a pager, a filter,
#   an external diff) is the owner's to set (engine/review.py holds the setting), and none
#   writes a commit or moves a branch. Options that write a file (--output), run a program
#   (grep -O, fetch --upload-pack) or move a branch (checkout -B) go to Python.
input="$(cat)"
quick=0
if [[ "$input" =~ \"command\"[[:space:]]*:[[:space:]]*\"([^\"\\]*)\" ]]; then
  cmd="${BASH_REMATCH[1]}"
  case "$cmd" in
    git[[:space:]]*)
      if [[ "$cmd" =~ ^git[[:space:]]+(status|log|diff|show|blame|ls-files|ls-tree|rev-parse|shortlog|describe|grep|reflog|whatchanged|count-objects|add|checkout|switch|fetch|branch[[:space:]]+(-v|-vv|-a|-r|--list|--show-current)|remote[[:space:]]+-v|stash[[:space:]]+list)(([[:space:]]+[A-Za-z0-9_./:=@^~%+,-]+)*)[[:space:]]*$ ]]; then
        sub="${BASH_REMATCH[1]}" args=" ${BASH_REMATCH[3]} "
        quick=1
        case "$args" in *' --ou'*|*' --op'*) quick=0 ;; esac
        [[ "$args" =~ [[:space:]]-[A-Za-z0-9]*O ]] && quick=0
        case "$sub" in
          checkout|switch) case "$args" in *' -B'*|*' -C'*|*' --force-c'*) quick=0 ;; esac ;;
          fetch) case "$args" in *:*|*' -u'*|*' --u'*|*' . '*|*' ./ '*) quick=0 ;; esac ;;
        esac
      fi ;;
    *[\'\$\`\(\)\{\}\<\*\?\[\~\!\#]*) ;;
    *)
      # Letter case is ignored: on a case-insensitive volume .GIT/HOOKS is .git/hooks.
      shopt -s nocasematch
      case "$cmd" in
        *git*|*commit*|*harness*|*allow-secret*|*ai-rules*|*ai-dotfiles*|*ledger*|*review*|*AI_*|*CDPATH*|\
        *.claude*|*hooks*|*config*|*template*|*Terminal*|*.command*) ;;
        *)
          shopt -u nocasematch
          quick=1
          # Output goes only to a plain file in this folder: a path or a dot file (a shell's
          # start-up file) is the owner's to judge.
          out="$cmd "
          [[ "${out//>\/dev\/null /}" =~ \>[[:space:]]*(\.|[^[:space:]]*/) ]] && quick=0
          # 2>&1 joins two outputs; any other & ; | starts a command whose program is checked.
          IFS=$'\n' read -r -d '' -a parts < <(printf '%s' "${cmd//>&/>}" | tr ';&|' '\n\n\n'; printf '\0')
          for part in "${parts[@]}"; do
            read -r first _ <<< "$part"
            case "$first" in
              ''|ls|cat|head|tail|wc|pwd|echo|printf|grep|egrep|fgrep|cut|tr|uniq|nl|basename|dirname|realpath|\
              readlink|stat|file|du|df|date|which|whoami|id|uname|hostname|true|false|sleep|cd|mkdir|touch|tree|jq) ;;
              *) quick=0; break ;;
            esac
          done ;;
      esac
      shopt -u nocasematch ;;
  esac
fi
[ "$quick" = 1 ] && exit 0

# Hooks start in the project folder, which may hold look-alike programs and modules: leave it,
# and run Python isolated (-I) so nothing is imported from there. The hook input stays on stdin.
HOOK_CWD="$PWD"
cd / 2>/dev/null || exit 0
HOOK_CWD="$HOOK_CWD" "$PY" -I -c '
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
' "$SHARED" <<EOF
$input
EOF
[ $? -eq 2 ] && exit 2
exit 0
