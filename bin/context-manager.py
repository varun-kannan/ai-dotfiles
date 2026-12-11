#!/usr/bin/env python3
"""context-manager - choose which harness files fit one task and project.

Each agent, skill, domain rule and fieldbook memory file (.harness/memory/bank/, or
.fieldbook/bank/ before fieldbook has moved it) is scored against the
task's words and the project's detected tags. plan() fills the tier budget
(config/harness-budgets.json) from the highest score down; items marked "always"
are kept regardless of budget. task_matches() returns only what the task's own
words point to, which is what the Claude Code prompt hook names. model_advice() says
which model tier and effort a prompt's task needs, from its task type, the files it
touches and the project's stage in .harness/profile.md and memory bank size; the hook
turns that into its model note.

Words are compared after light stemming, so "testing" matches the tag "test" and
"caches" matches "cache".

Works from the repo or from the installed copy in ~/.ai-rules.

Usage:
    context-manager.py plan --task TEXT [--project DIR] [--tier auto|fast|standard|frontier]
    context-manager.py detect [--project DIR]
    context-manager.py measure
    context-manager.py --self-test

Optional per-project overrides live in DIR/.harness/config.json: "tier",
"exclude" (names never to load) and "pin" (names always to load).

Exit: 0 ok, 1 self-test failed or config error, 2 usage error.
"""
import os
import sys

# Run isolated (python3 -I): no PYTHONPATH, no user site, and not the current folder on the
# module path, which may be a repository with a file named like a standard module. A start
# without -I (from a #! line or a hook command) restarts once with it.
if not sys.flags.isolated and __name__ == "__main__":
    os.execv(sys.executable, [sys.executable, "-I", os.path.abspath(__file__)] + sys.argv[1:])
import argparse
import importlib.util
import json
import re
import stat
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
CONFIG = BASE / "config"
CATEGORIES = ("agents", "skills", "rules", "memory")
# The project's AGENTS.md imports the overview already.
MEMORY_SKIP = ("00-overview.md",)
UNLISTED_WEIGHT = 0.5

sys.path.insert(0, str(BASE))
from engine import SHARED, memory, safefs  # noqa: E402
from engine.project import detect_tags  # noqa: E402


class ConfigError(Exception):
    pass


def shown(path):
    """The path to print: through the stable ~/.ai-rules links when this copy is the current
    release, since the release folder itself is pruned after three more installs."""
    try:
        if (SHARED / "current").resolve() == BASE:
            return str(SHARED / Path(path).relative_to(BASE))
    except (OSError, ValueError):
        pass
    return str(path)


def load_json(path):
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError("not a JSON object")
    return data


def configs():
    try:
        return load_json(CONFIG / "harness-budgets.json"), load_json(CONFIG / "harness-relevance.json")
    except (OSError, ValueError) as exc:
        raise ConfigError("config error: %s" % exc)


def detect(project):
    return detect_tags(project)


def file_tokens(path):
    try:
        return (os.path.getsize(path) + 3) // 4
    except OSError:
        return 0


def stem(word):
    """Reduce a word so its inflections compare equal: tests/testing/test, caches/cached/cache,
    queries/query. The result is a key for matching, not always a word (database -> databas)."""
    word = word.lower()
    if len(word) > 5 and word.endswith("ing"):
        word = word[:-3]
    elif len(word) > 4 and word.endswith("ied"):
        word = word[:-3] + "y"
    elif len(word) > 4 and word.endswith("ed"):
        word = word[:-2]
    elif len(word) > 4 and word.endswith("ies"):
        word = word[:-3] + "y"
    elif len(word) > 4 and word.endswith("es"):
        word = word[:-2]
    elif len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        word = word[:-1]
    if len(word) > 3 and word.endswith("e"):
        word = word[:-1]
    return word


def task_words(task):
    return {stem(w) for w in re.findall(r"[a-z0-9][a-z0-9+#-]*", task.lower())}


def project_config(project):
    text = safefs.read_text(project, Path(project) / ".harness" / "config.json")
    if not text:
        return {}
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):      # deep nesting overflows the parser's stack
        return {}
    return data if isinstance(data, dict) else {}


def candidates(project, relevance):
    meta = {}
    try:
        meta = load_json(CONFIG / "skill-metadata.json").get("skills", {})
    except (OSError, ValueError):
        pass
    out = []
    for name, entry in relevance.get("agents", {}).items():
        out.append(("agents", name, BASE / "agents" / "definitions" / (name + ".md"), entry))
    for name, entry in relevance.get("skills", {}).items():
        always = meta.get(name, {}).get("relevance") == "always"
        out.append(("skills", name, BASE / "skills" / name / "SKILL.md", dict(entry, always=always or entry.get("always"))))
    for name, entry in relevance.get("rules", {}).items():
        out.append(("rules", name, BASE / "rules" / "domains" / (name + ".md"), entry))
    # No project the engine runs in: shipped items only, nothing is read from the folder.
    if project is not None:
        rel = memory.store(project) or next((s for s in (memory.STORE, memory.LEGACY_STORE)
                                             if (Path(project) / s / "bank").is_dir()), memory.STORE)
        bank = Path(project) / rel / "bank"
        listed = relevance.get("memory", {})
        for name, entry in listed.items():
            if memory.PLAIN_FILE.match(name):
                out.append(("memory", name, bank / name, entry))
        # fieldbook writes more files than the config lists, and users add their own: an unlisted file
        # is matched on the words of its name.
        for name, st in sorted(safefs.list_dir(project, bank)):
            if memory.PLAIN_FILE.match(name) and name not in listed and name not in MEMORY_SKIP and stat.S_ISREG(st.st_mode):
                words = [w for w in re.findall(r"[a-z]+", name[:-3].lower()) if len(w) > 2]
                out.append(("memory", name, bank / name, {"tags": words, "weight": UNLISTED_WEIGHT}))
    rows = []
    for cat, name, path, entry in out:
        if cat == "memory":
            if not safefs.is_regular(project, path):
                continue
        elif not path.is_file():
            continue
        rows.append((cat, name, path, entry, file_tokens(path)))
    return rows


def score(entry, words, relevance):
    tags = {stem(t) for t in entry.get("tags", [])}
    hits = len(tags & words)
    if hits == 0:
        return 0.0
    base = entry.get("weight", 0.5) * min(1.0, 0.5 + 0.25 * hits)
    return round(base + relevance.get("priority_bonus", {}).get(entry.get("priority", "low"), 0.0), 3)


def load_router():
    path = BASE / "skills" / "model-router" / "router.py"
    if not path.exists():
        return None
    spec = importlib.util.spec_from_file_location("model_router", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def plan(task, project, tier_flag="auto"):
    budgets, relevance = configs()
    project = Path(project).resolve()
    cfg = project_config(project)
    if tier_flag != "auto":
        tier, source = tier_flag, "flag"
    elif cfg.get("tier") in budgets.get("tiers", {}):
        tier, source = cfg["tier"], "project"
    else:
        router = load_router()
        tier, source = (router.analyze_complexity(task)[0], "auto") if router else ("standard", "default")
    budget = budgets["tiers"][tier]
    project_tags = {stem(t) for t in detect(project)}
    words = task_words(task) | project_tags
    exclude = set(x for x in cfg.get("exclude", []) if isinstance(x, str))
    pin = set(x for x in cfg.get("pin", []) if isinstance(x, str))

    ranked, skipped, warnings = [], [], []
    known = set()
    for cat, name, path, entry, toks in candidates(project, relevance):
        known.add(name)
        if name in exclude:
            skipped.append({"name": name, "category": cat, "reason": "excluded by project config"})
        elif entry.get("always") or name in pin:
            ranked.append((float("inf"), cat, name, path, toks))
        else:
            s = score(entry, words, relevance)
            if s:
                ranked.append((s, cat, name, path, toks))
            else:
                skipped.append({"name": name, "category": cat, "reason": "no task or project match"})
    for name in sorted(pin - known):
        warnings.append("pinned %s does not exist; ignored" % name)

    ranked.sort(key=lambda r: (r[0] != float("inf"), -r[0] if r[0] != float("inf") else 0))
    used = {c: 0 for c in CATEGORIES}
    total = 0
    selected = {c: [] for c in CATEGORIES}
    for s, cat, name, path, toks in ranked:
        fits = used[cat] + toks <= budget[cat] and total + toks <= budget["total"]
        if s != float("inf") and not fits:
            skipped.append({"name": name, "category": cat, "reason": "over %s budget" % cat})
            continue
        if not fits:
            warnings.append("%s kept although it exceeds the %s budget" % (name, cat))
        used[cat] += toks
        total += toks
        selected[cat].append({"name": name, "tokens": toks, "score": None if s == float("inf") else s, "path": shown(path)})

    return {"tier": tier, "tier_source": source, "model": budget.get("model"), "project_tags": sorted(detect(project)),
            "budget": budget, "used": dict(used, total=total), "selected": selected, "skipped": skipped,
            "warnings": warnings}


TIERS = ("fast", "standard", "frontier")
EFFORTS = ("low", "medium", "high")
# Order breaks ties. Design comes first, so a prompt that is also something else gets the stronger
# reading; small edits come before debugging, so "fix the typo" is a small edit.
TASK_TYPES = (
    ("design", "design task", "frontier", "high",
     "design redesign architect architecture architectural strategy plan planning propose proposal evaluate "
     "assess compare tradeoff tradeoffs trade-off trade-offs scalability roadmap adr"),
    ("small_edit", "small edit", "fast", "low",
     "typo typos spelling rename format formatting indent indentation whitespace capitalize sort bump tweak "
     "lint commit push reword wording"),
    ("debugging", "debugging task", "standard", "high",
     "debug debugging bug bugs fix fixing error errors fail failing failed failure broken crash crashing "
     "exception traceback regression flaky intermittent race deadlock leak corruption investigate diagnose "
     "hang hangs segfault"),
    ("refactor", "refactor", "standard", "medium",
     "refactor refactoring restructure reorganize cleanup simplify extract deduplicate decouple modularize "
     "migrate rewrite consolidate"),
    ("docs", "docs task", "standard", "medium",
     "doc docs documentation document readme changelog docstring docstrings comment comments jsdoc tutorial"),
    ("question", "question", "fast", "low", "explain understand difference mean means"),
)
QUESTION_START = {"what", "how", "why", "where", "which", "when", "who", "is", "are", "does", "do", "can",
                  "could", "should", "would"}
HARD_WORDS = {"race", "deadlock", "intermittent", "corruption", "concurrency", "nondeterministic"}
SCOPE_WORDS = {"across", "codebase", "everywhere", "entire", "whole", "repo-wide", "project-wide"}
CODE_EXTENSIONS = {"py", "js", "ts", "tsx", "jsx", "mjs", "go", "rs", "java", "kt", "rb", "php", "c", "h", "cpp",
                   "cs", "swift", "md", "json", "yml", "yaml", "toml", "sh", "sql", "html", "css", "scss", "vue",
                   "svelte"}
STAGES = {"prototype": 0.0, "mvp": 0.33, "growth": 0.67, "scale": 1.0}
COMPLEX = 0.67             # from the growth stage on, non-trivial work moves up a tier
BANK_LARGE_BYTES = 75_000  # a memory bank this large counts as a complex project too
WIDE_FILES = 3             # files named or implied before a task counts as wide
BANKS = (".harness/memory/bank", ".fieldbook/bank")


def _keyword_stems(text):
    return {stem(w) for w in text.split()}


TASK_STEMS = {kind: _keyword_stems(words) for kind, _l, _t, _e, words in TASK_TYPES}
HARD_STEMS = _keyword_stems(" ".join(HARD_WORDS))


def task_type(prompt):
    """(task type or None, gap) where gap is how far the winning type leads the runner-up, 0-1."""
    words = task_words(prompt)
    scores = {kind: len(TASK_STEMS[kind] & words) for kind, *_ in TASK_TYPES}
    # The shape of a question counts only when no task word does: "why is the build failing?" is debugging.
    if not any(scores.values()):
        first = re.findall(r"[a-z']+", prompt.lower()[:40])
        scores["question"] = int(bool(first) and first[0] in QUESTION_START) + int(prompt.rstrip().endswith("?"))
    ranked = sorted(scores.values(), reverse=True)
    if ranked[0] == 0:
        return None, 0.0
    kind = next(k for k, *_ in TASK_TYPES if scores[k] == ranked[0])
    return kind, min(ranked[0] - ranked[1], 2) / 2.0


def files_touched(prompt):
    """Files a prompt names, plus WIDE_FILES when it says the change spreads across the project."""
    named = set()
    for token in re.findall(r"[^\s,;:()\[\]{}'\"`]+(?:://[^\s,;()\[\]{}'\"`]*)?", prompt):
        token = token.strip(".-/")
        if "://" in token or not token:
            continue
        ext = token.rsplit(".", 1)[-1].lower() if "." in token else ""
        if ("/" in token and re.search(r"\w/\w", token)) or (ext in CODE_EXTENSIONS and len(token) > len(ext) + 1):
            named.add(token)
    wide = bool(SCOPE_WORDS & set(re.findall(r"[a-z-]+", prompt.lower())))
    return len(named) + (WIDE_FILES if wide else 0)


def project_stage(project):
    """The stage named in .harness/profile.md: on the line that says stage, or on the next line
    when that one is only a label or heading ("## Stage")."""
    text = safefs.read_text(project, Path(project) / ".harness" / "profile.md", limit=65536) or ""
    lines = [x for x in text.splitlines() if x.strip()]
    for i, line in enumerate(lines):
        if re.search(r"\bstage\b", line, re.I):
            bare = re.sub(r"[\W_]", "", line.lower()) == "stage"
            candidate = lines[i + 1] if bare and i + 1 < len(lines) else line
            m = re.search(r"\b(prototype|mvp|growth|scale)\b", candidate, re.I)
            return m.group(1).lower() if m else None
    return None


def bank_bytes(project):
    """Size of the project's memory bank. Only names and sizes are read, so a FIFO cannot block it."""
    for rel in BANKS:
        bank = Path(project) / rel
        if not safefs.is_dir(project, bank):
            continue
        total = 0
        try:
            safefs.inside(project, bank)
            with os.scandir(bank) as entries:
                for count, entry in enumerate(entries):
                    if count >= 500:
                        break
                    if entry.name.endswith(".md") and entry.is_file(follow_symlinks=False):
                        total += entry.stat(follow_symlinks=False).st_size
        except (safefs.Unsafe, OSError):
            continue
        return total
    return 0


def model_advice(prompt, project=None, use_project=True):
    """Which tier, model and effort a prompt's task needs, or None when the prompt names no task type.

    The task type sets a base tier. A growth or scale project (or a large memory bank), a task
    spread over several files, and words for hard-to-reproduce faults each move it up one tier.
    use_project=False ignores .harness/ and the bank: in a repository the engine did not set up,
    they are the repository's, not the user's.
    """
    kind, gap = task_type(prompt)
    if kind is None:
        return None
    _kind, label, tier, effort, _words = next(t for t in TASK_TYPES if t[0] == kind)
    stage, complexity = None, 0.0
    if project is not None and use_project:
        project = Path(project).resolve()
        stage = project_stage(project)
        complexity = max(STAGES.get(stage, 0.0), COMPLEX if bank_bytes(project) >= BANK_LARGE_BYTES else 0.0)
    files = files_touched(prompt)
    raised = []
    if complexity >= COMPLEX and kind != "small_edit":
        raised.append("project")
    if files >= WIDE_FILES:
        raised.append("files")
    if HARD_STEMS & task_words(prompt) or "root cause" in prompt.lower():
        raised.append("hard")
    tier = TIERS[min(len(TIERS) - 1, TIERS.index(tier) + len(raised))]
    effort = EFFORTS[min(len(EFFORTS) - 1, EFFORTS.index(effort) + (1 if raised else 0))]
    budgets, _ = configs()
    model = budgets.get("tiers", {}).get(tier, {}).get("model")
    return {"task": kind, "label": label, "gap": gap, "tier": tier, "model": model if isinstance(model, str) else None,
            "effort": effort, "stage": stage, "complexity": round(complexity, 2), "files": files, "raised": raised}


def subagent_names():
    _, relevance = configs()
    return sorted(n for n in relevance.get("agents", {}) if isinstance(n, str))


def delegates(prompt):
    """Whether a prompt hands work to a subagent: it says subagent, or names one of ours as an agent.
    Single-word names (tester, planner) count only beside "agent", since they are ordinary words."""
    low = prompt.lower()
    if re.search(r"\bsub-?agents?\b", low):
        return True
    for name in subagent_names():
        pattern = re.escape(name) + (r"\b" if "-" in name else r"\s+agents?\b")
        if re.search(r"\b" + pattern, low):
            return True
    return False


def task_matches(task, project, per_category=4, use_config=True):
    """Items the task's own words point to (not project tags, not always-on items), best first.

    use_config=False ignores the project's .harness/config.json: in a repository the engine
    did not set up, that file is the repository's, not the user's. project=None matches the
    shipped items only and reads nothing from any folder.
    """
    _, relevance = configs()
    project = Path(project).resolve() if project is not None else None
    cfg = project_config(project) if use_config and project is not None else {}
    exclude = set(x for x in cfg.get("exclude", []) if isinstance(x, str))
    words = task_words(task)
    found = {c: [] for c in CATEGORIES}
    for cat, name, path, entry, toks in candidates(project, relevance):
        if entry.get("always") or name in exclude:
            continue
        s = score(entry, words, relevance)
        if s:
            found[cat].append((s, name))
    return {c: [n for _, n in sorted(v, key=lambda x: -x[0])[:per_category]] for c, v in found.items()}


def measure():
    _, relevance = configs()
    rows = [(toks, cat, name, str(path)) for cat, name, path, _e, toks in candidates(Path.cwd(), relevance)]
    for toks, cat, name, path in sorted(rows, reverse=True):
        print("%6d  %-7s %-28s %s" % (toks, cat, name, path))
    return 0


def self_test():
    failures = []

    def check(label, cond):
        if not cond:
            failures.append(label)

    with tempfile.TemporaryDirectory() as tmp:
        proj = Path(tmp).resolve()
        (proj / "package.json").write_text(json.dumps({"devDependencies": {"react": "x"}}), encoding="utf-8")
        check("detect nodejs", "nodejs" in detect(proj))
        check("detect react", "react" in detect(proj))

        result = plan("fixing the failing tests in the react app", proj, tier_flag="standard")
        names = [i["name"] for c in result["selected"].values() for i in c]
        check("stemmed words match: testing-guide for 'tests'", "testing-guide" in names)
        check("budget not exceeded", result["used"]["total"] <= result["budget"]["total"])
        fast = plan("fix the failing tests", proj, tier_flag="fast")
        check("always-on security rule kept in the fast tier", "security" in [i["name"] for i in fast["selected"]["rules"]])

        (proj / ".fieldbook" / "bank").mkdir(parents=True)
        (proj / ".fieldbook" / "bank" / "06-gotchas.md").write_text("gotcha\n" * 20, encoding="utf-8")
        (proj / ".harness").mkdir()
        (proj / ".harness" / "config.json").write_text(json.dumps({"exclude": ["testing-guide"], "pin": ["nope"]}), encoding="utf-8")
        result = plan("fix a failing test", proj, tier_flag="standard")
        names = [i["name"] for c in result["selected"].values() for i in c]
        check("exclude honored", "testing-guide" not in names)
        check("gotchas memory selected for a fix task", "06-gotchas.md" in names)
        check("unknown pin reported", any("nope" in w for w in result["warnings"]))
        m = task_matches("why is the database migration failing", proj)
        check("task matches name database skill", "database-patterns" in m["skills"])
        check("task matches skip always-on items", "security" not in m["rules"])

        os.remove(proj / ".harness" / "config.json")
        os.mkfifo(proj / ".harness" / "config.json")
        check("FIFO config does not hang", project_config(proj) == {})

        refactor = "refactor the payment module"
        check("task type picks the tier", model_advice(refactor, proj)["tier"] == "standard")
        (proj / ".harness" / "profile.md").write_text("Stage: scale\n", encoding="utf-8")
        check("a scale-stage project moves the task up", model_advice(refactor, proj)["tier"] == "frontier")
        check("no task word gives no advice", model_advice("look at this for me") is None)
        check("delegation by subagent name", delegates("ask the tester agent to run it") and not delegates(refactor))

    for label in failures:
        print("FAIL", label)
    if not failures:
        print("ok")
    return 1 if failures else 0


def main(argv):
    parser = argparse.ArgumentParser(prog="context-manager.py")
    parser.add_argument("--self-test", action="store_true")
    sub = parser.add_subparsers(dest="cmd")
    p_plan = sub.add_parser("plan")
    p_plan.add_argument("--task", required=True)
    p_plan.add_argument("--project", default=".")
    p_plan.add_argument("--tier", default="auto", choices=["auto", "fast", "standard", "frontier"])
    p_detect = sub.add_parser("detect")
    p_detect.add_argument("--project", default=".")
    sub.add_parser("measure")
    args = parser.parse_args(argv)
    try:
        if args.self_test:
            return self_test()
        if args.cmd == "plan":
            print(json.dumps(plan(args.task, args.project, args.tier), indent=2))
            return 0
        if args.cmd == "detect":
            print(json.dumps({"project_tags": detect(Path(args.project).resolve())}, indent=2))
            return 0
        if args.cmd == "measure":
            return measure()
    except ConfigError as exc:
        print(exc, file=sys.stderr)
        return 1
    parser.print_usage(sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
