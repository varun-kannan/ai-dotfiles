"""Project memory: where the fieldbook store is, how fieldbook is started, and what its bank says.

The store moved from .fieldbook/ to .harness/memory/. fieldbook moves an existing store
itself when it is started with FIELDBOOK_STORE; until that has happened in a project the
old location is still read, so a project is never without its memory in between.

Bank text is the project's own writing. Everything taken from it is passed through clean()
before it reaches a generated file or Claude's context: no control or format characters,
and no "@", which Claude Code would read as a file to import.
"""
from __future__ import annotations

import glob
import hashlib
import json
import os
import re
import stat
import subprocess
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import BASE, DATA, gitsafe, safefs

STORE = ".harness/memory"
LEGACY_STORE = ".fieldbook"
DOCTOR_TIMEOUT = 8
# fieldbook doctor walks the whole project: seconds in a large one. Its result is reused while the
# binary, HEAD and the store's files are unchanged, for at most this long.
DOCTOR_CACHE_SECONDS = 3600
# Optional rules targets, written only for tools installed on this machine. install.sh decides
# from DETECT in agents/<agent>/agent.env; where that is empty (Gemini's file is installed
# unconditionally) or the tool has no agent folder here, files the tool itself creates are
# looked for instead.
TARGET_AGENTS = {"gemini": "gemini-cli", "cursor": "cursor"}
TARGET_MARKERS = {
    "gemini": (".gemini/settings.json", ".gemini/oauth_creds.json", ".npm-global/bin/gemini", ".local/bin/gemini",
               "/opt/homebrew/bin/gemini", "/usr/local/bin/gemini"),
    "cursor": (".cursor",),
    "cline": ("Documents/Cline", ".vscode/extensions/saoudrizwan.claude-dev-*"),
    "copilot": (".config/github-copilot", ".vscode/extensions/github.copilot-*"),
}
BLOCK = re.compile(r"<!-- BEGIN fieldbook:generated:[\w-]+ -->|<!-- END fieldbook:generated:[\w-]+ -->")
ANNOTATION = re.compile(r"\s*_?\[(?:source|inferred from):[^\]]*\]_?")
STAGES = ("prototype", "mvp", "growth", "scale")


def store(root):
    """The bank folder in use, relative to root (.harness/memory or, before fieldbook has moved
    it, .fieldbook), or None when there is none. fieldbook's store comes first; a bank a team
    wrote by hand (bank/*.md, no config.yml) counts too."""
    root = Path(root)
    return fieldbook_store(root) or next((rel for rel in (STORE, LEGACY_STORE) if bank_files(root, rel)), None)


def fieldbook_store(root):
    """store() when fieldbook made the bank (config.yml and bank/04-decisions.md), else None."""
    root = Path(root)
    for rel in (STORE, LEGACY_STORE):
        if safefs.is_regular(root, root / rel / "config.yml") and safefs.is_regular(root, root / rel / "bank" / "04-decisions.md"):
            return rel
    return None


def legacy_only(root):
    return fieldbook_store(root) == LEGACY_STORE


def _agent_detect(agent):
    """DETECT from agents/<agent>/agent.env, with $HOME expanded, or None when it is empty."""
    try:
        text = (BASE / "agents" / agent / "agent.env").read_text(encoding="utf-8")
    except OSError:
        return None
    m = re.search(r'(?m)^DETECT="([^"\n]*)"', text)
    value = m.group(1).replace("$HOME", str(Path.home())) if m else ""
    return value or None


def targets():
    """FIELDBOOK_TARGETS: agents and claude always, the other tools only when installed here."""
    out = ["agents", "claude"]
    home = Path.home()
    for name, markers in TARGET_MARKERS.items():
        detect = _agent_detect(TARGET_AGENTS[name]) if name in TARGET_AGENTS else None
        found = os.path.exists(detect) if detect else any(glob.glob(m if m.startswith("/") else str(home / m))
                                                          for m in markers)
        if found:
            out.append(name)
    return ",".join(out)


def fieldbook_env(path):
    env = gitsafe.child_env(path)
    env["FIELDBOOK_STORE"] = STORE
    env["FIELDBOOK_TARGETS"] = targets()
    # .harness/context.md already indexes the bank, so fieldbook's rules block stays short and
    # skips its overview import; a fieldbook without the setting ignores it.
    env["FIELDBOOK_RULES"] = "lean"
    return env


def run_path():
    """The fixed PATH fieldbook runs with: git's folder and the system folders, nothing from the project."""
    git = gitsafe.git_binary()
    return os.pathsep.join(([os.path.dirname(git)] if git else []) + ["/usr/bin", "/bin", "/usr/sbin", "/sbin"])


def _label(item, *keys):
    if isinstance(item, str):
        return clean(item, 120)
    if not isinstance(item, dict):
        return ""
    return clean(" ".join(str(item[k]) for k in keys if isinstance(item.get(k), (str, int)) and item.get(k) != ""), 120)


def doctor(binary, root, timeout=DOCTOR_TIMEOUT):
    """fieldbook's own status for root, from `fieldbook doctor --json` (schema 1).

    {"state": "missing" | "outdated" | "timeout" | "uninitialized" | "ok", "store", "bank": [(file, tokens)],
    "stale": ["section (reason)"], "unfilled": ["file (n)"], "hooks"}. A fieldbook whose output is
    not a JSON object with a schema number predates the interface: the caller says to rebuild it.
    Before init fieldbook prints the object with initialized false and exits 1."""
    out = {"state": "missing", "store": "", "bank": [], "stale": [], "unfilled": [], "hooks": ""}
    if not binary:
        return out
    try:
        run = subprocess.run([binary, "doctor", "--json"], cwd=str(root), capture_output=True, text=True,
                             timeout=timeout, env=fieldbook_env(run_path()), stdin=subprocess.DEVNULL)
        raw = json.loads(run.stdout)
    except subprocess.TimeoutExpired:
        out["state"] = "timeout"
        return out
    except (OSError, ValueError):
        raw = None
    if not isinstance(raw, dict) or not isinstance(raw.get("schema"), int):
        out["state"] = "outdated"
        return out
    out["store"] = clean(str(raw.get("store") or ""), 80)
    if raw.get("initialized") is not True:
        out["state"] = "uninitialized"
        return out
    bank = []
    for item in raw.get("bank") if isinstance(raw.get("bank"), list) else []:
        name = _label(item, "file")
        if name:
            count = item.get("tokens")
            bank.append((name, count if isinstance(count, int) and count >= 0 else 0))
    hooks = raw.get("hooks") if isinstance(raw.get("hooks"), dict) else {}
    states = ["%s %s" % (h.get("hook"), "ok" if h.get("current") else "installed for another store" if h.get("installed")
                         else "not installed")
              for h in hooks.get("hooks") or [] if isinstance(h, dict) and isinstance(h.get("hook"), str)]
    stale, unfilled = [], []
    for item in raw.get("stale") if isinstance(raw.get("stale"), list) else []:
        name = _label(item, "section")
        if name:
            stale.append(name + (" (%s)" % clean(str(item["reason"]), 20) if isinstance(item, dict) and item.get("reason") else ""))
    for item in raw.get("unfilled") if isinstance(raw.get("unfilled"), list) else []:
        name = _label(item, "file")
        if name:
            count = item.get("sections") if isinstance(item, dict) else None
            unfilled.append("%s (%d)" % (name, count) if isinstance(count, int) and count > 0 else name)
    out.update(state="ok", bank=bank, stale=stale, unfilled=unfilled, hooks=clean(", ".join(states), 200))
    return out


def _doctor_key(binary, root):
    """What a cached doctor result depends on, as a digest, or None when it cannot be read."""
    rel = store(root)
    head = gitsafe.run(root, "rev-parse", "-q", "--verify", "HEAD")
    try:
        st = os.stat(binary)
    except OSError:
        return None
    files = sorted([sub, name, s.st_size, s.st_mtime_ns] for sub in ("", "bank", "logs/hot")
                   for name, s in safefs.list_dir(root, root / rel / sub)) if rel else []
    parts = [binary, st.st_size, st.st_mtime_ns, rel, head.stdout.strip() if head is not None else None, files]
    return hashlib.sha256(json.dumps(parts).encode("utf-8")).hexdigest()


def doctor_cached(binary, root, timeout=DOCTOR_TIMEOUT):
    """doctor(), reused from the last run while nothing it depends on changed, for the session-start
    summary. A timeout is kept too, so a slow repository costs the wait once, not every session;
    other failures are not kept."""
    root = Path(root)
    key = _doctor_key(binary, root) if binary else None
    path = Path(DATA) / "fieldbook-doctor" / (hashlib.sha256(str(root).encode("utf-8")).hexdigest()[:32] + ".json")
    if key:
        try:
            cached = json.loads(path.read_text(encoding="utf-8"))
            if cached.get("key") == key and 0 <= time.time() - cached.get("at", 0) < DOCTOR_CACHE_SECONDS:
                result = cached["result"]
                result["bank"] = [tuple(x) for x in result["bank"]]
                return result
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass
    result = doctor(binary, root, timeout)
    if key and result["state"] in ("ok", "uninitialized", "timeout"):
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp%d" % os.getpid())
            tmp.write_text(json.dumps({"key": key, "at": time.time(), "result": result}), encoding="utf-8")
            os.replace(str(tmp), str(path))
        except OSError:
            pass
    return result


# --- reading the bank ---------------------------------------------------------------

def clean(text, limit=200):
    """One line of project text made safe to put in a generated file or in Claude's context."""
    text = unicodedata.normalize("NFKC", text or "")
    text = ANNOTATION.sub("", text)
    text = "".join(" " if unicodedata.category(c)[0] in "CZ" else c for c in text)
    text = text.replace("@", "(at)").replace("<!--", "").replace("-->", "")
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 3].rstrip() + "..."


def read(root, rel, name):
    """Text of a bank file, or "" when it is missing or unsafe."""
    if not rel:
        return ""
    root = Path(root)
    return safefs.read_text(root, root / rel / "bank" / name) or ""


def _unblocked(text):
    return BLOCK.sub("", text or "")


def bullets(text):
    return [m.group(1) for m in re.finditer(r"(?m)^[ \t]*[-*][ \t]+(\S.*)$", text or "")]


def section(text, heading):
    """Bullet lines under a "## heading" of a bank file, up to the next heading of that level."""
    m = re.search(r"(?mi)^##[ \t]+%s[ \t]*$" % re.escape(heading), text or "")
    if not m:
        return []
    rest = text[m.end():]
    nxt = re.search(r"(?m)^##[ \t]", rest)
    return [b for b in (clean(x, 160) for x in bullets(rest[:nxt.start()] if nxt else rest)) if b]


DECISION_MARK = re.compile(r"(?i)\bADR-?\d+|\d{4}-\d{2}-\d{2}")
RETIRED = re.compile(r"(?i)status:?\**[ \t]*(?:superseded|no longer fits)")


def decisions(text, limit=5):
    """Titles of the newest decisions, newest first. Three forms are read: fieldbook's ADR records
    ("### ADR-007: ..."), the architect's entries ("## 2026-12-01: ..." with a Status line), and the
    dated lines of .harness/decisions.md, with or without a bullet. Records whose status says
    superseded or "no longer fits" are skipped. A plain "###" heading counts too, unless it sits
    inside a dated "##" entry, where it is part of that entry."""
    titles, entry = [], None

    def close():
        if entry and not RETIRED.search("\n".join(entry[1])[:400]):
            titles.append(entry[0])

    for line in _unblocked(text).splitlines():
        m = re.match(r"(#{1,3})[ \t]+(\S.*)$", line)
        dated = None if m else re.match(r"[ \t]*(?:[-*][ \t]+)?(\d{4}-\d{2}-\d{2}\b.*)$", line)
        if m:
            level, marked = len(m.group(1)), bool(DECISION_MARK.search(m.group(2)))
            if level == 3 and not marked and entry and entry[2] == 2:
                entry[1].append(line)
                continue
            close()
            entry = [m.group(2), [], level] if marked or level == 3 else None
        elif dated and (entry is None or entry[2] == 2):
            # The architect's entry body is "Key: value" lines, so a line that starts with a date
            # is the next one-line decision, not part of the entry above it.
            close()
            entry = None
            titles.append(dated.group(1))
        elif entry is not None:
            entry[1].append(line)
    close()
    return [t for t in (clean(x, 120) for x in reversed(titles)) if t][:limit]


def decisions_file(root, rel):
    """The bank file decisions go to: the first whose name says decision (fieldbook's
    04-decisions.md), else decisions.md."""
    return next((n for n in bank_files(root, rel) if "decision" in n.lower()), "decisions.md")


def decision_source(root, rel):
    """The file decision_record() reads, as a label for the titles taken from it."""
    return decisions_file(root, rel) if rel else ".harness/decisions.md"


def decision_record(root, rel):
    """Text of the decisions file: the bank's, or .harness/decisions.md before there is a bank."""
    root = Path(root)
    if rel:
        return read(root, rel, decisions_file(root, rel))
    return safefs.read_text(root, root / ".harness" / "decisions.md") or ""


PITFALL_FILE = re.compile(r"(?i)error|pitfall|gotcha")
# Bank file names reach context.md and the Stop and PreCompact notes as they are, so only plain
# ones count: anything else could carry a line break or an instruction into Claude's context.
PLAIN_FILE = re.compile(r"\A[A-Za-z0-9._-]{1,77}\.md\Z")


def bank_files(root, rel):
    """The bank's Markdown files with plain names, in name order."""
    if not rel:
        return []
    root = Path(root)
    return sorted(n for n, st in safefs.list_dir(root, root / rel / "bank") if PLAIN_FILE.match(n) and stat.S_ISREG(st.st_mode))


def title(root, rel, name):
    """A bank file's first heading, cleaned for a table cell, else its name."""
    m = re.search(r"(?m)^#{1,6}[ \t]+(\S.*)$", read(root, rel, name))
    return clean(m.group(1), 60).replace("|", "/") if m else name


def pitfall_files(root, rel):
    """Bank files that hold pitfalls, in name order: any name with error, pitfall or gotcha in it.
    fieldbook keeps both 06-gotchas.md and 13-errors.md, and the security agent appends repeat
    findings to the first of these, so every reader uses the same rule."""
    return [n for n in bank_files(root, rel) if PITFALL_FILE.search(n)]


def pitfall_file(root, rel):
    """The bank file new pitfalls go to: the first pitfall file, or 13-errors.md when there is none."""
    names = pitfall_files(root, rel)
    return names[0] if names else "13-errors.md"


def pitfalls(text, limit=5):
    """Pitfalls recorded as headings or bullets in the pitfall files. Scaffold prompts are
    questions and unfilled parts carry a TODO marker or an agent note; none is a pitfall."""
    items = [m.group(1) for m in re.finditer(r"(?m)^[ \t]*(?:#{2,4}|[-*])[ \t]+(\S.*)$", _unblocked(text))]
    out = []
    for item in items:
        if item.endswith("?") or "TODO" in item or item.startswith("_"):
            continue
        item = clean(item, 140)
        if item and item not in out:
            out.append(item)
    return out[-limit:]


def recorded_pitfalls(root, rel, limit=5):
    """[(pitfall, bank file it is in)], newest first. Pitfalls are appended at the end of a file, and
    agents add them to more than one file, so the files' last items are taken in turn."""
    per_file = [(name, pitfalls(read(root, rel, name), limit=10000)) for name in pitfall_files(root, rel)]
    out, seen = [], set()
    for depth in range(1, max([len(items) for _, items in per_file] or [0]) + 1):
        for name, items in per_file:
            if len(items) >= depth and items[-depth] not in seen and len(out) < limit:
                seen.add(items[-depth])
                out.append((items[-depth], name))
    return out


def _task_logs(root, rel):
    """Task log metadata, newest first by a credible frontmatter date, then file mtime."""
    if not rel:
        return []
    root = Path(root)
    now = datetime.now(timezone.utc)
    found = []
    for name, st in safefs.list_dir(root, root / rel / "logs" / "hot"):
        if not PLAIN_FILE.match(name) or not stat.S_ISREG(st.st_mode):
            continue
        text = safefs.read_text(root, root / rel / "logs" / "hot" / name, 65536) or ""
        front = text.split("\n---", 1)[0]
        values = {}
        for key in ("title", "date", "author"):
            match = re.search(r"(?m)^%s:[ \t]*(.+)$" % key, front)
            values[key] = clean(match.group(1).strip("'\""), 120) if match else ""
        stamp = st.st_mtime
        if values["date"]:
            try:
                parsed = datetime.fromisoformat(values["date"].replace("Z", "+00:00"))
                parsed = parsed.replace(tzinfo=parsed.tzinfo or timezone.utc)
                if parsed <= now + timedelta(days=1):
                    stamp = parsed.timestamp()
            except ValueError:
                pass
        found.append(dict(values, id=name, stamp=stamp))
    return sorted(found, key=lambda item: (item["stamp"], item["id"]), reverse=True)


def last_task_title(root, rel):
    """Title of the newest task log in the store's hot logs, or ""."""
    logs = _task_logs(root, rel)
    return logs[0]["title"] if logs else ""


def last_task(root, rel):
    """The newest task log's {id (file name), title, date, author, stamp}, or {}."""
    logs = _task_logs(root, rel)
    return logs[0] if logs else {}


def newest_log_mtime(root, rel):
    """Modification time of the newest task log, or 0."""
    if not rel:
        return 0
    root = Path(root)
    times = [st.st_mtime for n, st in safefs.list_dir(root, root / rel / "logs" / "hot")
             if n.endswith(".md") and stat.S_ISREG(st.st_mode)]
    return max(times) if times else 0


def profile(root):
    """(stage line, purpose line, warnings) from .harness/profile.md; empty values when it is absent."""
    root = Path(root)
    text = safefs.read_text(root, root / ".harness" / "profile.md", 65536)
    if text is None:
        return "", "", []
    stage = purpose = ""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        low = line.lower()
        # The architect writes "## Purpose" with the text below it; older profiles say "Purpose: text".
        heading = re.match(r"#+[ \t]*(stage|purpose)[ \t]*:?[ \t]*$", low.strip())
        if heading:
            line = next((x for x in lines[i + 1:] if x.strip()), "")
            line = "" if line.lstrip().startswith("#") else line
            low = line.lower()
        if not stage and ("stage" in low or (heading and heading.group(1) == "stage")):
            m = re.search(r"\b(%s)\b(.*)$" % "|".join(STAGES), low)
            if m:
                stage = clean(line[low.index(m.group(1)):], 140)
        if not purpose and heading and heading.group(1) == "purpose":
            purpose = clean(re.sub(r"^\s*[-*+]\s+", "", line), 200)
        elif not purpose and not heading and re.match(r"\W*purpose\W*[:-]", low):
            purpose = clean(line.split(":", 1)[-1] if ":" in line else line.split("-", 1)[-1], 200)
    warnings = []
    if not stage:
        warnings.append("profile.md names no stage (%s)" % ", ".join(STAGES))
    if "TODO" in text:
        warnings.append("profile.md has unfilled parts")
    return stage, purpose, warnings


