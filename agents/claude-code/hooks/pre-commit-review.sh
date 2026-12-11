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
# ledger file, harness trust, harness-exclude and harness.off, any setting that moves git's
# hooks (core.hooksPath, --template, init.templateDir), writes to the owner's setup (~/.ai-rules,
# Claude Code's settings and hooks, ~/.git-templates, the global git config) or to a git folder's
# config and hooks, and opening a real terminal (open of a .command file, osascript). For
# update-ref, reset, merge, cherry-pick, rebase, checkout -B and branch -f it judges the commits
# the branch is moved to, as the reference-transaction hook will. A missing, stale or malformed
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

# A quick look first, without Python: a command that names no git, no program that can run one
# (a shell, an interpreter, a task runner, a terminal faker), no variable, glob or escape, and
# nothing the owner decides, cannot commit or touch the gate's files, and runs at once. The
# paths and ids around the command in the hook input are left out of the look.
input="$(cat)"
text="$(printf '%s' "$input" | sed -E -e 's/"(transcript_path|cwd|session_id|hook_event_name|permission_mode|tool_use_id|description|tool_name)"[[:space:]]*:[[:space:]]*"([^"\\]|\\.)*"//g' \
  -e 's/"(timeout|run_in_background|dangerouslyDisableSandbox)"[[:space:]]*:[[:space:]]*[^,}]*//g')"
# Letter case is ignored: on a case-insensitive volume .GIT/HOOKS is .git/hooks.
shopt -s nocasematch
case "$text" in
  *git*|*commit*|*harness*|*allow-secret*|*ai-rules*|*ai-dotfiles*|*ledger*|*review*|*AI_GATE*|*AI_HYGIENE*|*GIT_*|*CDPATH*|\
  *'$'*|*'`'*|*'~'*|*'*'*|*'?'*|*'['*|*'\\'*|*'<<'*|*eval*|*source*|*exec*|*xargs*|*parallel*|*hash*|*alias*|\
  *python*|*pypy*|*node*|*deno*|*bun*|*perl*|*ruby*|*php*|*osascript*|*tclsh*|*lua*|*Rscript*|*awk*|*expect*|\
  *swift*|*pwsh*|*groovy*|*script*|*unbuffer*|*tmux*|*screen*|*socat*|*pty*|*bash*|*zsh*|*dash*|*ksh*|*fish*|\
  *'"sh '*|*' sh '*|*' sh"'*|*';sh'*|*'|sh'*|*'&sh'*|*'(sh'*|*'. '*|*'.sh'*|*env*|*sudo*|*doas*|*watch*|*entr*|\
  *find*|*'fd '*|*xcrun*|*rlwrap*|*time*|*nice*|*timeout*|*open*|*.claude*|*Terminal*|*iTerm*|*.command*|*.tool*|\
  *hooks*|*Hooks*|*/config*|*template*|*TEMPLATE*)
    quick=0 ;;
  *) quick=1 ;;
esac
shopt -u nocasematch
# A program run by its path (./deploy, bin/up, /tmp/x), also behind nohup, command and the like,
# may be a script that uploads commits: it gets the full look.
wrap='((nohup|command|exec|builtin|caffeinate|stdbuf|nice|time|timeout|sudo|doas|ionice)[[:space:]]+([^[:space:]]+[[:space:]]+)*)?'
if [[ "$text" =~ (\"command\"[[:space:]]*:[[:space:]]*\"|[\;\&\|\(][[:space:]]*)$wrap[^[:space:]\"\;\&\|]*/ ]]; then quick=0; fi
if [ "$quick" = 1 ]; then
  # A task runner runs steps from a file in the folder; one whose file names git, or a file it
  # includes or runs (by any path: bin/up), gets the full look.
  case "$text" in
    *make*|*npm*|*npx*|*pnpm*|*yarn*|*just*|*rake*|*cargo*|*tox*|*nox*|*invoke*|*poe*|*mise*|*task*)
      cwd=""
      if [[ "$input" =~ \"cwd\"[[:space:]]*:[[:space:]]*\"([^\"]*)\" ]]; then cwd="${BASH_REMATCH[1]}"; fi
      for f in Makefile makefile GNUmakefile package.json justfile Justfile .justfile Rakefile Cargo.toml tox.ini \
               noxfile.py tasks.py pyproject.toml .mise.toml Taskfile.yml Taskfile.yaml; do
        if [ -n "$cwd" ] && [ -f "$cwd/$f" ] && grep -qiE 'git|hook|include|import|make|[.](sh|bash|zsh|py|js|mjs|cjs|ts|rb|pl|mk)\b|[[:alnum:]_.-]/[[:alnum:]_.-]|[$|`]' "$cwd/$f" 2>/dev/null; then quick=0; break; fi
      done
      [ -n "$cwd" ] || quick=0
      # A runner pointed at another folder or file (make -C dir, npm --prefix) reads a file not checked here.
      case "$text" in *' -C'*|*' -f'*|*--prefix*|*--dir*|*--cwd*|*--file*|*/*) quick=0 ;; esac ;;
  esac
fi
# A git command that only reads (status, log, diff...), alone and in plain words, needs no look
# either: git's own commands cannot be aliased, and nothing here writes a commit.
if [ "$quick" = 0 ] && [[ "$text" =~ \"command\"[[:space:]]*:[[:space:]]*\"([^\"\\]*)\" ]]; then
  if [[ "${BASH_REMATCH[1]}" =~ ^git[[:space:]]+(status|log|diff|show|blame|ls-files|ls-tree|rev-parse|shortlog|describe|grep|reflog|whatchanged|count-objects|branch[[:space:]]+(-v|-vv|-a|-r|--list|--show-current)|remote[[:space:]]+-v|stash[[:space:]]+list)([[:space:]]+[A-Za-z0-9_./:=@^~%+,-]+)*[[:space:]]*$ ]]; then
    quick=1
  fi
fi
[ "$quick" = 1 ] && exit 0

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
' "$SHARED" <<EOF
$input
EOF
[ $? -eq 2 ] && exit 2
exit 0
