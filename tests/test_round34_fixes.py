"""Correctness fixes: lifecycle hook output and what counts as a code change, profile headings,
budget caps, doctor's per-event hook check, the router switch and the mapper, mapper text and
ranking, and harness plan for a Node endpoint task."""
import importlib.util
import json
import os
import re
import subprocess
import sys

from helpers import ROOT, Sandbox, make, trusted_repo
import test_harness_context as thc
import test_hooks
import test_mapper

from engine import doctor, generate, mapper, memory, tokens

BUDGETS = ROOT / "config" / "harness-budgets.json"


class Lifecycle(thc.Base):
    def raw(self, name, root, **extra):
        payload = dict({"hook_event_name": name, "session_id": "s1", "cwd": str(root)}, **extra)
        r = subprocess.run([sys.executable, str(thc.LIFECYCLE)], input=json.dumps(payload), capture_output=True,
                           text=True, env=dict(os.environ), timeout=60)
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        return r.stdout.strip()

    def wrote(self, root, rel):
        self.raw("PostToolUse", root, tool_name="Write", tool_input={"file_path": str(root / rel)})

    def ready(self):
        root = self.shop()
        generate.setup(root, "session")
        os.utime(root / ".harness" / "memory" / "logs" / "hot" / "2026-12-01-t-1.md", (1, 1))
        return root

    def test_stop_and_precompact_print_the_documented_shapes(self):
        # Stop: hookSpecificOutput.additionalContext lets the conversation continue on the note.
        # PreCompact: plain stdout becomes instructions for the compaction summary, under 10,000 characters.
        root = self.ready()
        self.wrote(root, "src/api/orders.ts")
        out = json.loads(self.raw("Stop", root))
        self.assertEqual(list(out), ["hookSpecificOutput"])
        self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "Stop")
        self.assertIn("record it now", out["hookSpecificOutput"]["additionalContext"])
        text = self.raw("PreCompact", root, trigger="manual", custom_instructions=None)
        self.assertTrue(text.startswith("Keep in the summary"), text)
        self.assertLess(len(text), 10000)

    def test_review_output_under_harness_is_not_a_code_change(self):
        root = self.ready()
        for rel in (".harness/reviews/abc.json", ".harness/qc/2026-12-10-cart.md", ".harness/security/2026-12-10-staged.md"):
            self.wrote(root, rel)
        self.assertEqual(self.raw("Stop", root), "")
        self.assertEqual(self.raw("PreCompact", root, trigger="auto", custom_instructions=None), "")
        self.wrote(root, "src/api/orders.ts")
        self.assertIn("record it now", self.raw("Stop", root))


class Profile(Sandbox):
    def profile(self, text, name="p"):
        return memory.profile(make(self.tmp / name, {".harness/profile.md": text}))

    def test_architect_headings_and_one_line_forms(self):
        architect = ("# Project profile\nStage: mvp\nUpdated: 2026-12-01\n\n## Purpose\n\n"
                     "Sell refurbished cameras to hobby photographers.\nA second line.\n\n## Requirements\n"
                     "- Users now: 200 (stated)\n## Growth plan\n")
        stage, purpose, warnings = self.profile(architect)
        self.assertEqual((stage, purpose), ("mvp", "Sell refurbished cameras to hobby photographers."))
        self.assertEqual(warnings, [])
        stage, purpose, _ = self.profile("# Profile\n\n## Stage\n\ngrowth, ten thousand users\n\n## Purpose\nA ledger for shops.\n", "b")
        self.assertEqual((stage, purpose), ("growth, ten thousand users", "A ledger for shops."))
        stage, purpose, warnings = self.profile("# Profile\n\n## Stage\n## Purpose\n\n## Requirements\n- x\n", "c")
        self.assertEqual((stage, purpose), ("", ""), "an empty heading takes nothing from the next section")
        self.assertIn("profile.md names no stage (prototype, mvp, growth, scale)", warnings)
        stage, purpose, _ = self.profile("# Profile\n\nPurpose: sell things online\nStage: mvp, ten shops\n", "d")
        self.assertEqual((stage, purpose), ("mvp, ten shops", "sell things online"))


class Budgets(thc.Base):
    def test_caps_leave_room_for_fieldbook_and_user_text(self):
        caps = json.loads(BUDGETS.read_text())
        self.assertEqual((caps["project_block"], caps["context"]), (450, 700))
        lean_fieldbook_block, user_text = 110, 200
        self.assertLessEqual(caps["project_block"] + caps["context"] + lean_fieldbook_block + user_text,
                             caps["session"]["project_files"])

    def test_generation_trims_to_the_caps(self):
        caps = json.loads(BUDGETS.read_text())
        root = self.shop(extra={"pyproject.toml": "[project]\nname = 'x'\ndependencies = ['django']\n",
                                "Dockerfile": "FROM python:3.12\n", "go.mod": "module x\n", "Cargo.toml": "[package]\n"})
        generate.setup(root, "session")
        bank = root / ".harness" / "memory" / "bank"
        many = "".join("### ADR-%03d: %s\n\n**Status:** active\n\n" % (i, "a long decision title " * 6) for i in range(40))
        (bank / "04-decisions.md").write_text("# Decisions\n\n" + many)
        (bank / "13-errors.md").write_text("# Errors\n\n" + "".join("- pitfall %d %s\n" % (i, "word " * 25) for i in range(40)))
        r = generate.setup(root, "session")
        self.assertLessEqual(tokens((root / ".harness" / "context.md").read_text()), caps["context"])
        self.assertLessEqual(tokens(r["block"]), caps["project_block"])
        block = generate.build_block(["nodejs", "typescript", "react", "python", "django", "docker", "go", "rust"],
                                     {"test": "npm run test", "build": "vite build", "lint": "eslint ."}, "npm",
                                     ".harness/memory/bank/04-decisions.md")
        self.assertLessEqual(tokens(block), caps["project_block"])


class AgentPaths(Sandbox):
    RULE = "the first file, in name order, in `.harness/memory/bank/` whose name contains `error`, `pitfall` or `gotcha`"

    def body(self, name):
        return " ".join((ROOT / "agents" / "definitions" / name).read_text().split())

    def test_qc_and_security_append_where_the_engine_reads(self):
        for name in ("qc-analyst.md", "security-reviewer.md"):
            body = self.body(name)
            self.assertIn(self.RULE, body, name)
            self.assertIn("`%s`" % memory.pitfall_file(self.tmp, None), body, name + ": the fallback file")
            self.assertIn("`.fieldbook/bank/`", body, name + ": the legacy store")
        security = self.body("security-reviewer.md")
        self.assertNotIn("SEC-", security)
        self.assertIn("id: `S<n>`", security)
        self.assertIn("the same id in the report and in the stamp", security)


class DoctorHooks(Sandbox):
    def setup_pairs(self):
        text = (ROOT / "agents" / "claude-code" / "setup.sh").read_text()
        return set(re.findall(r'^\s*\("(\w+)",\s*(?:"[^"]*"|None),\s*"([\w.-]+)",\s*\d+\)', text, re.M))

    def test_each_event_of_each_hook_is_checked(self):
        pairs = self.setup_pairs()
        self.assertIn(("Stop", "project-lifecycle.py"), pairs)
        self.assertEqual(set(doctor.REGISTRATIONS), pairs, "doctor checks what setup.sh registers")
        hooks = make(self.home / ".claude" / "hooks")
        for name in doctor.HOOKS:
            (hooks / name).write_text("#!/bin/sh\n")
            os.chmod(hooks / name, 0o755)
        cfg = {"hooks": {}}
        for event, script in sorted(pairs - {("Stop", "project-lifecycle.py"), ("PreCompact", "project-lifecycle.py")}):
            cfg["hooks"].setdefault(event, []).append({"hooks": [{"type": "command", "command": "python3 %s" % (hooks / script)}]})
        (self.home / ".claude" / "settings.json").write_text(json.dumps(cfg))
        got = doctor._hooks_registered()
        self.assertEqual(got["project-lifecycle.py"], "not registered in settings.json for PreCompact, Stop")
        self.assertEqual(got["session-start.py"], "")
        cfg["hooks"].pop("SessionStart")
        (self.home / ".claude" / "settings.json").write_text(json.dumps(cfg))
        self.assertEqual(doctor._hooks_registered()["session-start.py"], "not registered in settings.json")


class RouterOffKeepsTheMapper(test_hooks.HookCase):
    def rows(self):
        path = self.shared / "logs" / "mapper.jsonl"
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []

    def test_router_switch_leaves_the_mapper_running(self):
        repo = trusted_repo(self.docs / "store", files=test_mapper.PROJECT)
        prompt = "why did we pick postgres instead of dynamodb for the orders table"
        self.prompt("yes", cwd=repo)
        payload = {"prompt": prompt, "cwd": str(repo), "session_id": "s1"}
        self.run_hook(test_hooks.PROMPT_HOOK, payload, env={"AI_ROUTER_OFF": "1"})
        self.assertEqual([r["mode"] for r in self.rows()], ["shadow"], "shadow log written with the switch on")
        (self.shared / "router.off").write_text("")
        (self.shared / "mapper.live").write_text("")
        out = self.run_hook(test_hooks.PROMPT_HOOK, dict(payload, session_id="s2"))
        text = out["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Project knowledge for this prompt", text)
        self.assertNotIn("For this task", text)
        self.assertNotIn("systemMessage", out)
        self.assertIsNone(self.run_hook(test_hooks.PROMPT_HOOK, dict(payload, prompt="/review", session_id="s3")))


class MapperText(Sandbox):
    def test_underscores_inside_identifiers_survive(self):
        text = ("# Stack\n\n## The DB_PATH setting\n\nRun `tests/test_core.py` after changing DB_PATH in _config_; "
                "**always** set it. _[source: `src/db_conn.py`]_\n")
        card = next(c for c in mapper.chunk(".harness/memory/bank/02-stack.md", "bank", text)
                    if c["heading"] == "The DB_PATH setting")
        self.assertTrue(card["summary"].startswith("Run tests/test_core.py after changing DB_PATH in config; always set it."),
                        card["summary"])
        got = set(mapper.terms("DB_PATH getUserName"))
        for word in ("db_path", "db", "path", "getusername", "get", "user", "name"):
            self.assertIn(mapper._stem(word), got)
        self.assertEqual(mapper._plain("`__init__.py` and DB_PATH, _a note_"), "__init__.py and DB_PATH, a note")
        root = make(self.tmp / "p", {".harness/memory/bank/02-stack.md": text,
                                     ".harness/memory/bank/03-other.md": "# Other\n\n## Paths\n\nNothing about databases.\n"})
        mapper.build(root)
        r = mapper.query(root, "where is DB_PATH read")
        self.assertEqual(r["chunks"][0]["heading"], "The DB_PATH setting")


# What fieldbook writes for a small Express service, trimmed: the commit subjects in conventions and
# activity are where a plain word match on "add" used to come from.
NODE_BANK = {
    ".harness/memory/bank/03-conventions.md": """# Conventions

## Tooling

- `.eslintrc.json`
- `.prettierrc`

## Commit messages

Commit subjects commonly start with `add`, `fix`.

Recent subjects:

- `add order totals`
- `add user signup`
- `fix cart rounding`
- `add health check`
""",
    ".harness/memory/bank/04-decisions.md": """# Decisions

### ADR-001: Use Postgres for orders

**Status:** active

Orders need multi-row transactions.
""",
    ".harness/memory/bank/08-system-patterns.md": """# System patterns

<!-- BEGIN fieldbook:generated:system-patterns -->
## HTTP routes

- GET /orders _[source: `src/routes/orders.js`]_
- POST /orders _[source: `src/routes/orders.js`]_
- GET /users/:id _[source: `src/routes/users.js`]_

## Data models

### Order

- `id`
- `total`

_Source: detected model definition._

## Queues and jobs

_Nothing detected._

## External services and frameworks

- express _[source: `package.json`]_
<!-- END fieldbook:generated:system-patterns -->
""",
    ".harness/memory/bank/09-active-context.md": """# Active context

## Current branch

- `main` _[source: git]_

## Activity

- 14 commits in the last 30 days _[source: git log]_

Recent commit subjects:

- `add orders endpoint pagination` _[source: git log]_
- `add signup` _[source: git log]_
- `fix totals` _[source: git log]_
""",
    ".harness/memory/bank/12-progress.md": """# Progress

## Next steps

- Add a new admin page for refunds.
""",
    ".harness/memory/bank/features/orders.md": """# Feature: orders

## What user need does this feature serve?

Customers place and track orders.

<!-- BEGIN fieldbook:generated:feature:orders -->
## Detected routes

- GET /orders _[source: `src/routes/orders.js`]_
- POST /orders _[source: `src/routes/orders.js`]_
<!-- END fieldbook:generated:feature:orders -->
""",
}


class MapperRanking(Sandbox):
    def bank(self):
        files = dict(NODE_BANK)
        files[".claude/rules/api.md"] = ("---\npaths:\n  - \"src/routes/**/*\"\n---\n%s -->\n\n# API\n\nFolders: `src/routes/`.\n\n"
                                        "Facts from the memory bank:\n- GET /orders\n- POST /orders\n- GET /users/:id\n"
                                        % mapper.AREA_MARKER)
        root = make(self.tmp / "node", files)
        mapper.build(root)
        return root

    def test_an_endpoint_task_finds_routes_and_the_api_rule(self):
        root = self.bank()
        r = mapper.query(root, "add an endpoint")
        top = ["%s#%s" % (c["file"], c["heading"]) for c in r["chunks"]][:3]
        self.assertIn(".harness/memory/bank/08-system-patterns.md#HTTP routes", top)
        self.assertIn(".claude/rules/api.md#API", top)
        self.assertNotIn(".harness/memory/bank/03-conventions.md#Commit messages", top)
        self.assertNotIn(".harness/memory/bank/09-active-context.md#Activity", top)
        index = mapper.load(root)
        matched = {index[0]["cards"][i]["file"] for i in mapper.score(index, "add a route")}
        self.assertIn(".harness/memory/bank/features/orders.md", matched, "fieldbook's bank/features/ is indexed")

    def test_generic_verbs_alone_match_nothing_and_synonyms_rank_below_the_word(self):
        root = self.bank()
        self.assertEqual(mapper.query(root, "add a new one and update it")["chunks"], [])
        weights = mapper.query_terms("add tests for the database")
        self.assertNotIn("add", weights)
        self.assertEqual(weights[mapper._stem("test")], 1.0)
        self.assertLess(weights[mapper._stem("spec")], 1.0)
        self.assertLess(weights[mapper._stem("schema")], 1.0)


def load_cm():
    spec = importlib.util.spec_from_file_location("context_manager_r34", str(ROOT / "bin" / "context-manager.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class PlanForANodeEndpoint(Sandbox):
    def project(self):
        files = {"package.json": json.dumps({"name": "shop", "dependencies": {"express": "4"}, "scripts": {"test": "jest"}}),
                 ".harness/memory/config.yml": "version: 1\n"}
        for name in ("01-architecture", "02-stack", "03-conventions", "04-decisions", "05-glossary", "06-gotchas",
                     "07-project-brief", "09-active-context", "10-security", "11-product-context", "12-progress",
                     "13-errors"):
            files[".harness/memory/bank/%s.md" % name] = "# %s\n\nSome text.\n" % name
        files[".harness/memory/bank/08-system-patterns.md"] = NODE_BANK[".harness/memory/bank/08-system-patterns.md"]
        return make(self.tmp / "shop", files)

    def test_router_skill_is_not_always_on_and_every_bank_file_is_a_candidate(self):
        cm = load_cm()
        root = self.project()
        result = cm.plan("add an endpoint to the orders API", root, tier_flag="standard")
        skills = [i["name"] for i in result["selected"]["skills"]]
        self.assertNotIn("model-router", skills)
        for name in ("api-design", "nodejs-patterns", "javascript-patterns"):
            self.assertIn(name, skills)
        self.assertLessEqual(result["used"]["skills"], result["budget"]["skills"])
        self.assertIn("08-system-patterns.md", [i["name"] for i in result["selected"]["memory"]])
        skipped = {s["name"] for s in result["skipped"]}
        self.assertIn("13-errors.md", skipped | {i["name"] for i in result["selected"]["memory"]},
                      "a bank file outside 01-06 is considered")
        model = cm.plan("which model tier should I use, opus or haiku, for this refactor", root, tier_flag="standard")
        self.assertIn("model-router", [i["name"] for i in model["selected"]["skills"]])
