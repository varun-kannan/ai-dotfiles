#!/usr/bin/env python3
"""Claude Code hook for the turn and session lifecycle: keeps project memory current.

  PostToolUse (Write|Edit|NotebookEdit)  notes in the session's state that files outside .harness/
                                         changed, and when the memory itself was written
  Stop          when this turn changed files and nothing was written to memory or a task log
                in the last 30 minutes, asks Claude to record progress, decisions and pitfalls
  PreCompact    takes lines out of the engine's import block whose file no longer passes its
                check (compaction reads the memory files again), and when the session changed
                files, asks the compaction summary to carry what is not yet recorded, as the
                first next step
  SubagentStart a short brief for the subagent: stack, commands, the area being worked on and
                the memory that fits its job

It never blocks: Stop and PreCompact add text only, and nothing fires on a turn that only
talked. Only the PreCompact import check runs git (ls-files, to see what is tracked).
~/.ai-rules/harness.off, an excluded project and any failure make it exit 0 silently.
"""
import os
import sys

# Run isolated (python3 -I), as the other hooks do: the current folder may be a repository with
# a file named like a standard module.
if not sys.flags.isolated and __name__ == "__main__":
    os.execv(sys.executable, [sys.executable, "-I", os.path.abspath(__file__)] + sys.argv[1:])
import json
import time
from pathlib import Path

SHARED = Path(os.environ.get("AI_RULES_HOME") or Path.home() / ".ai-rules")
RECENT_SECONDS = 1800
MEMORY_PARTS = ("/.harness/memory/", "/.fieldbook/")


def _changed(data, session):
    tool_input = data.get("tool_input") if isinstance(data.get("tool_input"), dict) else {}
    path = tool_input.get("file_path") or tool_input.get("notebook_path")
    if not isinstance(path, str) or not path:
        return
    now = time.time()
    with session.update(data.get("session_id")) as state:
        if any(p in path for p in MEMORY_PARTS) or path.endswith("/.harness/decisions.md"):
            state["memory_at"] = now
            return
        # Review, QC and security reports land under .harness/ too; they record work, they are not it.
        if "/.harness/" in path:
            return
        state["wrote_at"] = now
        state["session_wrote"] = True
        state["recent"] = (state.get("recent", []) + [path])[-5:]


def _project(data):
    """(root, owns memory) for the session's folder, or (None, False) when the engine stays out."""
    from engine import generate, project
    cwd = data.get("cwd") if isinstance(data.get("cwd"), str) else os.getcwd()
    root, _ = project.locate(cwd)
    if root is None or project.is_excluded(root, project.engine_excludes(SHARED), skip_file=False) \
            or generate.skip_file_holds(root):
        return None, False
    return root, generate.owns_memory(root)


def main():
    data = json.load(sys.stdin)
    if not isinstance(data, dict):
        return
    sys.path.insert(0, str(SHARED))
    import engine
    from engine import context, memory, session
    if engine.harness_off():
        return
    event = data.get("hook_event_name")
    sid = data.get("session_id")
    if event == "PostToolUse":
        _changed(data, session)
        tool_input = data.get("tool_input") if isinstance(data.get("tool_input"), dict) else {}
        path = tool_input.get("file_path") or tool_input.get("notebook_path")
        if isinstance(path, str) and "/.harness/" in path:
            from engine import generate
            generate.note_tool_write(path, data.get("tool_name"), tool_input)
        return

    if event == "Stop":
        # A continuation this hook (or another) asked for is the same turn: never ask twice.
        if data.get("stop_hook_active"):
            return
        with session.update(sid) as state:
            wrote = state.get("wrote_at", 0) > state.get("turn_end", 0)
            state["turn_end"] = time.time()
            memory_at = state.get("memory_at", 0)
            nudged_at = state.get("memory_nudged_at", 0)
        if not wrote:
            return
        root, own = _project(data)
        if root is None:
            return
        logged = max(memory_at, memory.newest_log_mtime(root, memory.store(root) if own else None))
        where = context.memory_targets(root, own)
        if where and time.time() - max(logged, nudged_at) > RECENT_SECONDS:
            # Stop takes hookSpecificOutput.additionalContext as feedback: the turn goes on so Claude
            # can act on it, without the error framing of decision "block".
            with session.update(sid) as state:
                state["memory_nudged_at"] = time.time()
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "Stop", "additionalContext": context.stop_note(where)}}))
        return

    if event == "PreCompact":
        from engine import generate
        generate.prune_imports(data.get("cwd") if isinstance(data.get("cwd"), str) else os.getcwd())
        state = session.load(sid)
        if not state.get("session_wrote"):
            return
        root, own = _project(data)
        where = context.memory_targets(root, own) if root is not None else None
        if where:
            # PreCompact output is plain text: Claude Code uses it as instructions for the compaction
            # summary (up to 10,000 characters).
            print(context.compact_note(where))
        return

    if event == "SubagentStart":
        agent = data.get("agent_type")
        root, own = _project(data)
        if root is None or not isinstance(agent, str):
            return
        brief = context.subagent_brief(root, agent, own, session.load(sid).get("recent", []))
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "SubagentStart", "additionalContext": brief}}))


if __name__ == "__main__":
    try:
        main()
    except (Exception, SystemExit):
        pass
    sys.exit(0)
