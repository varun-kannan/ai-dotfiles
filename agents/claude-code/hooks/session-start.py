#!/usr/bin/env python3
"""SessionStart hook: set up or refresh the project, and keep the install current.

On each session start it:
  - remembers the session's model for the prompt hook, and after /clear or
    compaction forgets which items the session was already told about; after
    compaction it also re-checks the engine's import block, since the memory
    files are read again,
  - sets up the project in the working directory, or refreshes it when its stack
    changed, and hands a new or changed block to this session as context,
  - adds a short summary of the project's state (branch, uncommitted files, last task
    log, new decisions, commits and dependencies, stale memory) when any of it changed
    since the last summary for this project,
  - at most hourly, tells the user (not Claude) when the ai-dotfiles checkout has local
    commits on the installed branch that are not installed; it never installs them,
  - at most daily, labels decision outcomes and recalibrates in the background.

~/.ai-rules/harness.off stops all of it. It prints nothing unless a block was
generated or changed or the summary has news, and any failure exits 0 silently.
"""
import os
import sys

# Run isolated (python3 -I): no PYTHONPATH, no user site, and not the current folder on the
# module path, which may be a repository with a file named like a standard module. A start
# without -I (from a #! line or a hook command) restarts once with it.
if not sys.flags.isolated and __name__ == "__main__":
    os.execv(sys.executable, [sys.executable, "-I", os.path.abspath(__file__)] + sys.argv[1:])
import json
import subprocess
import time
from pathlib import Path

SHARED = Path(os.environ.get("AI_RULES_HOME") or Path.home() / ".ai-rules")
UPDATE_CHECK_SECONDS = 3600
LEARN_SECONDS = 86400
LOG_LIMIT = 1_000_000


def _due(name, seconds):
    """True for exactly one caller per interval, even when sessions start together."""
    folder = SHARED / "data"
    folder.mkdir(parents=True, exist_ok=True)
    bucket = int(time.time()) // seconds
    claim = folder / ("%s.%d" % (name, bucket))
    try:
        os.close(os.open(str(claim), os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    except FileExistsError:
        return False
    for old in folder.glob(name + ".*"):
        if old != claim:
            try:
                old.unlink()
            except OSError:
                pass
    return True


def _detached(cmd, log_name):
    path = SHARED / "logs" / log_name
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if path.stat().st_size > LOG_LIMIT:
            path.replace(path.with_name(log_name + ".1"))
    except OSError:
        pass
    with open(path, "a", encoding="utf-8") as log:
        subprocess.Popen(cmd, stdout=log, stderr=log, stdin=subprocess.DEVNULL, start_new_session=True, cwd="/")


def main():
    data = json.load(sys.stdin)
    if not isinstance(data, dict):
        return
    sys.path.insert(0, str(SHARED))
    import engine
    from engine import doctor, generate, session
    if engine.harness_off():
        return

    sid = data.get("session_id")
    if data.get("source") in ("clear", "compact"):
        session.reset(sid)
    if isinstance(data.get("model"), str):
        with session.update(sid) as state:
            state["model"] = data["model"]
            state["model_at"] = int(time.time())
    if data.get("source") == "compact":
        generate.prune_imports(data.get("cwd") if isinstance(data.get("cwd"), str) else os.getcwd())
        return

    notice = None
    try:
        # Only told, never installed: a commit in the checkout may be an agent's, and installing
        # it would replace the hooks that judge that agent. The owner runs ./install.sh.
        if _due("update-check", UPDATE_CHECK_SECONDS):
            src = doctor.source_repo()
            if src is not None and doctor.update_allowed(src):
                notice = ("ai-dotfiles: %s has commits that are not installed. Review them, then run ./install.sh "
                          "there in your terminal." % src)
        if _due("learn", LEARN_SECONDS):
            _detached([sys.executable, str(SHARED / "bin" / "harness"), "learn"], "learn-runs.log")
    except Exception:
        pass

    cwd = data.get("cwd") if isinstance(data.get("cwd"), str) else os.getcwd()
    result = generate.auto(cwd, "session")
    parts = []
    if result.get("action") in ("setup", "updated") and result.get("block"):
        where = ".harness/AGENTS.md (imported by CLAUDE.local.md)" if result.get("mode") == "local" else "AGENTS.md"
        verb = "generated" if result["action"] == "setup" else "updated"
        parts.append("The project harness block in %s was just %s for this project. "
                     "It loads from the file in later sessions. Its current content:\n\n%s" % (where, verb, result["block"]))
        try:
            first = _first_commit_note(result)
        except Exception:
            first = None
        if first:
            parts.append(first)
    try:
        note = _summary(result)
    except Exception:
        note = None
    if note:
        parts.append(note)
    out = {"systemMessage": notice} if notice else {}
    if parts:
        out["hookSpecificOutput"] = {"hookEventName": "SessionStart", "additionalContext": "\n\n".join(parts)}
    if out:
        print(json.dumps(out))


def _first_commit_note(result):
    """One line naming the files just written that a project's first commit would take in, or None."""
    from engine import gitsafe, project
    if result["action"] != "setup" or result.get("mode") != "full":
        return None
    root = Path(result["root"])
    repo = project.enclosing_repo(root)
    if repo is not None:
        head = gitsafe.run(repo, "rev-parse", "-q", "--verify", "HEAD")
        if head is None or head.returncode == 0:
            return None                   # it has commits, or git did not answer
    names = [n for n in ("AGENTS.md", "CLAUDE.md", ".harness/") if os.path.lexists(root / n)]
    names += sorted(".claude/skills/%s/" % p.name for p in root.glob(".claude/skills/project-*"))
    if not names:
        return None
    return ("This project has no commits yet, so a first `git add -A` takes in these files the engine just wrote: "
            "%s. Mention it before that commit." % ", ".join(names))


def _summary(result):
    """A few facts about the project since the last summary, or None when nothing changed."""
    from engine import context, doctor, generate, memory, project
    if result.get("action") not in ("setup", "updated", "current") or not result.get("root"):
        return None
    root = Path(result["root"])
    state = generate._load_state(root)
    if not state.get("setup"):
        return None
    own = generate.owns_memory(root, state)
    trusted = project.enclosing_repo(root) is not None and state.get("mode") == "full"
    fb = None
    if own and state.get("mode") == "full" and memory.fieldbook_store(root) and generate.fieldbook_blocker(root) is None:
        fb = memory.doctor_cached(generate.find_fieldbook(), root)
    previous = dict(state["summary"]) if isinstance(state.get("summary"), dict) else {}
    shown_warning = previous.pop("hook_warning", None)
    text, snap = context.session_summary(root, own, trusted, previous, fb)
    repo = project.enclosing_repo(root)
    warnings = []
    if repo is not None:
        warnings.append(doctor.repo_hook_manager_warning(repo))
        if doctor.repo_hooks(repo)[0] == "stale":
            warnings.append("this repository's git hooks are from an older release; update them with: %s"
                            % doctor.update_hooks_command(repo))
    warning = "; ".join(w for w in warnings if w) or None
    # Said once, then again only when it changes: the same 48 tokens every session teach nothing.
    if warning and warning != shown_warning:
        text = "\n".join(part for part in (text, "Git hook warning: " + warning) if part)
    if warning:
        snap["hook_warning"] = warning
    if snap != state.get("summary"):
        generate.save_summary(root, snap)
    return text


if __name__ == "__main__":
    try:
        main()
    except (Exception, SystemExit):
        pass
    sys.exit(0)
