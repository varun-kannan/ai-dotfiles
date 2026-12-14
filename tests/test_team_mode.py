"""Team mode, a committed bank that local setup no longer stops on, hand-written banks and the new code areas."""
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from helpers import ROOT, Sandbox, commit_all, git, git_init, make
from engine import context, doctor, generate

HARNESS = ROOT / "bin" / "harness"
INTEGRATE = Path("/Users/varun/Documents/ai-dotfiles/.worktrees/integrate")
BANK = {"00-index.md": "# Index\n\nWhat each file holds.\n", "01-overview.md": "# Product overview\n",
        "02-architecture.md": "# Architecture\n", "03-decision-log.md": "# Decision log\n\n- 2026-11-02: Use Riverpod for state\n",
        "04-conventions.md": "# Conventions\n", "05-pitfalls.md": "# Pitfalls\n\n- The emulator caches assets\n",
        "06-glossary.md": "no heading here\n", "07-resources.md": "# Resources\n"}
FLUTTER = {"pubspec.yaml": "name: app\n", "lib/domain/user.dart": "", "lib/data/api.dart": "", "lib/state/auth.dart": "",
           "lib/ui/home.dart": ""}
# A path to a Markdown file, or an @ import, in a generated file: each must be a committed file.
LINK = re.compile(r"(?:^@|(?<![\w/~$.-]))(\.?[A-Za-z0-9_-][\w.-]*(?:/[\w.-]+)+\.md|AGENTS\.md|CLAUDE\.md)\b", re.M)


class TeamMode(Sandbox):
    def harness(self, *args):
        return subprocess.run([sys.executable, str(HARNESS), *map(str, args)], capture_output=True, text=True,
                              env=dict(os.environ), timeout=60)

    def team_repo(self, name="team", files=None):
        """A shared repository with a hand-written bank committed under .harness/memory/bank/."""
        self.link_shared()
        shutil.copy(ROOT / "rules" / "RULES.md", self.shared / "RULES.md")
        files = dict(FLUTTER if files is None else files)
        files.update({".harness/memory/bank/" + n: t for n, t in BANK.items()})
        repo = git_init(self.docs / name, files=files)
        commit_all(repo)
        return repo

    def refresh(self, repo):
        r = self.harness("team", "--refresh", repo)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r.stdout

    def tracked(self, repo):
        return [p for p in git(repo, "ls-files").stdout.split("\n") if p]

    def snapshot(self, repo):
        return {p.relative_to(repo).as_posix(): p.read_bytes() for p in repo.rglob("*")
                if p.is_file() and ".git" not in p.relative_to(repo).parts}

    # 1
    def test_committed_bank_does_not_stop_local_setup(self):
        repo = self.team_repo()
        result = generate.setup(repo, "manual")
        self.assertEqual((result["action"], result["mode"]), ("setup", "local"), result)
        self.assertTrue((repo / ".harness" / "context.md").is_file())
        self.assertEqual(self.status(repo), "")
        make(repo, {".harness/memory/bank/08-new.md": "# New\n"})
        self.assertEqual(self.status(repo), "?? .harness/memory/bank/08-new.md\n")

    # 2
    def test_team_mode_lists_the_bank_and_its_decisions_and_pitfalls(self):
        repo = self.team_repo()
        r = self.harness("team", repo)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("(team mode)", r.stdout)
        text = (repo / ".harness" / "context.md").read_text()
        for name in BANK:
            self.assertIn(".harness/memory/bank/" + name, text)
        self.assertIn('Memory bank: "Product overview"', text)
        self.assertIn('Memory bank: "06-glossary.md"', text)
        self.assertIn("| Check or record a decision | .harness/memory/bank/03-decision-log.md |", text)
        self.assertIn("2026-11-02: Use Riverpod for state (recorded in 03-decision-log.md)", text)
        self.assertIn("The emulator caches assets (recorded in 05-pitfalls.md)", text)
        self.assertIn("record a new one there", (repo / "AGENTS.md").read_text())
        self.assertIn(".harness/memory/bank/03-decision-log.md", (repo / "AGENTS.md").read_text())
        self.assertIn("mode      team", self.harness("status", repo).stdout)
        self.assertIn("mode: team", self.harness("doctor", repo).stdout)

    # 3
    def test_unused_bank_is_explained_in_context_and_doctor(self):
        repo = self.team_repo()
        generate.setup(repo, "manual")
        why = "The memory bank in .harness/memory/ is not read: git tracks it"
        self.assertIn(why, (repo / ".harness" / "context.md").read_text())
        lines, _ = doctor.run(str(repo))
        self.assertEqual(len([l for l in lines if why in l]), 1, lines)

    # 4
    def test_flutter_layout_shows_four_areas(self):
        root = make(self.docs / "flutter", FLUTTER)
        self.assertEqual(context.detect_areas(root), {"domain": ["lib/domain"], "data": ["lib/data"],
                                                      "state": ["lib/state"], "ui": ["lib/ui"]})

    def committed_links(self, repo):
        links = set()
        for rel in ("AGENTS.md", "CLAUDE.md", ".harness/context.md"):
            links.update(LINK.findall((repo / rel).read_text()))
        return links

    # 5
    def test_committed_files_carry_no_machine_paths_and_auto_runs_change_nothing(self):
        repo = self.team_repo()
        self.assertEqual(self.harness("team", repo).returncode, 0)
        commit_all(repo)
        self.assertEqual(self.status(repo), "")
        tracked = self.tracked(repo)
        for rel in (".harness/RULES.md", ".harness/rules/security.md", ".harness/context.md", "CLAUDE.md"):
            self.assertIn(rel, tracked)
        self.assertNotIn(".harness/CHANGELOG.md", tracked)
        for rel in tracked:
            text = (repo / rel).read_text(errors="replace")
            for bad in ("~/.ai-rules", "/Users/", "$HOME", str(self.home)):
                self.assertNotIn(bad, text, rel)
        links = self.committed_links(repo)
        self.assertIn(".harness/RULES.md", links)
        self.assertLessEqual(links, set(tracked))
        make(repo, {"lib/state/cart.dart": "", "lib/services/pay.dart": ""})
        commit_all(repo)
        for trigger in ("session", "prompt", "cd", "git"):
            self.assertEqual(self.harness("auto", "--trigger", trigger, "--cwd", repo).returncode, 0)
        self.assertEqual(self.status(repo), "")

    # 6
    def test_fresh_clone_resolves_every_link_without_ai_dotfiles(self):
        repo = self.team_repo()
        self.assertEqual(self.harness("team", repo).returncode, 0)
        commit_all(repo)
        clone = self.tmp / "clone"
        subprocess.run(["git", "clone", "-q", str(repo), str(clone)], check=True, capture_output=True)
        empty = self.tmp / "empty-home"
        empty.mkdir()
        os.environ["HOME"] = str(empty)
        links = self.committed_links(clone)
        self.assertTrue(links)
        for link in links:
            path = (clone / link).resolve()
            self.assertTrue(path.is_file() and clone.resolve() in path.parents, link)

    # 7
    def test_leaving_local_mode_keeps_hand_written_decisions(self):
        line = "2026-10-01: Ship prices in cents, because floats round"
        for target in ("full", "team"):
            repo = self.team_repo(target)
            generate.setup(repo, "manual")
            decisions = repo / ".harness" / "decisions.md"
            decisions.write_text(decisions.read_text() + line + "\n")
            if target == "full":
                generate.trust(repo)
                generate.setup(repo, "manual")
                self.assertIn(line, decisions.read_text())
                self.assertIn("?? .harness/decisions.md", self.status(repo))
            else:
                self.assertEqual(self.harness("team", repo).returncode, 0)
                self.assertFalse(decisions.exists())
                bank = (repo / ".harness/memory/bank/03-decision-log.md").read_text()
                self.assertTrue(bank.startswith(BANK["03-decision-log.md"]), bank)
                self.assertIn(line, bank)

    # 8
    def test_second_refresh_changes_nothing(self):
        repo = self.team_repo()
        self.assertEqual(self.harness("team", repo).returncode, 0)
        before = self.snapshot(repo)
        self.refresh(repo)
        self.assertEqual(self.snapshot(repo), before)

    # 9
    def test_hand_edited_committed_file_is_kept_and_reported(self):
        repo = self.team_repo()
        self.assertEqual(self.harness("team", repo).returncode, 0)
        ctx = repo / ".harness" / "context.md"
        edited = ctx.read_text().replace(context.CONTEXT_MARK + "\n", "") + "\nOur own note.\n"
        ctx.write_text(edited)
        agents = repo / "AGENTS.md"
        agents.write_text(agents.read_text() + "\nTeam rule: no force pushes.\n")
        commit_all(repo)
        out = self.refresh(repo)
        self.assertEqual(ctx.read_text(), edited)
        self.assertIn("Team rule: no force pushes.", agents.read_text())
        self.assertIn(".harness/context.md is not the engine's", out)

    # 10
    def test_old_exclude_block_is_narrowed_and_lines_around_it_kept(self):
        repo = git_init(self.docs / "old", files={"package.json": "{}"})
        exclude = repo / ".git" / "info" / "exclude"
        exclude.parent.mkdir(exist_ok=True)
        exclude.write_text("mine/\n%s\n.harness/\nCLAUDE.local.md\n.harness-skip\n%s\n.harness/\nlast\n"
                           % (generate.EXCLUDE_MARK, generate.EXCLUDE_END))
        generate.setup(repo, "manual")
        lines = exclude.read_text().split("\n")
        start, end = lines.index(generate.EXCLUDE_MARK), lines.index(generate.EXCLUDE_END)
        self.assertEqual(lines[:start], ["mine/"])
        self.assertEqual(lines[end + 1:], [".harness/", "last", ""])
        self.assertNotIn(".harness/", lines[start:end])
        self.assertIn("**/.harness/AGENTS.md", lines[start:end])

    # 11
    def test_existing_layouts_give_the_same_context_as_before(self):
        if not (INTEGRATE / "engine" / "generate.py").is_file():
            self.skipTest("the read-only worktree at df584e7 is not on this machine")
        bank = {".fieldbook/config.yml": "version: 1\n", ".fieldbook/bank/04-decisions.md": "# Decisions\n\n### ADR-001: Use Postgres\n",
                ".fieldbook/bank/13-errors.md": "# Errors\n\n- Port 5432 busy on CI\n"}
        layouts = [("node-local", False, {"package.json": '{"scripts": {"test": "jest"}}', "src/api/a.js": "",
                                          "src/components/b.js": ""}),
                   ("python-local", False, {"pyproject.toml": "[project]\nname = 'x'\n", "tests/test_a.py": ""}),
                   ("routes-full", True, {"package.json": "{}", "routes/a.js": "", "models/b.js": ""}),
                   ("bank-full", True, dict(bank, **{"package.json": "{}", "src/db/a.js": ""})),
                   ("go-full", True, {"go.mod": "module x\n", "cmd/main.go": ""}),
                   ("flutter-local", False, dict(FLUTTER)),
                   ("services-local", False, {"package.json": "{}", "services/a.js": "", "data/b.js": ""}),
                   ("infra-full", True, {"package.json": "{}", "infra/main.tf": "", "workers/q.js": ""})]
        script = ("import json, sys\nsys.path.insert(0, sys.argv[1])\nimport engine\nengine.configure(sys.argv[2])\n"
                  "from engine import generate\nfor root, trusted in json.loads(sys.argv[3]):\n"
                  "    generate.trust(root) if trusted else None\n    generate.setup(root, 'manual')\n")
        runs = {}
        for side, base in (("old", INTEGRATE), ("new", ROOT)):
            todo = [(str(git_init(self.docs / side / name, files=files)), trusted) for name, trusted, files in layouts]
            shared = self.tmp / ("shared-" + side)
            shared.mkdir()
            for part in ("rules", "config"):
                os.symlink(base / part, shared / part)
            env = dict(os.environ, AI_RULES_HOME=str(shared), PYTHONDONTWRITEBYTECODE="1")
            r = subprocess.run([sys.executable, "-I", "-c", script, str(base), str(shared), json.dumps(todo)],
                               capture_output=True, text=True, env=env, timeout=120)
            self.assertEqual(r.returncode, 0, r.stderr)
            runs[side] = {name: (Path(root) / ".harness" / "context.md").read_text()
                          for (name, _, _), (root, _) in zip(layouts, todo)}

        def plain(text, trusted):
            # The new area rows, and in full mode the ~/.ai-rules rows section 4 takes out of committed files.
            text = re.sub(r" Code areas: [^\n]*?\.(?= |\n)", "", text)
            if trusted:
                text = "\n".join(l for l in text.split("\n") if "~/.ai-rules" not in l)
            return text

        changed = []
        for name, trusted, _ in layouts:
            old, new = runs["old"][name], runs["new"][name]
            self.assertEqual(plain(old, trusted), plain(new, trusted), name)
            changed.append(old != new)
        self.assertIn(True, changed)

    def test_ci_template_runs_the_copied_scanners(self):
        repo = self.team_repo()
        r = self.harness("team", "--ci", repo)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        workflow = (repo / ".github/workflows/ai-dotfiles-checks.yml").read_text()
        for uses in re.findall(r"uses: (\S+)", workflow):
            self.assertRegex(uses, r"@[0-9a-f]{40}$")
        conflict = "a\n" + "<" * 7 + " ours\nb\n" + "=" * 7 + "\nc\n" + ">" * 7 + " theirs\n"
        make(repo, {"clean.py": "x = 1\n", "conflict.py": conflict, "hidden.py": "x = 1  # a" + chr(0x200B) + "b\n"})
        gate = [sys.executable, ".github/ai-dotfiles/commit-gate", "--root", ".", "--"]
        hygiene = [sys.executable, ".github/ai-dotfiles/content-hygiene"]
        for cmd, rc in ((gate + ["clean.py"], 0), (gate + ["conflict.py"], 1), (hygiene + ["clean.py"], 0),
                        (hygiene + ["hidden.py"], 1)):
            run = subprocess.run(cmd, cwd=str(repo), capture_output=True, text=True, timeout=60)
            self.assertEqual(run.returncode, rc, (cmd, run.stdout, run.stderr))
        self.assertIn("current", self.harness("team", "--ci", repo).stdout)
