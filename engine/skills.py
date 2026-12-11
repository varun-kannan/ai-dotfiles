"""Project skills: short recipes Claude Code loads from .claude/skills/<name>/SKILL.md.

  project-run-test        install, run, seed and test, from commands the project's files define
  project-add-endpoint    only when HTTP routes are found: route files, handler, validation, tests
  project-add-component   a React component, when a components folder clearly repeats one shape
  project-add-module      a CLI command or a service, the same way

A skill is written only when its facts exist. A guessed recipe would cost its description in
every session and send an agent the wrong way, so a missing step is left out, not filled in.
Skills point at source paths and bank files instead of copying them.

Text from the project reaches a skill only as a path made of plain names (context.PART per part)
or through memory.clean(), for the reasons the area rules have: Claude Code reads an "@" as an
import, and a hostile repository picks its own file names and route strings.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

from . import context, memory, project, safefs, tokens

SKILL_MARK = "<!-- ai-dotfiles:project-skill. Generated from the project files and memory bank; rewritten when they change. Delete this line to keep your edits. -->"
# Highest value first: when the descriptions are over their budget the last one goes first.
NAMES = ("project-run-test", "project-add-endpoint", "project-add-component", "project-add-module")
FILES = tuple(".claude/skills/%s/SKILL.md" % n for n in NAMES)
CODE_EXT = {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".py", ".go", ".java", ".kt", ".rb", ".php"}
JS_EXT = {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"}
SKIP = project.SKIP_PARTS | {"coverage", "out", "tmp"}
WALK_DEPTH = 6
WALK_LIMIT = 3000
READ_LIMIT = 300          # source files read per run; a skill needs a few examples, not the whole tree
FILE_BYTES = 200000
API_FOLDERS = set(context.AREAS["api"][1])
TEST_FOLDERS = {"tests", "test", "__tests__", "spec", "specs", "e2e"}
TEST_NAME = re.compile(r"(?:^test_.+\.py$|_test\.(?:py|go)$|\.(?:test|spec)\.[cm]?[jt]sx?$|Tests?\.(?:java|kt)$)")
GENERIC_STEMS = {"index", "main", "app", "server", "routes", "router", "api", "urls", "views", "__init__", "mod"}
# (extensions, pattern with groups method and path). Backticks and quotes end a path, so none reaches a skill.
# Only server-side object names: a frontend's api.get('/users') or client.get('/users') is a call, not a route.
ROUTES = (
    (JS_EXT, re.compile(r"\b(?:app|router|server|routes|fastify)\.(get|post|put|patch|delete)\(\s*[\"'`](/[^\"'`\s]{0,100})")),
    ({".py"}, re.compile(r"@(?:app|api|router|bp|blueprint|\w+_(?:router|bp|blueprint))\.(get|post|put|patch|delete|route)"
                         r"\(\s*[\"'](/[^\"'`\s]{0,100})")),
    ({".java", ".kt"}, re.compile(r"@(Get|Post|Put|Patch|Delete|Request)Mapping\(\s*(?:(?:value|path)\s*=\s*)?[\"'](/[^\"'`\s]{0,100})")),
    ({".go"}, re.compile(r"\.(GET|POST|PUT|PATCH|DELETE|HandleFunc|Handle)\(\s*\"(/[^\"'`\s]{0,100})\"")),
    # chi and fiber spell methods in title case, as HTTP clients do; only router-like names count.
    ({".go"}, re.compile(r"\b(?:r|router|mux|app|api|e|g|group|v\d|sub|srv|server)\.(Get|Post|Put|Patch|Delete)"
                         r"\(\s*\"(/[^\"'`\s]{0,100})\"")),
)
# A Spring mapping with no path of its own (@GetMapping on a method): the class mapping's path.
BARE_MAPPING = re.compile(r"@(Get|Post|Put|Patch|Delete)Mapping(?:\(\s*\))?(?![\w(])")
JVM_ROOTS = ("src/main/java/", "src/main/kotlin/")
JVM_DEPTH = 12            # a package path (com/acme/api/controller) sits below the source root
NEXT_ROUTE = re.compile(r"(?:^|/)app/((?:[A-Za-z0-9_][A-Za-z0-9._-]*/)*)route\.[jt]s$")
NEXT_METHOD = re.compile(r"(?m)^[ \t]*export[ \t]+(?:async[ \t]+)?(?:function[ \t]*\*?[ \t]*|const[ \t]+|let[ \t]+)"
                         r"(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\b")
# The area rules apply the same rule to the bank's routes, so both read it from context.
ROUTE_TOKEN = context.ROUTE_TOKEN
VALIDATORS = ("zod", "joi", "yup", "express-validator", "celebrate", "ajv", "class-validator", "valibot",
              "pydantic", "marshmallow")
MOUNT = re.compile(r"\.use\(|include_router\(|register_blueprint\(|\.register\(")
# package.json scripts and Makefile targets beyond the ones project.detect_commands reads, by step.
SCRIPT_STEPS = (("install", ("setup",)), ("run", ("serve",)),
                ("seed", ("seed", "db:seed", "migrate", "db:migrate", "db:setup", "db:push")),
                ("test", ("test:unit", "test:e2e", "e2e", "check")))
MAKE_STEPS = (("install", ("install", "setup", "deps")), ("run", ("run", "dev", "serve", "start", "up")),
              ("seed", ("seed", "migrate", "db")))
STEP_OF = {"dev": "run", "start": "run", "test": "test", "lint": "test", "typecheck": "test", "format": "test",
           "check": "test", "build": "test"}
STEP_TITLES = (("install", "Install"), ("run", "Run"), ("seed", "Seed and migrate"), ("test", "Test and check"))


def rel(name):
    return ".claude/skills/%s/SKILL.md" % name


def description(text):
    m = re.search(r"(?m)^description:[ \t]*(.+)$", text or "")
    return m.group(1).strip() if m else ""


def _desc_cap():
    return context.budget("project_skill_descriptions", 300)


def _char_cap():
    return context.budget("project_skill_chars", 1500)


def _code(path):
    return "`%s`" % path


# --- reading the tree --------------------------------------------------------------------

class _Tree:
    """Code files below root, found without following links, and their text read on demand."""

    def __init__(self, root):
        self.root = Path(root)
        self.files = []                  # relative posix paths of code files, plain names only
        self.folders = {}                # folder -> [file names] for code files
        self.dirs = []                   # every folder walked, relative
        self._texts = {}
        self._reads = 0
        self.capped = False              # a walk or read limit was reached
        seen = 0
        queue = [(self.root, ())]
        while queue:
            folder, parts = queue.pop(0)
            try:
                with os.scandir(folder) as entries:
                    names = sorted((e.name, e.is_dir(follow_symlinks=False), e.is_file(follow_symlinks=False))
                                   for e in entries)
            except OSError:
                continue
            for name, is_dir, is_file in names:
                seen += 1
                if seen > WALK_LIMIT:
                    self.capped = True
                    queue = []
                    break
                if name.startswith(".") or not context.PART.match(name):
                    continue
                if is_dir:
                    deep = any(r in "/".join(parts + (name, "")) for r in JVM_ROOTS)
                    if name.lower() not in SKIP and len(parts) + 1 < (JVM_DEPTH if deep else WALK_DEPTH):
                        queue.append((folder / name, parts + (name,)))
                        self.dirs.append("/".join(parts + (name,)))
                elif is_file and os.path.splitext(name)[1] in CODE_EXT:
                    self.files.append("/".join(parts + (name,)))
                    self.folders.setdefault("/".join(parts), []).append(name)

    def text(self, rel):
        if rel not in self._texts:
            if self._reads >= READ_LIMIT:
                self.capped = True
                return ""
            self._reads += 1
            self._texts[rel] = safefs.read_text(self.root, self.root / rel, FILE_BYTES) or ""
        return self._texts[rel]

    def is_test(self, rel):
        parts = rel.split("/")
        return bool(TEST_NAME.search(parts[-1])) or any(p.lower() in TEST_FOLDERS for p in parts[:-1])

    def tests(self):
        return [f for f in self.files if self.is_test(f)]


def _stem(rel):
    return rel.rsplit("/", 1)[-1].split(".", 1)[0]


def _test_for(tree, stems, needles=()):
    """A test file whose name carries one of stems, else one whose text holds one of needles."""
    tests = tree.tests()
    for stem in stems:
        if len(stem) >= 3 and stem.lower() not in GENERIC_STEMS:
            for t in tests:
                if stem.lower() in t.rsplit("/", 1)[-1].lower():
                    return t
    needles = [n for n in needles if len(n) > 1]
    for t in tests[:60]:
        body = tree.text(t)
        if any(("'%s'" % n) in body or ('"%s"' % n) in body or ("`%s`" % n) in body for n in needles):
            return t
    return None


# --- commands ----------------------------------------------------------------------------

def commands(root):
    """{step: [(label, command)]} for install, run, seed and test. Every command is built from a fixed
    template and a name the project's files define (a script, a Makefile target, a lock file)."""
    root = Path(root)
    code, prefix = project.code_root(root)
    steps = {s: [] for s, _ in STEP_TITLES}
    seen = set()

    def add(step, label, cmd):
        cmd = prefix + cmd
        if cmd not in seen:
            seen.add(cmd)
            steps[step].append((label, cmd))

    pm = project.package_manager(code)
    if os.path.lexists(code / "package.json"):
        add("install", "dependencies", "%s install" % pm)
    if os.path.lexists(code / "uv.lock"):
        add("install", "dependencies", "uv sync")
    elif os.path.lexists(code / "poetry.lock"):
        add("install", "dependencies", "poetry install")
    elif os.path.lexists(code / "Pipfile"):
        add("install", "dependencies", "pipenv install")
    elif os.path.lexists(code / "requirements.txt"):
        add("install", "dependencies", "pip install -r requirements.txt")
    elif re.search(r"(?m)^\[project\]", project._read(code, "pyproject.toml")):
        dev = re.search(r"(?ms)^\[project\.optional-dependencies\][^\[]*^dev\s*=", project._read(code, "pyproject.toml"))
        add("install", "dependencies", "pip install -e '.[dev]'" if dev else "pip install -e .")
    for name, cmd in (("go.mod", "go mod download"), ("Gemfile", "bundle install"), ("composer.json", "composer install")):
        if os.path.lexists(code / name):
            add("install", "dependencies", cmd)

    scripts = project._dict(project._read_json(code, "package.json").get("scripts"))
    for step, keys in SCRIPT_STEPS:
        for key in keys:
            if isinstance(scripts.get(key), str):
                add(step, key, "%s run %s" % (pm, key))
    targets = project.makefile_targets(code)
    for step, keys in MAKE_STEPS:
        for key in keys:
            if key in targets:
                add(step, key, "make %s" % key)
    if os.path.lexists(code / "manage.py"):
        add("run", "server", "python manage.py runserver")
        add("seed", "migrate", "python manage.py migrate")
    if os.path.lexists(code / "alembic.ini"):
        add("seed", "migrate", "alembic upgrade head")
    if any(os.path.lexists(code / n) for n in ("docker-compose.yml", "docker-compose.yaml", "compose.yaml", "compose.yml")):
        add("run", "containers", "docker compose up")

    detected = project.detect_commands(root)
    for key in ("dev", "start", "test", "lint", "typecheck", "format", "check", "build"):
        if key in detected and detected[key] not in seen:
            seen.add(detected[key])
            steps[STEP_OF[key]].append((key, detected[key]))
    if os.path.lexists(code / "tox.ini") and not any(label == "test" for label, _ in steps["test"]):
        add("test", "test", "tox")
    return {s: c for s, c in steps.items() if c}


# --- routes ------------------------------------------------------------------------------

def _plain(path):
    return bool(path) and all(context.PART.match(p) for p in path.split("/"))


def routes(root, tree, store, mounts=None):
    """{route file: [route]} from the source and, when the bank is the user's, its HTTP routes section.
    mounts, when given, gets {route file: file that registers it} from the bank's "X mounts Y" sources."""
    found = {}

    def add(path, method, route):
        if ROUTE_TOKEN.match(route) and len(route) <= 80 and memory.clean(route, 80) == route:
            items = found.setdefault(path, [])
            entry = "%s %s" % (method.upper(), route)
            if entry not in items:
                items.append(entry)

    order = sorted((f for f in tree.files if not tree.is_test(f)),
                   key=lambda f: (not any(p.lower() in API_FOLDERS for p in f.split("/")[:-1]), f.count("/"), f))
    for f in order:
        m = NEXT_ROUTE.search(f)
        if m:
            for method in dict.fromkeys(NEXT_METHOD.findall(tree.text(f))) or ["ANY"]:
                add(f, method, "/" + m.group(1).rstrip("/"))
            continue
        ext = os.path.splitext(f)[1]
        for exts, pattern in ROUTES:
            if ext in exts:
                for method, route in pattern.findall(tree.text(f)):
                    add(f, "ANY" if method.lower() in ("route", "request", "handlefunc", "handle") else method, route)
        if ext in (".java", ".kt"):
            for method in BARE_MAPPING.findall(tree.text(f)):
                add(f, method, "/")
    scanned = set(found)
    if store:
        text = memory.read(root, store, "08-system-patterns.md")
        m = re.search(r"(?mi)^##[ \t]+HTTP routes[ \t]*$", text)
        if m:
            rest = text[m.end():]
            nxt = re.search(r"(?m)^##[ \t]", rest)
            for line in memory.bullets(rest[:nxt.start()] if nxt else rest):
                src = re.search(r"source:\s*`([^`]+)`", line)
                fact = re.match(r"(GET|POST|PUT|PATCH|DELETE|ANY)[ \t]+(/\S*)", line)
                # fieldbook writes a mounted router's source as "app.js mounts routes/users.js": the
                # last file holds the routes, the one before it registers that file.
                files = src.group(1).split(" mounts ") if src else []
                if not fact or not files or not all(_plain(f) and safefs.is_regular(root, Path(root) / f) for f in files):
                    continue
                if files[-1] in scanned:
                    continue                  # the scan read that file: its routes are listed as written there
                add(files[-1], fact.group(1), fact.group(2))
                if len(files) > 1 and mounts is not None:
                    mounts.setdefault(files[-1], files[-2])
    return found


def _endpoint(root, tree, store, cmds, deps):
    bank_mounts = {}
    found = routes(root, tree, store, bank_mounts)
    if not found:
        return None, []
    files = sorted(found, key=lambda f: (-len(found[f]), f))
    example = files[0]
    stems = [s for s in dict.fromkeys(_stem(f) for f in files) if s.lower() not in GENERIC_STEMS]
    inputs = list(files[:6]) + sorted({f.rsplit("/", 1)[0] for f in files[:6] if "/" in f})
    handler = next((f for f in tree.files if f not in found and not tree.is_test(f)
                    and f.count("/") and f.split("/")[-2].lower() in ("controllers", "handlers")
                    and _stem(f) in stems), None)
    mount = None
    for stem in stems[:3]:
        name = re.escape(stem)
        # JS require/import of a path ending in the stem; Python "from a.b import stem", "from a.stem import x", "import a.stem".
        imports = re.compile(r"(?m)(?:require\(\s*|from\s+|import\s+)[\"'][^\"'\n]*\b%s(?:\.[cm]?[jt]s)?[\"']"
                             r"|^[ \t]*from\s+[\w.]+\s+import\s+[^\n]*\b%s\b|^[ \t]*from\s+[\w.]*\b%s\s+import"
                             r"|^[ \t]*import\s+[\w.]*\b%s\b" % (name, name, name, name))
        mount = next((f for f in tree.files if not tree.is_test(f) and f != handler
                      and _stem(f) != stem and MOUNT.search(tree.text(f)) and imports.search(tree.text(f))), None)
        if mount:
            break
    if not mount:
        mount = next((bank_mounts[f] for f in files if f in bank_mounts and bank_mounts[f] not in found), None)
    lib, lib_file = next((v for v in VALIDATORS if v in deps), None), None
    if lib:
        word = re.compile(r"(?<![\w-])%s(?![\w-])" % re.escape(lib))
        lib_file = next((f for f in files + ([handler] if handler else []) if word.search(tree.text(f))), None)
    paths = [r.split(" ", 1)[1] for f in files[:3] for r in found[f]]
    test = _test_for(tree, [_stem(example)] + stems, paths)
    inputs += [f for f in (handler, mount, lib_file, test) if f]
    bank = "%s/bank/08-system-patterns.md" % store if store and safefs.is_regular(
        Path(root), Path(root) / store / "bank" / "08-system-patterns.md") else None

    head = ["# Add an HTTP endpoint", "", "Route files, with routes as written in each (a mounted router's paths are relative to its mount):"]
    listing = ["- %s: %s" % (_code(f), ", ".join(found[f][:3]) + (" and %d more" % (len(found[f]) - 3) if len(found[f]) > 3 else ""))
               for f in files[:4]]
    if len(files) > 4:
        # Past the walk or read limit the scan saw only part of the tree: the count is a floor.
        listing.append("- and %s%d more route files" % ("at least " if tree.capped else "", len(files) - 4))
    facts = []
    if handler:
        facts.append("Handlers live in %s, for example %s." % (_code(handler.rsplit("/", 1)[0] + "/"), _code(handler)))
    if mount:
        facts.append("Route files are registered in %s." % _code(mount))
    if lib:
        facts.append("Validation: %s%s." % (lib, ", as in %s" % _code(lib_file) if lib_file else " (declared in the manifest)"))
    if test:
        facts.append("Tests: %s is the one to copy." % _code(test))
    steps = ["1. Read %s and add the route there, or in a new file beside it written the same way." % _code(example)]
    if handler:
        steps.append("%d. Put the handler in %s, shaped like %s." % (len(steps) + 1, _code(handler.rsplit("/", 1)[0] + "/"), _code(handler)))
    if mount:
        steps.append("%d. A new route file is registered in %s the way the others are." % (len(steps) + 1, _code(mount)))
    if lib:
        steps.append("%d. Validate the request with %s as the existing routes do." % (len(steps) + 1, lib))
    test_cmd = next((c for label, c in cmds.get("test", []) if label == "test"), None)
    if test:
        steps.append("%d. Add a test like %s%s." % (len(steps) + 1, _code(test), ", then run %s" % _code(test_cmd) if test_cmd else ""))
    elif test_cmd:
        steps.append("%d. Run %s." % (len(steps) + 1, _code(test_cmd)))
    more = ["Every detected route: %s." % _code(bank)] if bank else []
    body = head + listing[:1] + [("opt", l) for l in listing[1:]] + ([""] + facts if facts else []) + ["", "Steps:"] + steps \
        + ([""] + [("opt", l) for l in more] if more else [])
    desc = ("Add or change an HTTP endpoint in this project the way its existing routes, handlers and tests "
            "are written. Use when adding a route or API test.")
    return _render("project-add-endpoint", desc, body), inputs


# --- the repeated unit -------------------------------------------------------------------

def _unit_folder(tree, names, exts):
    """The folder named one of names holding the most non-test files of one extension, when it holds two or more."""
    best = None
    for folder, files in tree.folders.items():
        if not folder or folder.rsplit("/", 1)[-1].lower() not in names:
            continue
        by_ext = {}
        for name in files:
            ext = os.path.splitext(name)[1]
            if ext in exts and not tree.is_test(folder + "/" + name) and _stem(name).lower() not in GENERIC_STEMS:
                by_ext.setdefault(ext, []).append(name)
        for ext, items in by_ext.items():
            if len(items) >= 2 and (best is None or len(items) > len(best[1])):
                best = (folder, sorted(items))
    return best


def _module(root, tree, cmds, tags):
    kinds = []
    if "react" in tags:
        kinds.append(("project-add-component", "React component", ("components",), {".jsx", ".tsx", ".js"}))
    kinds += [("project-add-module", "CLI command", ("commands", "cmd", "cli"), CODE_EXT),
              ("project-add-module", "service", ("services",), CODE_EXT)]
    for name, kind, folders, exts in kinds:
        hit = _unit_folder(tree, folders, exts)
        if hit:
            break
    else:
        return None, None, []
    folder, items = hit
    examples = [folder + "/" + n for n in items[:2]]
    test = _test_for(tree, [_stem(e) for e in examples] + [_stem(n) for n in items[2:12]])
    index = next((folder + "/" + n for n in tree.folders.get(folder, [])
                  if _stem(n) in ("index", "__init__") and any(_stem(e) in tree.text(folder + "/" + n) for e in examples)), None)
    base = folder.rsplit("/", 1)[-1]
    imports = re.compile(r"(?m)^[ \t]*(?:import|from|const|let|var|export)\b[^\n]*[\"'./]%s\b" % re.escape(base))
    register = None
    if kind == "CLI command" and not index:
        register = next((f for f in tree.files if not f.startswith(folder + "/") and not tree.is_test(f)
                         and imports.search(tree.text(f))), None)
    inputs = [folder] + examples + [f for f in (test, index, register) if f]
    test_cmd = next((c for label, c in cmds.get("test", []) if label == "test"), None)

    head = ["# Add a %s" % kind, "",
            "%ss live in %s (%d files), for example %s." % (kind[0].upper() + kind[1:], _code(folder + "/"), len(items),
                                                         " and ".join(_code(e) for e in examples))]
    facts = []
    if test:
        facts.append("Tests: %s is the one to copy." % _code(test))
    if index:
        facts.append("Each one is exported from %s." % _code(index))
    if register:
        facts.append("Commands are registered in %s." % _code(register))
    steps = ["1. Read %s and create the new %s beside it in the same shape: file name, exports, structure." % (_code(examples[0]), kind)]
    if index or register:
        steps.append("%d. Add it to %s like the others." % (len(steps) + 1, _code(index or register)))
    if test:
        steps.append("%d. Add a test like %s." % (len(steps) + 1, _code(test)))
    if test_cmd:
        steps.append("%d. Run %s." % (len(steps) + 1, _code(test_cmd)))
    body = head + ([""] + facts if facts else []) + ["", "Steps:"] + steps
    desc = "Add a new %s to this project following the existing ones in %s. Use when creating a %s." % (kind, folder + "/", kind)
    if len(desc) > 190:
        desc = "Add a new %s to this project following the existing ones. Use when creating a %s." % (kind, kind)
    return name, _render(name, desc, body), inputs


# --- rendering ---------------------------------------------------------------------------

def _run_test(root, cmds, store):
    head = ["# Run and test this project", "", "Commands read from the project's own files. Run them from the project root."]
    body = list(head)
    for step, title in STEP_TITLES:
        if cmds.get(step):
            body += ["", "%s:" % title] + ["- %s: %s" % (label, _code(cmd)) for label, cmd in cmds[step]]
    more = []
    if store:
        bank = Path(root) / store / "bank"
        if safefs.is_regular(Path(root), bank / "02-stack.md"):
            more.append("Scripts, test setup and CI: %s." % _code("%s/bank/02-stack.md" % store))
        pitfall = memory.pitfall_files(root, store)
        if pitfall:
            more.append("Known pitfalls: %s." % _code("%s/bank/%s" % (store, pitfall[0])))
    if more:
        body += [""] + [("opt", l) for l in more]
    desc = ("Install, run, seed and test this project with its exact commands. Use when setting it up, "
            "starting it, or running its tests, lint or build.")
    return _render("project-run-test", desc, body)


def _render(name, desc, body):
    """The SKILL.md text. Lines marked optional are dropped from the end until it fits the cap."""
    cap = _char_cap()
    lines = list(body)

    def text():
        out = ["---", "name: %s" % name, "description: %s" % desc, "---", SKILL_MARK, ""]
        out += [l[1] if isinstance(l, tuple) else l for l in lines]
        return "\n".join(out).rstrip() + "\n"

    result = text()
    while len(result) > cap and any(isinstance(l, tuple) for l in lines):
        drop = max(i for i, l in enumerate(lines) if isinstance(l, tuple))
        lines.pop(drop)
        result = text()
    if len(result) > cap:
        result = result[:cap].rsplit("\n", 1)[0] + "\n"
    return result


def build(root, store, tags):
    """({skill name: SKILL.md text}, [relative input paths]). store is the bank folder when the bank
    is the user's own, else None. The inputs are the source files and folders the skills were built
    from; inputs_stamp() over them tells the generator when to rebuild."""
    root = Path(root)
    cmds = commands(root)
    out, inputs = {}, []
    if cmds:
        out["project-run-test"] = _run_test(root, cmds, store)
    tree = _Tree(root)
    text, used = _endpoint(root, tree, store, cmds, set(context.dependencies(root)))
    if text:
        out["project-add-endpoint"] = text
    inputs += used
    name, text, used = _module(root, tree, cmds, tags)
    if text:
        out[name] = text
    inputs += used
    # Folders a first route file or component would be added to, so one appearing is noticed.
    inputs += [d for d in tree.dirs if d.rsplit("/", 1)[-1].lower() in API_FOLDERS | {"components", "src", "app"}]
    cap = _desc_cap()
    while out and sum(tokens(description(t)) for t in out.values()) > cap:
        out.pop([n for n in NAMES if n in out][-1])
    return out, sorted(set(inputs))[:40]


def inputs_stamp(root, inputs):
    """Changes when any of the input files or folders changes, appears or goes. Cheap: one lstat each."""
    if not isinstance(inputs, list) or not inputs:
        return ""
    parts = []
    for rel_path in inputs:
        try:
            st = os.lstat(Path(root) / rel_path)
            parts.append("%s:%d:%d" % (rel_path, st.st_mtime_ns, st.st_size))
        except OSError:
            parts.append("%s:-" % rel_path)
    return "|".join(parts)
