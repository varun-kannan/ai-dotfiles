"""harness doctor: what loads at session start, against the caps, and whether the install is healthy."""
from __future__ import annotations

import glob
import hashlib
import json
import os
import re
import shlex
import subprocess
import time
from pathlib import Path

from . import BASE, SHARED, context, generate, gitsafe, harness_off, memory, project, safefs, skills, token_usage, tokens

# What install.sh copies, as (path in the repo, path in an installed release).
SYNCED = (("bin", "bin"), ("engine", "engine"), ("rules", "rules"), ("config", "config"), ("skills", "skills"),
          ("shell", "shell"), ("agents/definitions", "agents/definitions"))
IGNORED = {".DS_Store", "__pycache__"}
HOOKS = ("session-start.py", "prompt-route.py", "pre-write-guard.sh", "post-write-audit.sh", "project-lifecycle.py",
         "pre-commit-review.sh", "review-guard.sh")
# (event, script) as agents/claude-code/setup.sh registers them; a test keeps the two lists equal.
REGISTRATIONS = (("PreToolUse", "pre-write-guard.sh"), ("PreToolUse", "pre-commit-review.sh"),
                 ("PostToolUse", "post-write-audit.sh"), ("UserPromptSubmit", "prompt-route.py"),
                 ("SessionStart", "session-start.py"), ("PostToolUse", "project-lifecycle.py"),
                 ("PreCompact", "project-lifecycle.py"), ("Stop", "project-lifecycle.py"),
                 ("SubagentStart", "project-lifecycle.py"), ("PreToolUse", "review-guard.sh"),
                 ("PostToolUse", "review-guard.sh"), ("SessionStart", "review-guard.sh"), ("Stop", "review-guard.sh"),
                 ("SessionEnd", "review-guard.sh"), ("ConfigChange", "review-guard.sh"))
IMPORT_RE = re.compile(r"(?m)^@(\S+)\s*$")
GIT_HOOKS = ("pre-commit", "commit-msg", "pre-applypatch", "applypatch-msg", "post-checkout", "post-merge",
             "reference-transaction", "pre-push")
# Built-in commands (/context, /plan) and bundled skills (/review, /design) of Claude Code that a
# file in ~/.claude/commands would clash with; earlier releases shipped all four.
CLAUDE_BUILTINS = ("context", "plan", "review", "design")
# The header lines install.sh's is_ours() recognises, this release's and older ones.
OUR_HOOK = re.compile(r"(?m)^# (?:ai-dotfiles hook: |ai-dotfiles-hook:|strip-ai-attribution - git commit-msg hook"
                      r"|pre-commit - universal output-hygiene gate|Keeps the project harness current)")


def _read_home(path, limit=2_000_000):
    """Read a file the user owns (not project content), capped."""
    try:
        with open(path, "rb") as fh:
            return fh.read(limit).decode("utf-8", errors="replace")
    except OSError:
        return ""


def _listing(path, fallback):
    """Tokens of the line Claude Code lists for a skill, agent or command: "name: description"."""
    text = _read_home(path, 50_000)
    desc = re.search(r"^description:\s*(.+)$", text, re.M)
    if not desc:
        return 0
    name = re.search(r"^name:\s*(.+)$", text.split("\n---", 1)[0], re.M)
    return tokens("%s: %s" % (name.group(1).strip() if name else fallback, desc.group(1)))


def _fallback_name(path):
    return Path(path).parent.name if Path(path).name == "SKILL.md" else Path(path).stem


def _descriptions(pattern):
    return sum(_listing(path, _fallback_name(path)) for path in glob.glob(os.path.expanduser(pattern)))


def _names(folder, suffix=""):
    try:
        return {n[:len(n) - len(suffix)] if suffix else n for n in os.listdir(folder) if n.endswith(suffix)}
    except OSError:
        return set()


def description_shares():
    """(the engine's, yours): description tokens of the skills, agents and commands in ~/.claude.
    One named like a skill, agent or command this release installs counts as the engine's."""
    src = source_repo()
    commands = BASE / "commands" if (BASE / "commands").is_dir() else src / "commands" if src is not None else None
    ours = {"skills": _names(BASE / "skills"), "agents": _names(BASE / "agents" / "definitions", ".md"),
            "commands": _names(commands, ".md") if commands is not None else set()}
    engine = mine = 0
    for kind, pattern, name in (("skills", "~/.claude/skills/*/SKILL.md", lambda p: Path(p).parent.name),
                                ("agents", "~/.claude/agents/*.md", lambda p: Path(p).stem),
                                ("commands", "~/.claude/commands/*.md", lambda p: Path(p).stem)):
        for path in glob.glob(os.path.expanduser(pattern)):
            count = _listing(path, name(path))
            if name(path) in ours[kind]:
                engine += count
            else:
                mine += count
    return engine, mine


def _project_files(root):
    """(path, text) of the project rule files Claude Code loads, following @imports inside the project only."""
    root = Path(root)
    seen, out = set(), []
    queue = [root / n for n in ("CLAUDE.md", "CLAUDE.local.md", ".claude/CLAUDE.md")]
    if not any(safefs.exists(root, p) for p in queue):
        queue.append(root / "AGENTS.md")
    for depth in range(5):
        nxt = []
        for path in queue:
            if path in seen:
                continue
            seen.add(path)
            text = safefs.read_text(root, path)
            if text is None:
                continue
            out.append((path, text))
            for ref in IMPORT_RE.findall(text):
                target = Path(os.path.normpath(str(path.parent / ref)))
                try:
                    target.relative_to(root)
                except ValueError:
                    continue
                nxt.append(target)
        queue = nxt
    return out


def project_tokens(root):
    """Tokens of the project rule files Claude Code loads, following @imports inside the project only."""
    return sum(tokens(text) for _, text in _project_files(root))


FIELDBOOK_BLOCK = re.compile(
    r"(?s)<!-- BEGIN fieldbook:(?:generated:([\w-]+)|rules) -->.*?"
    r"<!-- END fieldbook:(?:generated:\1|rules) -->")


def _generated_part(root, path, text):
    """Tokens of what the engine and the fieldbook it runs wrote into one loaded file."""
    if path == root / ".harness" / "context.md" and text.startswith(context.CONTEXT_MARK):
        return tokens(text)
    if path == root / ".harness" / "AGENTS.md" and generate.block_state(text, generate.BEGIN, generate.END) == "ok":
        return tokens(text)               # the local-mode file is the engine's from its header down
    parts = [m.group(0) for m in FIELDBOOK_BLOCK.finditer(text)]
    for begin, end in ((generate.BEGIN, generate.END), (generate.IMPORT_BEGIN, generate.IMPORT_END)):
        if generate.block_state(text, begin, end) == "ok":
            parts.append(begin + text.split(begin, 1)[1].split(end, 1)[0] + end)
    return sum(tokens(p) for p in parts)


def project_token_shares(root):
    """(the engine's, yours): tokens of the loaded project rule files that the engine and fieldbook
    generated, and of the rest, which is your own CLAUDE.md and AGENTS.md text and its imports."""
    root = Path(root)
    files = _project_files(root)
    engine = sum(min(tokens(text), _generated_part(root, path, text)) for path, text in files)
    return engine, sum(tokens(text) for _, text in files) - engine


def measured_first_turn(root, days=30):
    """Median context size of the first response in recent Claude Code sessions for this project."""
    found = token_usage.sessions(token_usage.transcript_dirs(root), since=time.time() - days * 86400)
    return token_usage.median_first_turn(found)


def _files(base, rel):
    top = Path(base, rel)
    out = {}
    for dirpath, dirnames, filenames in os.walk(top, followlinks=False):
        dirnames[:] = [d for d in dirnames if d not in IGNORED]
        for f in filenames:
            if f in IGNORED or f.endswith(".pyc"):
                continue
            full = Path(dirpath) / f
            out[str(full.relative_to(top))] = full
    return out


def tree_hash(base, installed=False):
    """Hash of exactly what install copies. installed=True reads a release folder's layout."""
    h = hashlib.sha1()
    for src_rel, dst_rel in SYNCED:
        rel = dst_rel if installed else src_rel
        for name, full in sorted(_files(base, rel).items()):
            h.update(("%s/%s" % (dst_rel, name)).encode())
            try:
                h.update(full.read_bytes())
            except OSError:
                h.update(b"<unreadable>")
    return h.hexdigest()


def source_repo():
    src = _read_home(SHARED / "source").strip()
    return Path(src) if src and Path(src, "install.sh").is_file() else None


def _git(src, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["LC_ALL"] = "C"
    git = gitsafe.git_binary()
    if git is None:
        return None
    try:
        return subprocess.run([git, "--no-optional-locks", "-C", str(src)] + list(args), capture_output=True,
                              text=True, timeout=5, env=env, cwd="/", stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None


def _template_dir_set(folder):
    """True when git's global init.templateDir resolves to folder."""
    r = _git(Path.home(), "config", "--global", "--path", "--get", "init.templateDir")
    if r is None or r.returncode != 0 or not r.stdout.strip():
        return False
    return os.path.realpath(r.stdout.strip()) == os.path.realpath(str(folder))


def _our_hook(data):
    return data is not None and bool(OUR_HOOK.search(b"\n".join(data.split(b"\n")[:6]).decode("utf-8", "replace")))


def release_hooks():
    """{name: bytes} of this release's git hooks: the template copy install.sh wrote, else the
    hooks folder next to this engine, else the source repo's; {} when none is whole."""
    folders = []
    template = Path.home() / ".git-templates" / "hooks"
    if _template_dir_set(template.parent):
        folders.append(template)
    folders.append(BASE / "hooks" / "git")
    src = source_repo()
    if src is not None:
        folders.append(src / "hooks" / "git")
    # The source copy still holds the placeholders install.sh fills in (install_release); its
    # python3 is the first in the fixed folders, as gitsafe.program finds it.
    quote = lambda v: v.replace("'", "'\\''").encode()
    fill = ((b"@AI_RULES_DIR@", quote(os.path.abspath(str(SHARED)))),
            (b"@AI_RULES_PYTHON@", quote(gitsafe.program("python3") or "")))
    for folder in folders:
        found = {n: safefs.read_small(folder / n, 1_000_000) for n in GIT_HOOKS}
        for token, value in fill:
            found = {n: v.replace(token, value) if v else v for n, v in found.items()}
        if all(_our_hook(v) for v in found.values()):
            return found
    return {}


def repo_hooks_dir(repo):
    """The hooks folder git runs for repo (the common one, for a worktree), or None when a
    core.hooksPath hands the hooks to something else or git cannot say."""
    # config --get only reads config files; hardening would replace the value asked about.
    r = gitsafe.run(repo, "config", "--get", "core.hooksPath", harden=False)
    if r is None or (r.returncode == 0 and r.stdout.strip()):
        return None
    r = gitsafe.run(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if r is None or r.returncode != 0 or not r.stdout.strip():
        return None
    return Path(r.stdout.strip()) / "hooks"


def repo_hooks(repo, want=None):
    """(state, names) for the engine's git hooks in repo: "current"; "stale" with the hooks that
    differ from this release's or are missing next to the others; "none" when the repo has none
    of them; "other" when git runs another hooks folder or there is nothing to compare with."""
    want = release_hooks() if want is None else want
    folder = repo_hooks_dir(repo)
    if not want or folder is None:
        return "other", []
    have = {n: safefs.read_small(folder / n, 1_000_000) for n in GIT_HOOKS}
    ours = [n for n in GIT_HOOKS if _our_hook(have[n])]
    if not ours:
        return "none", []
    # A hook that is someone else's, or a symlink, was left alone by install.sh on purpose, and so
    # was an am hook whose partner it left alone; neither is stale.
    partner = {"pre-applypatch": "pre-commit", "applypatch-msg": "commit-msg"}
    missing = [n for n in GIT_HOOKS if not os.path.lexists(folder / n) and (n not in partner or partner[n] in ours)]
    stale = [n for n in GIT_HOOKS if (n in ours and have[n] != want[n]) or n in missing]
    return ("stale", stale) if stale else ("current", [])


# The hooks that run the commit gate: a hook manager that calls none of them leaves a gap.
GATE_HOOKS = ("pre-commit", "reference-transaction", "pre-push")
# The file a user edits to add a command to each manager's pre-commit, and how to name it.
MANAGERS = {"husky": ((".husky/pre-commit",), ".husky/pre-commit"),
            "lefthook": (("lefthook.yml", "lefthook.yaml", ".lefthook.yml", ".lefthook.yaml"), "lefthook.yml"),
            "pre-commit": ((".pre-commit-config.yaml",), "a local hook in .pre-commit-config.yaml")}


def repo_hook_manager_warning(repo):
    """One line when the pre-commit git runs in repo is not the engine's and does not call it, or
    None. The text is fixed: the hooks path and hook contents come from the repo."""
    if not _our_hook(safefs.read_small(Path.home() / ".git-templates" / "hooks" / "pre-commit", 1_000_000)):
        return None
    return hooks_path_gap(repo)


def hooks_path_gap(repo):
    """repo_hook_manager_warning's line without its check that the engine's template hook is
    installed: the Claude Code hook holds commands that may commit while this is not None and
    core.hooksPath is set."""
    found = gate_hooks_missing(repo)
    return found[1] if found else None


def gate_hooks_missing(repo):
    """(names, line): the gate's hooks (GATE_HOOKS) that the hooks git runs in repo leave out, and
    hooks_path_gap's line about them; None when none is left out."""
    r = gitsafe.run(repo, "config", "--get", "core.hooksPath", harden=False)
    value = r.stdout.strip() if r is not None and r.returncode == 0 else ""
    folder = repo_hooks_dir(repo) if not value else None
    if value:
        # The hardening sets core.hooksPath to /dev/null; the repo's value, given last, wins.
        r = gitsafe.run(repo, "-c", "core.hooksPath=" + value, "rev-parse", "--path-format=absolute", "--git-path", "hooks")
        folder = Path(r.stdout.strip()) if r is not None and r.returncode == 0 and r.stdout.strip() else None
    if folder is None:
        return None
    def read(name):
        data = safefs.read_small(folder / name, 1_000_000)
        if data is None and os.path.islink(folder / name):
            # A hooks folder of links to the template is common; read the link's target, capped.
            data = safefs.read_small(os.path.realpath(folder / name), 1_000_000)
        return data

    hook = read("pre-commit")
    if not value and (hook is None or _our_hook(hook)):
        return None     # the repo's own hooks folder: missing or stale engine hooks are repo_hooks' report
    body = (hook or b"").lower()
    if "husky" in (value + str(folder)).lower() or b"husky" in body:
        tool = "husky"
    elif b"lefthook" in body or (hook is not None and any(safefs.exists(repo, Path(repo) / n) for n in MANAGERS["lefthook"][0])):
        tool = "lefthook"
    elif b"pre-commit.com" in body or b"pre_commit" in body or (hook is not None and safefs.exists(repo, Path(repo) / ".pre-commit-config.yaml")):
        tool = "pre-commit"
    else:
        tool = None
    configs = [(safefs.read_text(repo, Path(repo) / n) or "").encode()
               for n in (MANAGERS[tool][0] if tool and tool != "husky" else ())]
    missing = []
    for name in GATE_HOOKS:
        data = hook if name == "pre-commit" else read(name)
        if data is None and not value:
            continue    # missing engine hooks in the repo's own folder are repo_hooks' report
        legacy = safefs.read_small(folder / (name + ".legacy"), 1_000_000)
        # husky runs .husky/<name> only through its stub in the hooks folder, and it makes no
        # reference-transaction stub: without one, .husky/<name> is never run.
        husky = [(safefs.read_text(repo, Path(repo) / ".husky" / name) or "").encode()] \
            if tool == "husky" and data is not None else []
        chain = b".git-templates/hooks/" + name.encode()
        if _our_hook(data) or _our_hook(legacy) or any(f and chain in f for f in [data, legacy] + husky + configs):
            continue
        missing.append(name)
    if not missing:
        return None
    return missing, _gap_line(tool, missing)


def _gap_line(tool, missing):
    unchecked = ", ".join({"pre-commit": "commit", "reference-transaction": "branch update",
                           "pre-push": "push"}[m] for m in missing)
    named = ", ".join(missing)
    hook = missing[0] if len(missing) == 1 else "<hook>"
    where = {"husky": ".husky/" + hook, None: "the hooks there"}.get(tool, MANAGERS.get(tool, ("", ""))[1])
    if tool == "husky" and "reference-transaction" in missing:
        # husky makes no stub for it, so .husky/reference-transaction alone never runs.
        where = ("an executable .husky/_/reference-transaction (husky makes none)" if len(missing) == 1 else
                 where + " (.husky/_/<hook> for reference-transaction)")
    who = (tool + " replaces") if tool else "core.hooksPath leaves out"
    return "%s the engine's %s (no secret check at %s); call ~/.git-templates/hooks/%s from %s" % (
        who, named, unchecked, hook, where)


def update_hooks_command(repo):
    src = source_repo()
    script = str(src / "install.sh") if src is not None else "./install.sh"
    layout = project.git_layout(repo)
    checkout = layout[1].parent if layout and layout[1].name == ".git" else Path(repo)
    return "%s --existing-repos %s" % (shlex.quote(script), shlex.quote(str(checkout)))


def source_head(src):
    """(commit, clean) of the source repo, or (None, False)."""
    head = _git(src, "rev-parse", "HEAD")
    status = _git(src, "status", "--porcelain")
    if head is None or status is None or head.returncode != 0 or status.returncode != 0:
        return None, False
    return head.stdout.strip() or None, not status.stdout.strip()


LOCAL_COMMIT = ("commit: ", "commit (amend): ", "commit (initial): ")


def committed_here(src, installed, head):
    """True when every step from the installed commit to HEAD was a commit made in this checkout.

    Read from the reflog. Commits that arrived by pull, merge, fetch, checkout, reset or
    rebase came from somewhere else and are not installed without a deliberate ./install.sh.
    """
    try:
        with open(Path(src) / ".git" / "logs" / "HEAD", encoding="utf-8", errors="replace") as fh:
            entries = fh.read().splitlines()[-2000:]
    except OSError:
        return False
    steps = []
    for line in entries:
        meta, _, message = line.partition("\t")
        parts = meta.split(" ")
        if len(parts) >= 2:
            steps.append((parts[1], message))
    starts = [i for i, (new, _) in enumerate(steps) if new == installed]
    if not starts:
        return False
    later = steps[starts[-1] + 1:]
    return bool(later) and later[-1][0] == head and all(m.startswith(LOCAL_COMMIT) for _, m in later)


def update_allowed(src):
    """True when the source repo's HEAD is local work worth telling the owner about at session start.

    Only a clean tree, on the branch that was installed, at a commit that descends
    from the installed one through commits made in this checkout. Nothing is installed
    on this answer: the owner runs ./install.sh.
    """
    head, clean = source_head(src)
    installed = _read_home(SHARED / "installed-commit").strip()
    branch = _read_home(SHARED / "installed-branch").strip()
    if not head or not clean or head == installed or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", installed):
        return False
    cur = _git(src, "symbolic-ref", "--short", "HEAD")
    anc = _git(src, "merge-base", "--is-ancestor", installed, head)
    return cur is not None and anc is not None and cur.stdout.strip() == branch and anc.returncode == 0 \
        and committed_here(src, installed, head)


def _words(command):
    try:
        return [os.path.expanduser(os.path.expandvars(w)) for w in shlex.split(command)]
    except ValueError:
        return []


def _hooks_registered():
    """{hook name: problem or ""} from ~/.claude/settings.json and the hook files themselves."""
    out = {}
    try:
        cfg = json.loads(_read_home(Path.home() / ".claude" / "settings.json") or "{}")
    except ValueError:
        return {h: "settings.json is not valid JSON" for h in HOOKS}
    commands = []
    hooks = cfg.get("hooks") if isinstance(cfg, dict) else None
    for event, groups in hooks.items() if isinstance(hooks, dict) else ():
        for group in groups if isinstance(groups, list) else []:
            for hook in (group.get("hooks") or []) if isinstance(group, dict) else []:
                if isinstance(hook, dict) and isinstance(hook.get("command"), str):
                    commands.append((event, hook["command"]))
    for name in HOOKS:
        path = str(Path.home() / ".claude" / "hooks" / name)
        # project-lifecycle.py serves four events: present under one of them is not enough.
        missing = [e for e, script in REGISTRATIONS if script == name
                   and not any(e == event and path in _words(c) for event, c in commands)]
        wanted = [e for e, script in REGISTRATIONS if script == name]
        if missing and len(missing) == len(wanted):
            out[name] = "not registered in settings.json"
        elif missing:
            out[name] = "not registered in settings.json for %s" % ", ".join(sorted(missing))
        elif not os.access(path, os.X_OK):
            out[name] = "registered but the file is missing or not executable"
        else:
            out[name] = ""
    return out


def fieldbook_status(root, state):
    """memory.doctor() for a project where the engine may run fieldbook and that has a store, else None."""
    if state.get("mode", "full") != "full" or not memory.fieldbook_store(root) or not generate.owns_memory(root, state):
        return None
    if project.enclosing_repo(root) is not None and generate.fieldbook_blocker(root) is not None:
        return None
    return memory.doctor(generate.find_fieldbook(), root)


def memory_lines(root, state, fb):
    """(mark, text) rows on where the project's memory is and how fresh fieldbook says it is."""
    rel = memory.store(root)
    if not rel:
        return [("--", "no fieldbook store (%s)" % (".harness/decisions.md holds decisions"
                                                   if safefs.exists(root, root / ".harness" / "decisions.md") else "none yet"))]
    rows = [("ok", "store %s" % rel)]
    note = generate.bank_note(root, state)
    if note:
        rows.append(("--", note))
    if fb is None:
        return rows + [("--", "freshness not checked: fieldbook is not run in this project")]
    if fb["state"] == "missing":
        return rows + [("--", "freshness not checked: fieldbook binary not found")]
    if fb["state"] == "outdated":
        return rows + [("WARN", "fieldbook is outdated, rebuild it (it has no `doctor --json`, so memory stays in %s)" % rel)]
    if fb["state"] == "timeout":
        return rows + [("--", "freshness not checked: `fieldbook doctor --json` did not answer within %d s" % memory.DOCTOR_TIMEOUT)]
    if rel == memory.LEGACY_STORE:
        rows.append(("--", "memory is still in .fieldbook/; fieldbook moves it at the next session start or `harness init`"))
    if fb["state"] == "uninitialized":
        return rows
    rows.append(("ok" if not fb["stale"] else "--", "stale sections: %s" % (", ".join(fb["stale"]) or "none")))
    rows.append(("ok" if not fb["unfilled"] else "--", "unfilled sections: %s" % (", ".join(fb["unfilled"]) or "none")))
    if fb["hooks"]:
        rows.append(("ok" if fb["hooks"].count(" ok") == fb["hooks"].count(",") + 1 else "--", "fieldbook hooks: " + fb["hooks"]))
    return rows


def git_version_line():
    """git 2.28 added the reference-transaction hook the commit gate uses to see branch moves."""
    r = gitsafe.run(Path.home(), "--version", harden=False)
    found = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", r.stdout) if r is not None and r.returncode == 0 else None
    if found is None:
        return "  WARN git did not report its version; the commit gate needs git 2.28 or later"
    version = found.group(0)
    if (int(found.group(1)), int(found.group(2))) < (2, 28):
        return "  WARN git %s is older than 2.28, so the commit gate's reference-transaction hook never runs; update git" % version
    return "  ok   git %s" % version


def run(cwd):
    """Return (lines, failed)."""
    try:
        caps = json.loads(_read_home(BASE / "config" / "harness-budgets.json") or "{}")
    except ValueError:
        caps = {}
    session = caps.get("session", {})
    lines, failed = [], False

    def row(label, value, cap=None, note=""):
        nonlocal failed
        over = cap is not None and value > cap
        failed = failed or over
        lines.append("  %-4s %-36s %6d%s%s" % ("OVER" if over else "ok", label, value,
                                              " / %d" % cap if cap is not None else "", "  " + note if note else ""))

    lines.append("Loaded at every session start (estimated tokens)")
    global_rules = tokens(_read_home(Path.home() / ".claude" / "CLAUDE.md"))
    row("global rules (~/.claude/CLAUDE.md)", global_rules, session.get("global_rules"))
    # The cap is for what the engine installs; skills, agents and commands of your own are shown beside it.
    desc, own_desc = description_shares()
    row("skill, agent, command descriptions", desc, session.get("descriptions"))
    if own_desc:
        lines.append("  %-4s %-36s %6d  not counted against the cap" % ("--", "your own skills, agents, commands", own_desc))
    desc += own_desc

    root, why = project.locate(cwd)
    for folder in [project.canonical(cwd)] + list(project.canonical(cwd).parents):
        if folder == project.home():
            break
        if os.path.lexists(folder / ".git") and project.is_container(folder) and project.empty_git_repo(folder):
            lines.append("  WARN empty git repository on container folder %s; remove its .git folder if it is stray" % folder)
    harness_total = global_rules + desc
    if root is None:
        lines.append("  --   no project here (%s)" % why)
    else:
        ptok, user_project = project_token_shares(root)
        harness_total += ptok + user_project
        # The cap is for what the engine and fieldbook write; your own text is shown beside it.
        row("engine project files (%s)" % root.name, ptok, session.get("project_files"))
        if user_project:
            lines.append("  %-4s %-36s %6d  not counted against the cap" % ("--", "your CLAUDE.md text and imports", user_project))
        state = generate._load(generate._state_path(root), {})
        # A repo you do not trust is in local mode even when setup was skipped and recorded no mode.
        mode = generate.mode_of(root) if project.enclosing_repo(root) is not None else state.get("mode", "full")
        lines.append("  %-4s mode: %s" % ("--", mode))
        target = generate._paths(root, mode)[0]
        text = safefs.read_text(root, target) or ""
        if generate.block_state(text, generate.BEGIN, generate.END) == "ok":
            block = text.split(generate.BEGIN, 1)[1].split(generate.END, 1)[0]
            row("  of which generated block (%s mode)" % mode, tokens(block), caps.get("project_block"))
        else:
            excluded = project.is_excluded(root, project.engine_excludes(SHARED), skip_file=False) \
                or generate.skip_file_holds(root)
            reason = ("excluded" if excluded else "you removed it; `harness init` brings it back" if state.get("removed")
                      else state.get("blocked") or "not set up yet")
            lines.append("  --   no generated block (%s)" % reason)
        ctx = safefs.read_text(root, root / ".harness" / "context.md")
        if ctx is not None:
            row("  of which .harness/context.md", tokens(ctx), caps.get("context"))
        for rel in generate.AREA_RULES:
            rule = safefs.read_text(root, root / rel)
            if rule is not None and context.RULE_MARK in rule:
                row("area rule %s (when its files are read)" % rel.rsplit("/", 1)[1], tokens(rule), caps.get("area_rule"))
        made = [(n, t) for n, t in ((n, safefs.read_text(root, root / skills.rel(n))) for n in skills.NAMES)
                if t is not None and skills.SKILL_MARK in t]
        if made:
            # Descriptions load at every session start, so they count toward the harness share; a body loads only when used.
            desc_tokens = sum(tokens(skills.description(t)) for _, t in made)
            harness_total += desc_tokens
            row("project skill descriptions", desc_tokens, caps.get("project_skill_descriptions"))
            for name, text in made:
                row("skill %s (when used)" % name, tokens(text))
        own = generate.owns_memory(root, state)
        fb = fieldbook_status(root, state)
        if state.get("setup"):
            trusted = project.enclosing_repo(root) is not None and mode == "full"
            summary = context.session_summary(root, own, trusted, None, fb)[0] or ""
            row("session summary (characters)", len(summary), caps.get("session_summary_chars"))
            brief = max((len(context.subagent_brief(root, a, own, [])) for a in
                         ("general-purpose", "qc-analyst", "tester", "architect", "security-reviewer")), default=0)
            row("subagent brief, longest (characters)", brief, caps.get("subagent_brief_chars"))
        lines.append("")
        lines.append("Project memory")
        for mark, text in memory_lines(root, state, fb):
            lines.append("  %-4s %s" % (mark, text))
        # One read of the transcripts serves both the 30-day median and the 7-day growth check.
        found = token_usage.sessions(token_usage.transcript_dirs(root), since=time.time() - 30 * 86400)
        median, n = token_usage.median_first_turn(found)
        if median:
            lines.append("  %-4s %-36s %6d  measured, median of %d sessions in 30 days" % ("--", "whole first turn", median, n))
            grown = token_usage.grew(found)
            if grown:
                lines.append("  WARN measured first turn grew %d%% over the previous 7-day median (%d -> %d);"
                             % (round(grown["change"] * 100), grown["previous"], grown["recent"]))
                lines.append("       `harness tokens --project %s --compare YYYY-MM-DD` shows the change" % root)
            lines.append("")
            lines.append("Measured: median first-turn context over %d recent sessions here is %d tokens." % (n, median))
            lines.append("The harness accounts for about %d of that. The rest is Claude Code itself, tool and" % harness_total)
            lines.append("MCP schemas, plugins, and the first prompt. `harness tokens --project %s` splits it." % root)

    lines.append("")
    lines.append("Install")
    src = source_repo()
    current = SHARED / "current"
    if src is None:
        lines.append("  --   source repo unknown (run install.sh once)")
    elif not current.exists():
        failed = True
        lines.append("  MISS installed release (~/.ai-rules/current); run ./install.sh")
    else:
        same = tree_hash(src) == tree_hash(current.resolve(), installed=True)
        failed = failed or not same
        lines.append("  %-4s installed copy %s %s" % ("ok" if same else "DIFF", "matches" if same else "differs from", src))
        if not same:
            lines.append("       run ./install.sh there; nothing installs on its own (a session start only says so)")
    claude = (Path.home() / ".claude").is_dir()
    if not claude:
        lines.append("  --   Claude Code is not installed (~/.claude missing); its hooks were not set up")
    for name, problem in (_hooks_registered().items() if claude else ()):
        failed = failed or bool(problem)
        lines.append("  %-4s Claude Code hook %s%s" % ("ok" if not problem else "MISS", name, " (%s)" % problem if problem else ""))
    clashes = [name for name in CLAUDE_BUILTINS if os.path.lexists(Path.home() / ".claude" / "commands" / (name + ".md"))]
    if clashes:
        lines.append("  WARN ~/.claude/commands holds %s, named like Claude Code's own; rename or delete %s" % (
            ", ".join("/" + n for n in clashes), "it" if len(clashes) == 1 else "them"))
    pending = project.pending_excludes(SHARED)
    if pending:
        lines.append("  WARN %d harness-exclude line%s not confirmed, so the commit gate still checks %s: run "
                     "`harness confirm` in your terminal" % (len(pending), "" if len(pending) == 1 else "s",
                                                             "it" if len(pending) == 1 else "them"))
    # The git and shell layers are reported, not failed on: you may have chosen to leave them out.
    lines.append(git_version_line())
    template = Path.home() / ".git-templates" / "hooks"
    missing = [h for h in GIT_HOOKS if not os.access(template / h, os.X_OK)]
    note = " (missing in ~/.git-templates/hooks: %s; new repos get no hooks)" % ", ".join(missing) if missing else ""
    hooks_path = _git(Path.home(), "config", "--global", "--get", "core.hooksPath")
    if not missing and not _template_dir_set(template.parent):
        note = " (git init.templateDir does not point at ~/.git-templates; new repos get no hooks)"
    elif not missing and os.environ.get("GIT_TEMPLATE_DIR"):
        note = " (GIT_TEMPLATE_DIR is set and takes the place of ~/.git-templates; new repos get no hooks)"
    if hooks_path is not None and hooks_path.returncode == 0 and hooks_path.stdout.strip():
        note = " (git core.hooksPath is %s, so git runs the hooks there and not the ones in each repo)" % hooks_path.stdout.strip()
    lines.append("  %-4s git template hooks%s" % ("ok" if not note else "--", note))
    repo = project.enclosing_repo(root) if root is not None else None
    if repo is not None and not project.is_excluded(repo, project.load_excludes(SHARED / "harness-exclude"), skip_file=False):
        # Reported, not failed on: install.sh writes only the template, so a repo hooked by an
        # earlier release keeps its old hooks until you update them; nothing changes them for you.
        state, names = repo_hooks(repo)
        if state == "stale":
            lines.append("  WARN git hooks in %s are from an older release (%s); update them with:" % (repo, ", ".join(names)))
            lines.append("       " + update_hooks_command(repo))
        elif state == "none":
            lines.append("  --   %s has none of the engine's git hooks (it predates the install); to add them:" % repo)
            lines.append("       " + update_hooks_command(repo))
        warning = repo_hook_manager_warning(repo)
        if warning:
            lines.append("  WARN " + warning)
    zshrc = Path(os.environ.get("ZDOTDIR") or Path.home()) / ".zshrc"
    has_trigger = any("shell/harness.zsh" in line.split("#", 1)[0] for line in _read_home(zshrc).splitlines())
    lines.append("  %-4s zsh cd trigger%s" % ("ok" if has_trigger else "--", "" if has_trigger else " (not in %s; only Claude Code and git trigger setup)" % zshrc))
    fb = generate.find_fieldbook()
    lines.append("  %-4s fieldbook binary%s" % ("ok" if fb else "--", "" if fb else " (project memory is skipped without it)"))
    if harness_off():
        lines.append("  --   engine is switched off (~/.ai-rules/harness.off)")
    return lines, failed
