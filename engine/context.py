"""The small generated texts that carry a project's context to agents.

  .harness/context.md     the index every session loads, capped (context in harness-budgets.json)
  .claude/rules/<area>.md one rule per code area, loaded by Claude Code only for matching files
  .harness/README.md      what the folder holds, for people
  session summary         a few facts at Claude Code session start, only when something changed
  subagent brief          stack, commands and the memory that fits the subagent's job
  memory notes            the reminders to record progress before compaction and after a turn

Bank and profile text is used only when the caller says the memory is the user's own (a
trusted repo, or a folder born on this machine); it always goes through memory.clean().
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

from . import BASE, gitsafe, memory, project, safefs, tokens

CONTEXT_MARK = "<!-- ai-dotfiles:context. Generated from the project files and its memory; rewritten when they change. -->"
RULE_MARK = "<!-- ai-dotfiles:area-rule. Generated from the memory bank; rewritten when it changes. Delete this line to keep your edits. -->"
README_MARK = "<!-- ai-dotfiles:readme. Generated; rewritten when the layout changes. -->"
# Area name: (title, folder names that mark it, system-patterns headings that describe it).
AREAS = {
    "api": ("API", ("api", "apis", "routes", "routers", "controllers", "endpoints", "handlers"), ("HTTP routes",)),
    "data": ("Data and models", ("models", "model", "schema", "schemas", "migrations", "db", "database", "entities",
                                 "prisma", "alembic"), ("Data models", "Schema contracts", "Migration history")),
    "tests": ("Tests", ("tests", "test", "spec", "specs", "__tests__", "e2e"), ()),
    "ui": ("UI", ("ui", "components", "pages", "views", "frontend", "screens", "layouts"), ()),
    "workers": ("Workers and jobs", ("workers", "worker", "jobs", "queues", "tasks", "cron"), ("Queues and jobs",)),
    "infra": ("Infrastructure", ("infra", "deploy", "deployment", "terraform", "k8s", "kubernetes", "helm", "charts",
                                 ".github"), ()),
}
# Words in a structure-map description that place a folder in an area.
AREA_WORDS = {"api": ("api", "route", "endpoint", "controller"), "data": ("model", "schema", "migration", "database"),
              "tests": ("test",), "ui": ("ui", "component", "frontend", "page", "view"),
              "workers": ("worker", "job", "queue"), "infra": ("infra", "deploy", "terraform", "workflow")}
# A folder name that can go into a paths: glob and an info/exclude line as it is: no glob or
# quoting characters, no leading dot (except .github, matched by name above).
PART = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,63}$")
WALK_DEPTH = 4
WALK_LIMIT = 3000
DEP_NAME = re.compile(r"^[A-Za-z0-9@][A-Za-z0-9@/._-]{0,80}$")
SAFE_BRANCH = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,80}$")


def budget(name, default):
    try:
        value = json.loads((BASE / "config" / "harness-budgets.json").read_text(encoding="utf-8")).get(name)
    except (OSError, ValueError):
        value = None
    return value if isinstance(value, int) and value > 0 else default


# --- areas ---------------------------------------------------------------------------

def _part_ok(name):
    return name == ".github" or bool(PART.match(name))


def detect_areas(root, rel=None):
    """{area: [folder relative to root]} for code areas with real folders. A folder that marks an
    area is not searched further, so tests/api/ stays with tests. The bank's structure map adds
    folders whose description names an area."""
    root = Path(root)
    found = {}
    seen = 0
    queue = [(root, ())]
    while queue:
        folder, parts = queue.pop(0)
        try:
            with os.scandir(folder) as entries:
                names = sorted((e.name, e.is_dir(follow_symlinks=False)) for e in entries)
        except OSError:
            continue
        for name, is_dir in names:
            seen += 1
            if seen > WALK_LIMIT:
                queue = []
                break
            if not is_dir or not _part_ok(name) or name.lower() in project.SKIP_PARTS:
                continue
            if name.startswith(".") and parts:
                continue
            here = parts + (name,)
            area = next((a for a, (_, names_, _) in AREAS.items() if name.lower() in names_), None)
            if area:
                found.setdefault(area, []).append("/".join(here))
            elif not name.startswith(".") and len(here) < WALK_DEPTH:
                queue.append((folder / name, here))
    brief = memory.read(root, rel, "07-project-brief.md")
    for line in memory.section(brief, "Structure map"):
        m = re.match(r"`?([A-Za-z0-9_][A-Za-z0-9._/-]*?)/?`?\s+-\s+(.+)$", line)
        if not m or not all(PART.match(p) for p in m.group(1).split("/")):
            continue
        if not safefs.is_dir(root, root / m.group(1)):
            continue
        for area, words in AREA_WORDS.items():
            if any(re.search(r"\b%s" % w, m.group(2).lower()) for w in words):
                folders = found.setdefault(area, [])
                if m.group(1) not in folders and not any(m.group(1).startswith(f + "/") for f in folders):
                    folders.append(m.group(1))
    return {a: sorted(f)[:6] for a, f in found.items()}


def _mentions(line, area, folders):
    low = line.lower()
    words = (area,) + AREAS[area][1]
    return any(re.search(r"(?<![\w.])%s(?![\w])" % re.escape(w), low) for w in words) \
        or any(f.lower() + "/" in low for f in folders)


def _fit(head, groups, cap):
    """head lines plus [(title, items)] groups, dropping items from the longest group until under cap."""
    groups = [(t, list(items)) for t, items in groups]

    def render():
        lines = list(head)
        for title, items in groups:
            if items:
                lines += ["", title] + ["- " + i for i in items]
        return "\n".join(lines).rstrip() + "\n"

    text = render()
    while tokens(text) > cap and any(items for _, items in groups):
        max(groups, key=lambda g: len(g[1]))[1].pop()
        text = render()
    return text


def build_area_rules(root, rel, areas, commands):
    """{area: rule text} for areas the bank says something about. Nothing without a bank: a rule
    that only repeats the folder name would cost tokens on every matching read for nothing."""
    if not rel:
        return {}
    cap = budget("area_rule", 400)
    patterns = memory.read(root, rel, "08-system-patterns.md")
    conventions = memory.read(root, rel, "03-conventions.md")
    security = memory.read(root, rel, "10-security.md")
    traps_text = memory.pitfalls_text(root, rel)
    out = {}
    for area, folders in sorted(areas.items()):
        title, _, headings = AREAS[area]
        facts = []
        for heading in headings:
            facts += memory.section(patterns, heading)
        if area == "infra":
            facts += memory.section(security, "CI and infrastructure")
        if area == "tests" and commands.get("test"):
            facts.insert(0, "Run the tests with `%s`." % commands["test"])
        convs = [memory.clean(b, 160) for b in memory.bullets(conventions) if _mentions(b, area, folders)]
        traps = [p for p in memory.pitfalls(traps_text, limit=40) if _mentions(p, area, folders)]
        if not (facts or convs or traps):
            continue
        head = ["---", "paths:"] + ['  - "%s/**/*"' % f for f in folders] + ["---", RULE_MARK, "", "# %s" % title, "",
                                                                            "Folders: %s." % ", ".join("`%s/`" % f for f in folders)]
        out[area] = _fit(head, [("Facts from the memory bank:", facts[:12]), ("Conventions:", convs[:6]),
                                ("Pitfalls:", traps[:6])], cap)
    return out


# --- context.md ------------------------------------------------------------------------

def _domains(tags):
    found = ["security", "testing"] + [t for t in ("nodejs", "python", "java", "kotlin") if t in tags
                                       or (t == "nodejs" and {"javascript", "typescript", "react"} & set(tags))]
    return list(dict.fromkeys(found))


def build_context(root, facts):
    """The text of .harness/context.md. facts: name, tags, pm, commands, workspace, store (only when
    the memory is the user's own), decisions_ref, decisions_text, profile (stage, purpose), areas,
    rules (areas with a rule file). Lowest-ranked lines are dropped until it fits the cap."""
    root = Path(root)
    cap = budget("context", 700)
    rel = facts.get("store")
    bank = rel + "/bank/" if rel else ""
    stage, purpose = facts.get("profile") or ("", "")
    if not purpose and rel:
        identity = memory.section(memory.read(root, rel, "07-project-brief.md"), "Identity")
        purpose = identity[1] if len(identity) > 1 else ""
    tags = facts.get("tags") or []
    intro = "%s is a %s project%s." % (memory.clean(facts.get("name", root.name), 60),
                                       ", ".join(tags) if tags else "software", " (%s)" % facts["pm"] if facts.get("pm") else "")
    if facts.get("workspace"):
        intro += " The code is in `%s/`." % facts["workspace"]
    if purpose:
        intro += " " + purpose.rstrip(".") + "."
    areas = facts.get("areas") or {}
    if areas:
        intro += " Code areas: %s." % "; ".join("%s (%s)" % (a, ", ".join("`%s/`" % f for f in fs[:2]))
                                                for a, fs in sorted(areas.items()))
    # (rank, section, line): the lowest rank goes first when over the cap.
    items = [(100, "", intro)]
    packages = facts.get("packages") or []
    if packages:
        items.append((95, "", "Packages: " + "; ".join("%s (%s%s)" %
                     (name, ", ".join(found) or "stack not detected",
                      "; scripts: %s" % ", ".join(scripts) if scripts else "")
                     for name, found, scripts in packages)))
    if stage:
        items.append((70, "", "Stage: " + stage))
    for n, (key, value) in enumerate((facts.get("commands") or {}).items()):
        items.append((90 - n, "## Commands", "- %s: `%s`" % (key, value)))
    titles = memory.decisions(memory.read(root, rel, "04-decisions.md") if rel else facts.get("decisions_text", ""))
    for n, title in enumerate(titles):
        items.append(((62 - n) if n < 3 else 35 - n, "## Recent decisions", "- " + title))
    traps = memory.pitfalls(memory.pitfalls_text(root, rel)) if rel else []
    for n, trap in enumerate(traps):
        items.append(((52 - n) if n < 3 else 25 - n, "## Pitfalls", "- " + trap))
    rows = []
    if facts.get("decisions_ref"):
        rows.append((85, "Check or record a decision", facts["decisions_ref"]))
    for area in sorted(facts.get("rules") or ()):
        rows.append((75, "Work in %s code (loads by itself)" % area, ".claude/rules/%s.md" % area))
    for rank, label, name in ((65, "Errors and pitfalls; add one after a fix", memory.pitfall_file(root, rel)),
                              (60, "Which memory file covers what", "memory-index.md"),
                              (55, "Routes, models, jobs, services", "08-system-patterns.md"),
                              (54, "Progress and next steps", "12-progress.md"),
                              (50, "Security review pointers", "10-security.md")):
        if rel and safefs.is_regular(root, root / rel / "bank" / name):
            rows.append((rank, label, bank + name))
    if facts.get("profile") is not None and safefs.is_regular(root, root / ".harness" / "profile.md"):
        rows.append((58, "Purpose, stage and growth plan", ".harness/profile.md"))
    rows.append((45, "Rules for the change at hand", ", ".join("~/.ai-rules/rules/domains/%s.md" % d for d in _domains(tags))))
    rows.append((40, "Base rules, if your tool loaded none", "~/.ai-rules/RULES.md"))
    rows.append((30, "What the engine set up and changed", ".harness/CHANGELOG.md"))
    items += [(rank, "## Where to look", "| %s | %s |" % (label, path)) for rank, label, path in rows]

    def render(kept):
        lines, current = [CONTEXT_MARK, "# Project context"], None
        for _, sec, line in kept:
            if sec != current:
                lines.append("")
                if sec:
                    lines.append(sec)
                    if sec == "## Where to look":
                        lines += ["", "| Task | Read |", "|---|---|"]
                current = sec
            lines.append(line)
        return "\n".join(lines).rstrip() + "\n"

    kept = list(items)
    text = render(kept)
    while tokens(text) > cap and len(kept) > 1:
        drop = min(range(len(kept)), key=lambda i: (kept[i][0], -i))
        kept.pop(drop)
        text = render(kept)
    if tokens(text) > cap:
        text = text[:cap * 4].rsplit("\n", 1)[0] + "\n"
    return text


def build_readme(mode, rules):
    lines = [README_MARK, "# .harness", "",
             "The project's context and memory, kept by the ai-dotfiles engine and fieldbook.", "",
             "| Path | What | Who edits it |", "|---|---|---|",
             "| `context.md` | the index every agent session loads; short by design | the engine, on every change |",
             "| `memory/` | the fieldbook bank: decisions, errors, progress, task logs | fieldbook and agents |",
             "| `profile.md` | purpose, stage and growth plan, when present | you and agents |",
             "| `CHANGELOG.md` | what the engine set up or changed, one line each | the engine |",
             "| `decisions.md` | decisions recorded before fieldbook was set up | you and agents |",
             "| `config.json` | per-project overrides, when present | you |",
             "| `reviews/` | security review stamps for one staged diff each; kept out of git by `.gitignore` | review agents |",
             "| `qc/`, `security/` | the QC and security reports behind a stamp; kept out of git by `.gitignore` | review agents |"]
    if mode == "local":
        lines.append("| `AGENTS.md` | the generated rules block, loaded through `CLAUDE.local.md` | the engine |")
        lines += ["", "This repository is not on your trust list, so everything here is untracked and listed in "
                  "the checkout's `info/exclude`."]
    else:
        lines += ["", "`AGENTS.md` and `CLAUDE.md` at the project root load `context.md`; other tools read it from there."]
    if rules:
        lines += ["", "Area rules in `.claude/rules/` (%s) load only when matching files are opened. "
                  "A rule without its generated marker line is yours and is never rewritten." % ", ".join(sorted(rules))]
    return "\n".join(lines) + "\n"


# --- session summary -----------------------------------------------------------------

def dependencies(root):
    """Dependency names the project's manifests declare, limited to plain package-name characters."""
    code, _ = project.code_root(Path(root))
    names = set()
    pkg = project._read_json(code, "package.json")
    for key in ("dependencies", "devDependencies"):
        names.update(project._dict(pkg.get(key)))
    for line in project._read(code, "requirements.txt").splitlines():
        m = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", line)
        if m:
            names.add(m.group(1))
    py = project._read(code, "pyproject.toml")
    block = re.search(r"(?ms)^dependencies\s*=\s*\[(.*?)\]", py)
    for m in re.finditer(r"""["']\s*([A-Za-z0-9][A-Za-z0-9._-]*)""", block.group(1) if block else ""):
        names.add(m.group(1))
    cargo = re.search(r"(?ms)^\[dependencies\]\s*$(.*?)(?=^\[|\Z)", project._read(code, "Cargo.toml"))
    names.update(re.findall(r"(?m)^([A-Za-z0-9_-]+)\s*=", cargo.group(1) if cargo else ""))
    names.update(re.findall(r"(?m)^\s*(?:require\s+)?([a-z0-9.-]+\.[a-z]{2,}/[^\s]+)\s+v\d", project._read(code, "go.mod")))
    return sorted(n for n in names if isinstance(n, str) and DEP_NAME.match(n))[:300]


def _git(root, *args):
    r = gitsafe.run(root, *args)
    return r.stdout.strip() if r is not None and r.returncode == 0 else None


def _dirty(root):
    """Uncommitted paths, or None. git status can start a filter program named in the repository's
    config, so it is run only for a repository the user trusted, where fieldbook runs git anyway."""
    r = gitsafe.run(root, "status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=normal", timeout=5)
    if r is None or r.returncode != 0:
        return None
    return len([e for e in r.stdout.split("\0") if e.strip()])


def _short(items, limit=4):
    return ", ".join(items[:limit]) + (" and %d more" % (len(items) - limit) if len(items) > limit else "")


def session_summary(root, own, git_trusted, previous, fb):
    """(text or None, snapshot). own: the bank and profile are the user's. git_trusted: git status may
    run. previous: the snapshot from the last summary. fb: memory.doctor() result or None. The text
    is None when nothing changed since that snapshot."""
    root = Path(root)
    rel = memory.store(root) if own else None
    repo = project.enclosing_repo(root)
    snap = {}
    if repo is not None:
        # symbolic-ref names a branch with no commit yet too; it fails only on a detached HEAD.
        branch = _git(root, "symbolic-ref", "-q", "--short", "HEAD")
        snap["head"] = _git(root, "rev-parse", "-q", "--verify", "HEAD") or ""
        if branch is None:
            snap["branch"] = None
        else:
            snap["branch"] = branch if SAFE_BRANCH.match(branch) else "(a branch with an unusual name)"
        if git_trusted:
            snap["dirty"] = _dirty(root)
    snap["task"] = memory.last_task_title(root, rel)
    snap["decisions"] = memory.decisions(memory.decision_record(root, rel), limit=50) if own else []
    snap["deps"] = dependencies(root)
    if fb and fb.get("state") == "ok":
        snap["stale"], snap["unfilled"] = fb["stale"], fb["unfilled"]
    snap["warnings"] = memory.profile(root)[2] if own and safefs.exists(root, root / ".harness" / "profile.md") else []
    if previous == snap:
        return None, snap
    previous = previous if isinstance(previous, dict) else {}
    lines = []
    if repo is not None:
        if snap["branch"] is None:
            state = "Detached HEAD at %s" % (snap["head"][:7] or "an unknown commit")
        else:
            state = "Branch %s%s" % (snap["branch"], "" if snap["head"] else " (no commits yet)")
        if snap.get("dirty") is not None:
            state += ", %d uncommitted file%s" % (snap["dirty"], "" if snap["dirty"] == 1 else "s")
        lines.append(state + ".")
    if snap["task"]:
        lines.append("Last task log: %s." % snap["task"])
    if previous:
        new = [d for d in snap["decisions"] if d not in previous.get("decisions", [])]
        if new:
            lines.append("Decisions recorded since the last session: %s." % "; ".join(new[:3]))
        changed = []
        old_head, head = previous.get("head"), snap.get("head")
        if old_head and head and old_head != head:
            log = _git(root, "log", "--no-show-signature", "--format=%H", "%s..HEAD" % old_head)
            if log is not None:
                count = len(log.split())
                changed.append("%d new commit%s" % (count, "" if count == 1 else "s") if count else "HEAD moved to another line of history")
        deps = [d for d in snap["deps"] if d not in previous.get("deps", [])]
        if deps:
            changed.append("new dependencies %s" % _short(deps))
        if changed:
            lines.append("Since the last session: %s." % "; ".join(changed))
    if snap.get("stale"):
        lines.append("Stale memory sections (their sources changed): %s." % _short(snap["stale"]))
    if snap.get("unfilled"):
        lines.append("Unfilled memory sections: %s." % _short(snap["unfilled"]))
    for w in snap["warnings"]:
        lines.append("Profile: %s." % w)
    if not lines:
        return None, snap
    cap = budget("session_summary_chars", 1200)
    text = "Project state at session start (facts from ai-dotfiles):\n" + "\n".join("- " + l for l in lines)
    if len(text) > cap:
        text = text[:cap - 3].rsplit(" ", 1)[0] + "..."
    return text, snap


# --- subagent brief -------------------------------------------------------------------

def area_of(paths, areas, root):
    """The code area the given absolute paths fall in, if they agree on one."""
    hits = []
    for p in paths:
        try:
            rel = Path(p).resolve().relative_to(Path(root).resolve()).as_posix()
        except (OSError, ValueError):
            continue
        for area, folders in areas.items():
            if any(rel == f or rel.startswith(f + "/") for f in folders):
                hits.append(area)
    return hits[-1] if hits and len(set(hits[-3:])) == 1 else ""


def subagent_brief(root, agent, own, recent):
    """Project facts for a subagent, capped. agent is the subagent's name; recent the files the
    session changed last, used to name the area being worked on."""
    root = Path(root)
    rel = memory.store(root) if own else None
    tags, commands = project.detect_tags(root), project.detect_commands(root)
    parts = ["Project facts for this subagent (from ai-dotfiles):",
             "Stack: %s." % (", ".join(tags) or "not detected")]
    if commands:
        parts.append("Commands: %s." % "; ".join("%s `%s`" % kv for kv in commands.items()))
    areas = detect_areas(root, rel)
    area = area_of(recent, areas, root)
    if area:
        parts.append("Area being worked on: %s (%s)." % (area, ", ".join("%s/" % f for f in areas[area][:3])))
    name = agent.rsplit(":", 1)[-1].lower()
    if rel and name in ("qc-analyst", "tester"):
        traps = memory.pitfalls(memory.pitfalls_text(root, rel))
        parts.append("Known pitfalls: %s." % ("; ".join(traps) if traps else "none recorded"))
    elif name == "architect" and own:
        stage, purpose, _ = memory.profile(root)
        if stage or purpose:
            parts.append("Profile: %s." % "; ".join(x for x in ("stage " + stage if stage else "", purpose) if x))
        titles = memory.decisions(memory.decision_record(root, rel))
        if titles:
            parts.append("Recent decisions: %s." % "; ".join(titles))
    elif rel and name == "security-reviewer":
        notes = memory.section(memory.read(root, rel, "10-security.md"), "Review pointers")[:5]
        names = memory.section(memory.read(root, rel, "10-security.md"), "Configuration names")[:5]
        if notes or names:
            parts.append("Security notes from the bank: %s." % "; ".join(names + notes))
    if safefs.is_regular(root, root / ".harness" / "context.md"):
        parts.append("The project index is .harness/context.md.")
    cap = budget("subagent_brief_chars", 1000)
    text = "\n".join(parts)
    if len(text) > cap:
        text = text[:cap - 3].rsplit(" ", 1)[0] + "..."
    return text


# --- memory notes ---------------------------------------------------------------------

def memory_targets(root, own):
    """Where progress, decisions and pitfalls go in this project, as a phrase, or None."""
    root = Path(root)
    rel = memory.store(root) if own else None
    if rel:
        return ("decisions in %s/bank/04-decisions.md, pitfalls in %s/bank/%s, progress in "
                "%s/bank/12-progress.md or a task log under %s/logs/" % (rel, rel, memory.pitfall_file(root, rel), rel, rel))
    if safefs.is_regular(root, root / ".harness" / "decisions.md"):
        return "decisions in .harness/decisions.md"
    return None


def stop_note(where):
    return ("Files were changed in this turn and no task log was written in the last 30 minutes. If the work "
            "produced progress, a decision or a pitfall worth keeping, record it now (%s), then finish. If nothing "
            "is worth keeping, finish without writing." % where)


def compact_note(where):
    return ("Keep in the summary a short list of the progress, decisions and pitfalls from this session that are "
            "not yet written to the project memory, and carry forward this next step: record them (%s) before "
            "other work." % where)
