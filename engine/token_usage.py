"""Measured token use per project, read from Claude Code session transcripts.

Transcripts hold prompt and response text. This module reads text only to take its
length; what leaves it is numbers, file names, paths and hook names.

The module is not called engine/tokens.py because engine.tokens is already the chars/4
estimate every other module imports, and importing a submodule of that name would
replace it on the package.
"""
from __future__ import annotations

import datetime
import glob
import json
import os
import re
import statistics
import time
from pathlib import Path

from . import tokens as estimate

INPUT_KEYS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
DAY = 86400
# Files that ended up to this long before the window are still read, so that a session
# resumed from one of them is recognised by the history it copied.
LOOKBACK = 30 * DAY
GROWTH = 0.20
SINCE_RE = re.compile(r"^(\d{1,4})([hdw])$")
UNIT = {"h": 3600, "d": DAY, "w": 7 * DAY}


class Usage(Exception):
    pass


def encode(path):
    """Claude Code names a project's transcript folder after its path, every other character a hyphen."""
    return re.sub(r"[^A-Za-z0-9]", "-", str(path))


def projects_dir():
    return Path.home() / ".claude" / "projects"


def transcript_dirs(root):
    """Transcript folders for a project path, as given and with links resolved (/tmp is /private/tmp)."""
    names = []
    for p in (os.path.abspath(str(root)), os.path.realpath(str(root))):
        if encode(p) not in names:
            names.append(encode(p))
    return [projects_dir() / n for n in names if (projects_dir() / n).is_dir()]


def parse_since(text):
    m = SINCE_RE.match(text or "")
    if not m:
        raise Usage("--since takes a number and h, d or w, for example 7d")
    return int(m.group(1)) * UNIT[m.group(2)]


def parse_date(text):
    try:
        return datetime.datetime.strptime(text, "%Y-%m-%d").timestamp()
    except (TypeError, ValueError):
        raise Usage("--compare takes a date as YYYY-MM-DD")


def _num(v):
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else 0


def _when(o):
    ts = o.get("timestamp")
    if not isinstance(ts, str):
        return None
    try:
        # Python 3.9 reads neither a Z suffix nor fractions other than 3 or 6 digits.
        ts = re.sub(r"\.(\d+)", lambda m: "." + (m.group(1) + "000000")[:6], ts.replace("Z", "+00:00"))
        when = datetime.datetime.fromisoformat(ts)
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=datetime.timezone.utc)
    return when.timestamp()


def _chars(v):
    if isinstance(v, str):
        return len(v)
    if isinstance(v, list):
        return sum(_chars(x) for x in v)
    if isinstance(v, dict):
        return _chars(v.get("text", v.get("content", "")))
    return 0


def _short(path):
    home = str(Path.home())
    return "~" + path[len(home):] if path == home or path.startswith(home + os.sep) else path


def _add(sources, label, chars):
    if chars:
        sources[label] = sources.get(label, 0) + chars


def _attribute(sources, att):
    """Characters an attachment added to the first request, under a label that holds no content."""
    kind = att.get("type")
    if kind == "instructions":
        for f in att.get("files") or []:
            if isinstance(f, dict) and isinstance(f.get("path"), str):
                _add(sources, "rules file " + _short(f["path"]), _chars(f.get("content")))
    elif kind == "nested_memory" and isinstance(att.get("path"), str):
        inner = att.get("content")
        _add(sources, "rules file " + _short(att["path"]), _chars(inner.get("content") if isinstance(inner, dict) else inner))
    elif kind == "skill_listing":
        _add(sources, "skill listing", _chars(att.get("content")))
    elif kind == "agent_listing_delta":
        _add(sources, "agent listing", _chars(att.get("addedLines")))
    elif kind == "mcp_instructions_delta":
        _add(sources, "MCP server instructions", _chars(att.get("addedBlocks")))
    elif kind == "deferred_tools_delta":
        _add(sources, "deferred tool names", _chars(att.get("addedLines")))
    elif kind == "hook_additional_context":
        name = att.get("hookName") if isinstance(att.get("hookName"), str) else "unnamed"
        _add(sources, "hook context " + name, _chars(att.get("content")))
    elif kind == "prompt_snapshot":
        # A snapshot is the whole system prompt; a second one replaces the first.
        sources.pop("Claude Code system prompt", None)
        _add(sources, "Claude Code system prompt", _chars(att.get("systemPrompt")))
    elif kind == "session_context" and isinstance(att.get("context"), dict):
        _add(sources, "session context (git status and the like)", _chars(list(att["context"].values())))


def _is_tool_result(msg):
    content = msg.get("content")
    return isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)


def read_transcript(path, usage_only=False):
    """Numbers from one transcript file. usage_only skips everything but replies with usage (subagent files)."""
    t = {"id": Path(path).stem, "start": None, "cwd": None, "turns": [], "first_measured": False, "resumed": False,
         "sources": {}, "compactions": 0, "missing_usage": 0, "sub_input": 0, "sub_output": 0}
    seen, first_done = set(), False
    try:
        fh = open(path, encoding="utf-8", errors="replace")
    except OSError:
        return t
    with fh:
        for i, line in enumerate(fh):
            # Lines after the first reply matter only for usage and compaction; skipping the
            # rest unparsed keeps a long transcript cheap to read.
            if (first_done or usage_only) and '"usage"' not in line and "compact_boundary" not in line:
                continue
            try:
                o = json.loads(line)
            except ValueError:
                continue
            if not isinstance(o, dict):
                continue
            if t["start"] is None:
                t["start"] = _when(o)
            if t["cwd"] is None and isinstance(o.get("cwd"), str):
                t["cwd"] = o["cwd"]
            kind = o.get("type")
            if kind == "system" and o.get("subtype") == "compact_boundary":
                t["compactions"] += 1
                continue
            msg = o.get("message") if isinstance(o.get("message"), dict) else None
            role = msg.get("role") if msg else None
            # api-request-blob lines carry a copy of a request, not a reply.
            reply = role == "assistant" and kind in ("assistant", None)
            if o.get("isSidechain"):
                usage = msg.get("usage") if reply else None
                key = (msg.get("id") or o.get("requestId") or o.get("uuid") or i) if reply else None
                if isinstance(usage, dict) and ("sub", key) not in seen:
                    seen.add(("sub", key))
                    t["sub_input"] += sum(_num(usage.get(k)) for k in INPUT_KEYS)
                    t["sub_output"] += _num(usage.get("output_tokens"))
                continue
            if reply:
                if o.get("isApiErrorMessage") or msg.get("model") == "<synthetic>":
                    continue
                usage = msg.get("usage")
                total = sum(_num(usage.get(k)) for k in INPUT_KEYS) if isinstance(usage, dict) else 0
                # One reply is written as one line per content block, each with the same usage.
                key = msg.get("id") or o.get("requestId") or o.get("uuid") or "%s:%d" % (path, i)
                if key in seen:
                    continue
                seen.add(key)
                if not first_done:
                    first_done = True
                    t["first_measured"] = total > 0
                if total == 0:
                    t["missing_usage"] += 1
                    continue
                t["turns"].append((key, total, _num(usage.get("cache_read_input_tokens")), _num(usage.get("output_tokens"))))
                continue
            if first_done or usage_only:
                continue
            if o.get("isCompactSummary"):
                t["resumed"] = True
            att = o.get("attachment")
            if isinstance(att, dict):
                _attribute(t["sources"], att)
            elif role == "user" and kind in ("user", None) and not _is_tool_result(msg):
                _add(t["sources"], "injected meta messages" if o.get("isMeta") else "first prompt", _chars(msg.get("content")))
    return t


def sessions(dirs, since=None):
    """Sessions in the transcript folders that started at or after since (epoch seconds), oldest first."""
    files = []
    for d in dirs:
        for p in glob.glob(str(Path(d) / "*.jsonl")):
            try:
                mtime = os.path.getmtime(p)
            except OSError:
                continue
            if since is not None and mtime < since - LOOKBACK:
                continue
            t = read_transcript(p)
            t["start"], t["mtime"] = t["start"] or mtime, mtime
            for sub in glob.glob(str(Path(d) / t["id"] / "subagents" / "*.jsonl")):
                s = read_transcript(sub, usage_only=True)
                t["sub_input"] += s["sub_input"]
                t["sub_output"] += s["sub_output"]
            files.append(t)
    # A resumed copy starts with the original's timestamps, so the file written later sorts after.
    files.sort(key=lambda t: (t["start"], t["mtime"]))
    seen, out = set(), []
    for t in files:
        turns = t.pop("turns")
        # A resumed session starts with replies copied from the session it continues. Its
        # first new reply carries that history, so it says nothing about the fixed cost.
        resumed = t.pop("resumed") or bool(turns and turns[0][0] in seen)
        fresh = [x for x in turns if x[0] not in seen]
        seen.update(x[0] for x in turns)
        total_in = sum(x[1] for x in fresh)
        cache_read = sum(x[2] for x in fresh)
        measured = t.pop("first_measured")
        first = turns[0][1] if turns and measured and not resumed else None
        t.update({"first_turn": first, "resumed": resumed, "turns": len(fresh), "input": total_in,
                  "cache_read": cache_read, "output": sum(x[3] for x in fresh),
                  "cache_hit_ratio": round(cache_read / total_in, 4) if total_in else None})
        if first is None:
            t["sources"] = {}
        if since is None or t["start"] >= since:
            out.append(t)
    return out


def median_first_turn(found):
    firsts = [s["first_turn"] for s in found if s["first_turn"]]
    return (int(statistics.median(firsts)), len(firsts)) if firsts else (None, 0)


def summary(found):
    median, n = median_first_turn(found)
    total_in = sum(s["input"] for s in found)
    return {"sessions": len(found), "measured_first_turns": n, "median_first_turn": median,
            "input": total_in, "cache_read": sum(s["cache_read"] for s in found),
            "cache_hit_ratio": round(sum(s["cache_read"] for s in found) / total_in, 4) if total_in else None,
            "output": sum(s["output"] for s in found),
            "subagent_input": sum(s["sub_input"] for s in found), "subagent_output": sum(s["sub_output"] for s in found),
            "resumed": sum(1 for s in found if s["resumed"]), "compactions": sum(s["compactions"] for s in found),
            "missing_usage": sum(s["missing_usage"] for s in found)}


def trend(found, now=None):
    """Median first turn over the last 7 days against the 7 days before, or None without both."""
    now = now or time.time()
    recent, _ = median_first_turn([s for s in found if s["start"] >= now - 7 * DAY])
    previous, _ = median_first_turn([s for s in found if now - 14 * DAY <= s["start"] < now - 7 * DAY])
    if not recent or not previous:
        return None
    return {"previous": previous, "recent": recent, "change": round((recent - previous) / previous, 4)}


def grew(found, now=None):
    t = trend(found, now)
    return t if t and t["change"] > GROWTH else None


def attribution(session, root=None):
    """[(label, estimated tokens)] for a session's first turn, and the measured remainder.

    What the transcript recorded is used first. Where it recorded no rules files or no
    listings (older Claude Code versions), the files on disk stand in, marked as their
    size now, which may differ from the size at the time of the session.
    """
    # (chars + 3) // 4 is engine.tokens for a text of that length.
    rows = [(label, (chars + 3) // 4) for label, chars in session["sources"].items()]
    labels = set(session["sources"])
    if root is not None:
        from . import doctor  # doctor imports this module

        if not any(label.startswith("rules file ") for label in labels):
            rows.append(("rules file ~/.claude/CLAUDE.md (size now)",
                         estimate(doctor._read_home(Path.home() / ".claude" / "CLAUDE.md"))))
            rows.append(("project rule files and imports (size now)", doctor.project_tokens(root)))
        if "skill listing" not in labels and "agent listing" not in labels:
            rows.append(("skill, agent, command descriptions (size now)",
                         doctor._descriptions("~/.claude/skills/*/SKILL.md") + doctor._descriptions("~/.claude/agents/*.md")
                         + doctor._descriptions("~/.claude/commands/*.md")))
    rows = sorted((r for r in rows if r[1]), key=lambda r: (-r[1], r[0]))
    return rows, session["first_turn"] - sum(r[1] for r in rows)


def _iso(ts):
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _pct(v):
    return "-" if v is None else "%d%%" % round(v * 100)


def _change(v):
    return "-" if v is None else "%+d%%" % round(v * 100)


def _session_numbers(s):
    keys = ("id", "first_turn", "turns", "input", "cache_read", "output", "cache_hit_ratio", "resumed",
            "compactions", "missing_usage", "sub_input", "sub_output")
    out = {k: s[k] for k in keys}
    out["start"] = _iso(s["start"])
    return out


def _projects(project, since):
    """[(label, root or None, sessions)] for one project path, or every transcript folder."""
    if project is not None:
        root = os.path.abspath(project)
        return [(root, root, sessions(transcript_dirs(root), since))]
    out = []
    for d in sorted(projects_dir().glob("*")) if projects_dir().is_dir() else []:
        if d.is_dir():
            found = sessions([d], since)
            if found:
                # The folder name cannot be turned back into a path, so the label is the
                # working folder the newest session recorded.
                cwd = next((s["cwd"] for s in reversed(found) if s["cwd"]), None)
                out.append((cwd or d.name, None, found))
    return out


def report(project=None, since="30d", compare=None, as_json=False, now=None):
    """Text (or JSON) for `harness tokens`. Raises Usage on a bad option."""
    now = now or time.time()
    window = parse_since(since) if since else None
    split = parse_date(compare) if compare else None
    # Trend needs 14 days of sessions whatever the window.
    read_from = None if window is None else now - max(window, 14 * DAY)
    shown_from = None if window is None else now - window
    data = []
    for label, root, found in _projects(project, read_from):
        shown = [s for s in found if shown_from is None or s["start"] >= shown_from]
        entry = {"project": label, "summary": summary(shown), "trend": trend(found, now),
                 "sessions": [_session_numbers(s) for s in shown]}
        latest = next((s for s in reversed(shown) if s["first_turn"]), None)
        if root is not None and latest:
            rows, rest = attribution(latest, root)
            entry["attribution"] = {"session": latest["id"], "start": _iso(latest["start"]),
                                    "first_turn": latest["first_turn"],
                                    "estimated": [{"source": a, "tokens": b} for a, b in rows], "unattributed": rest}
        if split is not None:
            entry["compare"] = {"date": compare,
                                "before": summary([s for s in shown if s["start"] < split]),
                                "after": summary([s for s in shown if s["start"] >= split])}
        if shown:
            data.append(entry)
    if as_json:
        return json.dumps({"since": _iso(shown_from) if shown_from else None, "projects": data}, indent=2)
    return "\n".join(_text(data, since, project))


def _text(data, since, project):
    if not data:
        where = "for %s" % os.path.abspath(project) if project else "under %s" % _short(str(projects_dir()))
        return ["no Claude Code sessions %s%s" % (where, " in the last %s" % since if since else "")]
    lines = ["Claude Code sessions%s, measured from transcripts (tokens)" % (" in the last %s" % since if since else ""),
             "%8s %10s %10s %9s %12s %10s %8s  %s" % ("sessions", "fresh", "first turn", "cache hit", "input", "output",
                                                     "trend", "project"),
             "%8s %10s %10s %9s %12s %10s %8s" % ("", "starts", "(median)", "", "", "", "7d")]
    for e in data:
        s, t = e["summary"], e["trend"]
        lines.append("%8d %10d %10s %9s %12d %10d %8s  %s" % (
            s["sessions"], s["measured_first_turns"], s["median_first_turn"] or "-", _pct(s["cache_hit_ratio"]),
            s["input"], s["output"], _change(t["change"]) if t else "-", _short(e["project"])))
    for e in data:
        s = e["summary"]
        notes = []
        if s["resumed"]:
            notes.append("%d resumed (no first-turn sample)" % s["resumed"])
        if s["compactions"]:
            notes.append("%d compactions" % s["compactions"])
        if s["missing_usage"]:
            notes.append("%d replies without usage" % s["missing_usage"])
        if s["subagent_input"]:
            notes.append("subagents %d in, %d out" % (s["subagent_input"], s["subagent_output"]))
        if notes and (project or len(data) == 1):
            lines.append("  " + "; ".join(notes))
        a = e.get("attribution")
        if a:
            lines.append("")
            lines.append("First turn of the newest fresh session (%s): %d tokens measured." % (a["start"], a["first_turn"]))
            lines.append("Estimated by source (chars/4; the measured total is exact, the split is not):")
            for row in a["estimated"]:
                lines.append("  %8d  %s" % (row["tokens"], row["source"]))
            lines.append("  %8d  not attributed: tool schemas, Claude Code parts the transcript does not record," % a["unattributed"])
            lines.append("            and the error of the estimates above")
        c = e.get("compare")
        if c:
            b, f = c["before"], c["after"]
            ratio = (f["median_first_turn"] - b["median_first_turn"]) / b["median_first_turn"] \
                if b["median_first_turn"] and f["median_first_turn"] else None
            lines.append("")
            lines.append("Before and after %s (%s)" % (c["date"], _short(e["project"])))
            lines.append("  %-22s %10s %10s %8s" % ("", "before", "after", "change"))
            lines.append("  %-22s %10d %10d" % ("sessions", b["sessions"], f["sessions"]))
            lines.append("  %-22s %10s %10s %8s" % ("first turn (median)", b["median_first_turn"] or "-",
                                                   f["median_first_turn"] or "-", _change(ratio)))
            lines.append("  %-22s %10s %10s" % ("cache hit", _pct(b["cache_hit_ratio"]), _pct(f["cache_hit_ratio"])))
            lines.append("  %-22s %10d %10d" % ("output", b["output"], f["output"]))
    return lines
