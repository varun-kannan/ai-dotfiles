"""Generated project skills in .claude/skills/project-*/SKILL.md: which appear, what they say,
when they are rewritten, the description budget, local mode, removal and doctor."""
import json
import time
from unittest import mock

from helpers import commit_all, git, git_init, trusted_repo

from engine import doctor, generate, skills, tokens
from test_harness_context import BANK, Base

NODE = {
    "package.json": json.dumps({"scripts": {"test": "jest", "dev": "nodemon src/app.js", "seed": "node scripts/seed.js",
                                            "lint": "eslint ."},
                                "dependencies": {"express": "4", "zod": "3"}}),
    "package-lock.json": "{}",
    "src/app.js": "const express = require('express');\nconst users = require('./routes/users');\n"
                  "const app = express();\napp.use('/users', users);\n",
    "src/routes/users.js": "const { z } = require('zod');\nconst router = require('express').Router();\n"
                           "router.get('/', list);\nrouter.post('/', create);\nmodule.exports = router;\n",
    "src/controllers/users.js": "exports.list = () => {};\n",
    "tests/users.test.js": "test('lists users', () => {});\n",
}
PYTHON = {
    "pyproject.toml": "[project]\nname = 'tool'\n\n[tool.pytest.ini_options]\naddopts = '-q'\n",
    "requirements.txt": "pytest\n",
    "tool/__init__.py": "",
    "tool/core.py": "def run():\n    return 1\n",
    "tests/test_core.py": "def test_run():\n    pass\n",
}


def skill(root, name):
    path = root / ".claude" / "skills" / name / "SKILL.md"
    return path.read_text() if path.exists() else None


def generated(root):
    folder = root / ".claude" / "skills"
    return sorted(p.name for p in folder.iterdir()) if folder.exists() else []


class ProjectSkills(Base):
    def repo(self, files, name="app", trusted=True):
        root = (trusted_repo if trusted else git_init)(self.docs / name, files=files)
        commit_all(root)
        return root

    def test_node_repo_with_routes_gets_run_test_and_add_endpoint(self):
        root = self.repo(NODE)
        generate.setup(root, "session")
        self.assertEqual(generated(root), ["project-add-endpoint", "project-run-test"])
        run = skill(root, "project-run-test")
        self.assertTrue(run.startswith("---\nname: project-run-test\ndescription: "))
        self.assertIn(skills.SKILL_MARK, run)
        for line in ("- dependencies: `npm install`", "- dev: `npm run dev`", "- seed: `npm run seed`",
                     "- test: `npm run test`", "- lint: `npm run lint`"):
            self.assertIn(line, run)
        self.assertIn("Known pitfalls: `.harness/memory/bank/06-gotchas.md`.", run, "points at the bank instead of copying it")
        endpoint = skill(root, "project-add-endpoint")
        self.assertIn("- `src/routes/users.js`: GET /, POST /", endpoint)
        self.assertIn("`src/controllers/users.js`", endpoint)
        self.assertIn("Route files are registered in `src/app.js`.", endpoint)
        self.assertIn("Validation: zod, as in `src/routes/users.js`.", endpoint)
        self.assertIn("Add a test like `tests/users.test.js`, then run `npm run test`.", endpoint)
        self.assertIn("`.harness/memory/bank/08-system-patterns.md`", endpoint)
        self.assertNotIn("router.get", endpoint, "paths, not pasted code")
        for text in (run, endpoint):
            self.assertLessEqual(len(text), 1500)
            self.assertLess(len(skills.description(text)), 200)
            text.encode("ascii")
            self.assertNotIn("@", text)

    def test_bank_routes_add_route_files_the_source_scan_missed(self):
        root = self.repo({"package.json": json.dumps({"scripts": {"test": "vitest"}}), "src/api/orders.ts": "x\n"})
        generate.setup(root, "session")
        endpoint = skill(root, "project-add-endpoint")
        self.assertIn("- `src/api/orders.ts`: GET /orders, POST /orders", endpoint, "from 08-system-patterns.md")

    def test_python_repo_without_routes_gets_only_run_test(self):
        root = self.repo(PYTHON)
        generate.setup(root, "session")
        self.assertEqual(generated(root), ["project-run-test"])
        run = skill(root, "project-run-test")
        self.assertIn("- dependencies: `pip install -r requirements.txt`", run)
        self.assertIn("- test: `pytest`", run)
        self.assertNotIn("npm", run)

    def test_fastapi_routes_get_add_endpoint(self):
        root = self.repo(dict(PYTHON, **{
            "requirements.txt": "pytest\nfastapi\npydantic\n",
            "tool/routers/items.py": "from pydantic import BaseModel\nfrom fastapi import APIRouter\nrouter = APIRouter()\n\n"
                                     "@router.get('/items/{item_id}')\ndef read(item_id: int):\n    return {}\n",
            "tool/main.py": "from fastapi import FastAPI\nfrom tool.routers import items\napp = FastAPI()\n"
                            "app.include_router(items.router)\n",
            "tests/test_items.py": "def test_read():\n    pass\n"}))
        generate.setup(root, "session")
        text = skill(root, "project-add-endpoint")
        self.assertIn("- `tool/routers/items.py`: GET /items/{item_id}", text)
        self.assertIn("Route files are registered in `tool/main.py`.", text)
        self.assertIn("Validation: pydantic, as in `tool/routers/items.py`.", text)
        self.assertIn("Add a test like `tests/test_items.py`, then run `pytest`.", text)

    def test_nothing_detectable_gets_no_skills(self):
        root = self.repo({"notes.md": "# notes\n"})
        r = generate.setup(root, "session")
        self.assertIn(r["action"], ("setup", "updated"), r["notes"])
        self.assertFalse((root / ".claude" / "skills").exists())

    def test_react_components_get_add_component(self):
        root = self.repo({"package.json": json.dumps({"scripts": {"test": "vitest"}, "dependencies": {"react": "18"}}),
                          "src/components/Button.tsx": "export function Button() {}\n",
                          "src/components/Card.tsx": "export function Card() {}\n",
                          "src/components/Button.test.tsx": "test('x', () => {});\n",
                          "src/client.ts": "export const users = () => api.get('/users');\n"})
        generate.setup(root, "session")
        self.assertEqual(generated(root), ["project-add-component", "project-run-test"],
                         "a frontend call to api.get is not a route")
        text = skill(root, "project-add-component")
        self.assertIn("`src/components/Button.tsx`", text)
        self.assertIn("Add a test like `src/components/Button.test.tsx`.", text)
        self.assertIn("Run `npm run test`.", text)
        self.assertLessEqual(len(text), 1500)

    def test_hand_written_skills_survive_refresh_and_remove(self):
        root = self.repo(dict(NODE, **{".claude/skills/x/SKILL.md": "---\nname: x\ndescription: mine\n---\n",
                                       ".claude/skills/project-run-test/SKILL.md": "# my own recipe\n"}))
        generate.setup(root, "session")
        generate.setup(root, "manual", force=True)
        self.assertEqual(skill(root, "x"), "---\nname: x\ndescription: mine\n---\n")
        self.assertEqual(skill(root, "project-run-test"), "# my own recipe\n", "a file without the marker is yours")
        self.assertIn(skills.SKILL_MARK, skill(root, "project-add-endpoint"))
        generate.remove(root)
        self.assertEqual(generated(root), ["project-run-test", "x"])
        self.assertEqual(skill(root, "x"), "---\nname: x\ndescription: mine\n---\n")
        self.assertEqual(skill(root, "project-run-test"), "# my own recipe\n")

    def test_remove_deletes_generated_skill_folders(self):
        root = self.repo(NODE)
        generate.setup(root, "session")
        generate.remove(root)
        self.assertFalse((root / ".claude").exists())

    def test_rewritten_only_when_inputs_change(self):
        root = self.repo(NODE)
        generate.setup(root, "session")
        run = root / ".claude" / "skills" / "project-run-test" / "SKILL.md"
        endpoint = root / ".claude" / "skills" / "project-add-endpoint" / "SKILL.md"
        before = (run.stat().st_mtime_ns, endpoint.stat().st_mtime_ns)
        time.sleep(0.02)
        self.assertEqual(generate.setup(root, "prompt")["action"], "current")
        generate.setup(root, "manual", force=True)
        self.assertEqual((run.stat().st_mtime_ns, endpoint.stat().st_mtime_ns), before, "an unchanged repo rewrites nothing")
        pkg = json.loads((root / "package.json").read_text())
        pkg["scripts"]["db:migrate"] = "knex migrate:latest"
        (root / "package.json").write_text(json.dumps(pkg))
        generate.setup(root, "prompt")
        self.assertIn("- db:migrate: `npm run db:migrate`", run.read_text())
        self.assertEqual(endpoint.stat().st_mtime_ns, before[1], "a skill whose text did not change is not rewritten")
        routes = root / "src" / "routes" / "users.js"
        routes.write_text(routes.read_text().replace("module.exports", "router.delete('/:id', drop);\nmodule.exports"))
        generate.setup(root, "prompt")
        self.assertIn("DELETE /:id", endpoint.read_text(), "a route file is an input the stamp watches")
        git(root, "rm", "-q", "-r", "-f", "src/routes", "src/app.js")
        generate.setup(root, "prompt")
        self.assertFalse(endpoint.parent.exists(), "a skill whose facts are gone is deleted")
        self.assertTrue(run.exists())

    def test_lowest_value_skill_is_dropped_over_the_description_budget(self):
        root = self.repo(NODE)
        with mock.patch.object(skills, "_desc_cap", return_value=40):
            generate.setup(root, "session")
        self.assertEqual(generated(root), ["project-run-test"])
        with mock.patch.object(skills, "_desc_cap", return_value=10):
            generate.setup(root, "manual", force=True)
        self.assertFalse((root / ".claude" / "skills").exists())
        generate.setup(root, "manual", force=True)
        self.assertEqual(generated(root), ["project-add-endpoint", "project-run-test"])

    def test_budget_key_holds_the_generated_descriptions(self):
        caps = json.loads((generate.BASE / "config" / "harness-budgets.json").read_text())
        root = self.repo(dict(NODE, **{"src/components/A.jsx": "x\n", "src/components/B.jsx": "x\n",
                                       "package.json": json.dumps({"scripts": {"test": "jest"},
                                                                   "dependencies": {"react": "18", "express": "4"}})}))
        generate.setup(root, "session")
        self.assertEqual(len(generated(root)), 3)
        total = sum(tokens(skills.description(skill(root, n))) for n in generated(root))
        self.assertLessEqual(total, caps["project_skill_descriptions"])

    def test_excluded_repo_gets_nothing(self):
        root = self.repo(NODE)
        (self.shared / "harness-exclude").write_text(str(root) + "\n")
        self.assertEqual(generate.auto(root, "session")["action"], "skip")
        self.assertFalse((root / ".claude").exists())

    def test_local_mode_skills_are_hidden_from_git(self):
        root = self.repo(NODE, name="theirs", trusted=False)
        generate.setup(root, "session")
        self.assertEqual(generated(root), ["project-add-endpoint", "project-run-test"])
        self.assertEqual(self.status(root), "", "nothing shows in git status")
        exclude = (root / ".git" / "info" / "exclude").read_text()
        self.assertIn("/.claude/skills/project-run-test/SKILL.md", exclude)
        self.assertNotIn(".harness/memory", skill(root, "project-run-test"), "a bank that is not yours is not named")
        generate.trust(root)
        generate.setup(root, "session")
        self.assertNotIn("/.claude/skills/", (root / ".git" / "info" / "exclude").read_text(),
                         "trusting the repo drops the skill lines from info/exclude")
        self.assertEqual(generated(root), ["project-add-endpoint", "project-run-test"])

    def test_local_mode_skips_skills_the_repository_would_show(self):
        root = self.repo(dict(NODE, **{".gitignore": "!.claude/skills/project-run-test/SKILL.md\n"}), name="shows",
                         trusted=False)
        r = generate.setup(root, "session")
        self.assertFalse((root / ".claude" / "skills").exists())
        self.assertTrue(any("project skills not written" in n for n in r["notes"]), r["notes"])
        self.assertEqual(self.status(root), "")

    def test_doctor_lists_generated_skills_with_their_size(self):
        root = self.repo(NODE)
        generate.setup(root, "session")
        generate.FIELDBOOK_OVERRIDE = None
        text = "\n".join(doctor.run(str(root))[0])
        self.assertRegex(text, r"ok +project skill descriptions +\d+ / 300")
        self.assertRegex(text, r"ok +skill project-run-test \(when used\) +\d+")
        self.assertRegex(text, r"ok +skill project-add-endpoint \(when used\) +\d+")

    def test_project_text_cannot_add_imports_or_odd_paths(self):
        root = self.repo({"package.json": json.dumps({"scripts": {"test": "jest"}}),
                          "src/routes/a.js": "router.get('/x@evil.md', h);\nrouter.get('/y" + chr(0x202E) + "', h);\n"
                                         "router.get('/ok', h);\n",
                          "src/routes/b c.js": "router.get('/hidden', h);\n"})
        generate.setup(root, "session")
        text = skill(root, "project-add-endpoint")
        self.assertNotIn("@", text)
        self.assertIn("GET /ok", text)
        self.assertNotIn("/x", text, "a route that is not one plain token is left out, not rewritten")
        self.assertNotIn("b c.js", text, "a file name with odd characters is not named")
        self.assertNotIn(chr(0x202E), text)
        text.encode("ascii")


if __name__ == "__main__":
    import unittest
    unittest.main()
