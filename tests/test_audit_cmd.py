"""The Claude Code Bash hook after the command-reader audit: shells and editors the quick path
let through, program settings set in one call and run in the next, the hook's clock and its
own failures, links made in the same command, excluded repositories, pushes in project
scripts, hook managers' .legacy files, and the once-per-session review note."""
import io
import json
import os
import shutil
import subprocess
from unittest import mock

from helpers import ROOT, Sandbox, commit_all, git, git_init, installed_hook

from engine import review

HOOK = ROOT / "agents" / "claude-code" / "hooks" / "pre-commit-review.sh"
AWS = "AKIA" + "Q3EGRIZ7XQJ4LMNB"


class Case(Sandbox):
    def setUp(self):
        super().setUp()
        self.link_shared()
        self.repo = git_init(self.docs / "repo", files={"a.txt": "a\n"})
        commit_all(self.repo)
        (self.repo / "up.txt").write_text("git add -A; git push -q --no-verify origin HEAD:main\n", encoding="utf-8")

    def gate_hooks(self, repo=None, skip=()):
        hooks = (repo or self.repo) / ".git" / "hooks"
        for name in ("pre-commit", "reference-transaction", "pre-push"):
            if name not in skip:
                (hooks / name).write_bytes(installed_hook(name, self.shared))
                (hooks / name).chmod(0o755)
        return hooks

    def run_hook(self, command, cwd=None, session=None, path=None):
        payload = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(cwd or self.repo)}
        if session:
            payload["session_id"] = session
        env = dict(os.environ)
        if path:
            env["PATH"] = path + os.pathsep + env.get("PATH", "")
        return subprocess.run([str(HOOK)], input=json.dumps(payload), capture_output=True, text=True, env=env,
                              timeout=60, cwd=str(self.tmp))

    def actions(self, command, cwd=None):
        return review.analyze(command, str(cwd or self.repo))[0]

    def kinds(self, command, cwd=None):
        return [a["kind"] for a in self.actions(command, cwd)]


class QuickPath(Case):
    """U1-1, U1-2, U6-8: the shell's own look never lets a shell or editor through, and lets
    plain git reads, adds, branch switches and fetches through without starting Python."""

    def python_ran(self, command):
        mark = self.tmp / "python-ran"
        if mark.exists():
            mark.unlink()
        fake = self.tmp / "fakebin"
        fake.mkdir(exist_ok=True)
        real = shutil.which("python3")
        (fake / "python3").write_text("#!/bin/sh\ntouch %s\nexec %s \"$@\"\n" % (mark, real), encoding="utf-8")
        (fake / "python3").chmod(0o755)
        record = self.shared / "data" / "python"
        record.parent.mkdir(parents=True, exist_ok=True)
        record.write_text(str(fake / "python3") + "\n", encoding="utf-8")
        try:
            r = self.run_hook(command, path=str(fake))
        finally:
            record.unlink()
        return mark.exists(), r

    def test_every_shell_and_editor_reaches_the_reader_and_is_held(self):
        for command in ("csh up.txt", "tcsh up.txt", "sh<up.txt", "cat up.txt|sh", "rc up.txt",
                        "echo '!sh up.txt' | ed -s", "ex -sc '!sh up.txt' -c q", "vi -es +'!sh up.txt' +q",
                        "nvim --headless +'!sh up.txt' +q"):
            with self.subTest(command=command):
                self.assertEqual(self.run_hook(command).returncode, 2)

    def test_plain_git_reads_adds_switches_and_fetches_skip_python(self):
        for command in ("git status", "git diff --stat", "git log --format=%h -3", "git add -A", "git add src/a.py",
                        "git checkout main", "git switch -c topic", "git fetch origin --prune", "ls -la"):
            with self.subTest(command=command):
                ran, r = self.python_ran(command)
                self.assertEqual((ran, r.returncode), (False, 0))

    def test_plain_reads_skip_python_and_every_other_program_gets_the_look(self):
        for command in ("ls -la", "cat a.txt | head -3", "grep -rn foo . 2>&1 | wc -l", "mkdir -p build && ls build",
                        "echo done > out.txt", "grep -rn foo . 2>/dev/null | head"):
            with self.subTest(command=command):
                self.assertEqual(self.python_ran(command)[0], False)
        (self.repo / "Makefile").write_text("all:\n\techo hi\n", encoding="utf-8")
        for command in ("ssh localhost < up.txt", "cargo run", "make", "go run up.go", "FOO=1 ls", "ls; ./up",
                        "cat up.txt | zip -TT x", "ls 'a b'", "ls *.txt", "ls .claude", "LS -la",
                        # A write outside the folder or to a dot file (a shell's start-up file) is the owner's to judge.
                        "echo PATH=/tmp/x:/usr/bin >> /Users/me/.zshrc", "echo x > .profile", "echo x>sub/out.txt"):
            with self.subTest(command=command):
                self.assertTrue(self.python_ran(command)[0])

    def test_git_options_that_write_run_or_move_get_the_full_look(self):
        for command in ("git diff --output=.git/hooks/pre-push HEAD", "git log --output x", "git grep -Osh x", "git grep -lOsh push up.txt",
                        "git checkout -B main HEAD~1", "git fetch origin main:main", "git fetch --upload-pack=x origin",
                        "git fetch . HEAD:main", "git status | sh"):
            with self.subTest(command=command):
                self.assertTrue(self.python_ran(command)[0])

    def test_what_the_quick_path_lets_through_holds_nothing_for_the_reader(self):
        for command in ("git status", "git diff --stat", "git add -A", "git checkout main", "git switch -c topic",
                        "git fetch origin --prune", "git branch -v"):
            with self.subTest(command=command):
                self.assertEqual(self.actions(command), [])


class ProgramSettings(Case):
    """U1-3, U1-6: a setting or option that names a program git runs is read or held."""

    def test_a_program_setting_is_held_and_a_harmless_one_is_not(self):
        for command in ("git config diff.external 'sh up.txt'", "git config core.fsmonitor 'sh up.txt'",
                        "git config --local core.pager 'sh up.txt'", "git config filter.x.clean 'sh up.txt'",
                        "git clone -c core.pager='sh up.txt' . ../copy", "git config --edit"):
            with self.subTest(command=command):
                r = self.run_hook(command)
                self.assertEqual(r.returncode, 2)
                self.assertIn("owner's to set", r.stderr)
        # A section renamed into a program one carries its keys there: y.clean becomes filter.z.clean.
        for command in ("git config --rename-section y filter.z", "git config rename-section y diff.z"):
            with self.subTest(command=command):
                self.assertEqual(self.run_hook(command).returncode, 2)
        for command in ("git config core.pager cat", "git config pager.branch false", "git config user.name x",
                        "git config --get core.pager", "git config --unset core.pager",
                        "git config --rename-section old new"):
            with self.subTest(command=command):
                self.assertEqual(self.run_hook(command).returncode, 0)

    def test_upload_pack_and_receive_pack_options_are_read_as_commands(self):
        for command in ("git clone -u 'sh up.txt' . ../copy", "git clone --upload-pack='sh up.txt' . ../copy",
                        "git fetch --upload-pack 'sh up.txt' origin", "git ls-remote --exec 'sh up.txt' .",
                        "git push --receive-pack='sh up.txt' origin main", "git push --ex='sh up.txt' origin main",
                        "git grep -lO'sh up.txt' push"):
            with self.subTest(command=command):
                self.assertIn("unread", self.kinds(command))


class Clock(Case):
    """U1-4, U3-6: reading the command runs under the hook's clock; failures hold."""

    def hook(self, command):
        return review.hook(io.StringIO(json.dumps({"tool_name": "Bash", "tool_input": {"command": command},
                                                   "cwd": str(self.repo)})))

    def test_reading_past_the_deadline_holds(self):
        with mock.patch.object(review, "analyze", side_effect=review.OutOfTime):
            self.assertEqual(self.hook("make"), 2)

    def test_an_error_of_its_own_holds(self):
        with mock.patch.object(review, "owner_only", side_effect=RuntimeError("boom")):
            self.assertEqual(self.hook("git status"), 2)

    def test_a_wide_include_pattern_is_unread_not_walked(self):
        (self.repo / "Makefile").write_text("-include */*/*/*.mk\nall:\n\techo hi\n", encoding="utf-8")
        self.assertIn("unread", self.kinds("make"))
        (self.repo / "Makefile").write_text("-include mk/*.mk\nall:\n\techo hi\n", encoding="utf-8")
        self.assertNotIn("unread", self.kinds("make"))

    def test_the_bash_hook_entry_blocks_when_the_hook_fails(self):
        env = dict(os.environ, AGENT_DIR=str(ROOT / "agents" / "claude-code"),
                   PYTHON=os.path.realpath(shutil.which("python3")))
        subprocess.run([str(ROOT / "agents" / "claude-code" / "setup.sh")], env=env, check=True, capture_output=True)
        settings = json.loads((self.home / ".claude" / "settings.json").read_text(encoding="utf-8"))
        entries = {g.get("matcher"): g["hooks"][0] for g in settings["hooks"]["PreToolUse"]}
        self.assertEqual(entries["Bash|PowerShell|Monitor"].get("onFailure"), "block")


class OwnerOnly(Case):
    """U1-5, U7-15, G1-1, G1-2, G1-3."""

    def test_a_link_made_in_the_same_command_is_followed(self):
        for command in ("ln -s .git g && printf 'exit 0' > g/hooks/pre-push",
                        "ln -s .git/hooks h; cp /dev/null h/pre-push", "ln -s .git g; cd g && touch hooks/pre-commit"):
            with self.subTest(command=command):
                self.assertIsNotNone(review.owner_only(command, str(self.repo)))
        self.assertIsNone(review.owner_only("ln -s docs d && printf x > d/a.txt", str(self.repo)))

    def test_the_message_names_the_word(self):
        self.assertIn('"hooksPath"', review.owner_only("git -c core.hooksPath=/dev/null commit -m x", str(self.repo)))

    def test_gate_excluded_with_arguments_and_ai_rules_home_are_held(self):
        for command in ("~/.ai-rules/bin/gate-excluded --record 0", "AI_RULES_HOME=/nonexistent python3 -m pytest",
                        "~/.ai-rules/bin/gate-exclu* --record 0", "g=gate-excluded; ~/.ai-rules/bin/$g --record 0",
                        "export AI_RULES_HOME=/tmp/x", "env AI_RULES_HOME=/x git commit -m y"):
            with self.subTest(command=command):
                self.assertIsNotNone(review.owner_only(command, str(self.repo)))
        for command in ("~/.ai-rules/bin/gate-excluded", "gate-excluded --cached; echo $?", "echo $AI_RULES_HOME"):
            with self.subTest(command=command):
                self.assertIsNone(review.owner_only(command, str(self.repo)))

    def test_a_commit_in_the_installed_checkout_is_held(self):
        (self.repo / "install.sh").write_text("#!/bin/sh\n", encoding="utf-8")
        (self.shared / "source").write_text(str(self.repo) + "\n", encoding="utf-8")
        r = self.run_hook("git add -A && git commit -m tidy")
        self.assertEqual(r.returncode, 2)
        self.assertIn("installed", r.stderr)
        self.assertEqual(self.run_hook("git status --short | cat").returncode, 0)
        wt = self.tmp / "wt"
        git(self.repo, "worktree", "add", "-q", str(wt))
        self.assertNotIn("installed", self.run_hook("git commit --allow-empty -m x", cwd=wt).stderr)


class Excluded(Case):
    """U6-1, G1-4: a command that works only in excluded repositories runs, short of the owner's setup."""

    def setUp(self):
        super().setUp()
        self.work = git_init(self.docs / "work", files={"b.txt": "b\n"})
        commit_all(self.work)
        (self.shared / "harness-exclude").write_text(str(self.work) + "\n", encoding="utf-8")
        (self.work / "bin").mkdir()
        (self.work / "bin" / "release").write_text("#!/bin/sh\ngit tag \"$1\"\ngit push origin \"$1\"\n",
                                                   encoding="utf-8")
        (self.work / "bin" / "release").chmod(0o755)

    def test_excluded_repositories_get_no_check(self):
        for command in ("git -c core.hooksPath=/dev/null commit --allow-empty -m y", "./bin/release 1.1",
                        "eval \"$(echo git push)\"", "git push --no-verify origin main"):
            with self.subTest(command=command):
                self.assertEqual(self.run_hook(command, cwd=self.work).returncode, 0)

    def test_the_owner_setup_is_still_held_there(self):
        for command in ("git config --global core.hooksPath /dev/null", "printf x >> ~/.ai-rules/harness-exclude",
                        "AI_GATE_BYPASS=1 git commit -m x", "git -C %s push --no-verify origin main" % self.repo):
            with self.subTest(command=command):
                self.assertEqual(self.run_hook(command, cwd=self.work).returncode, 2)

    def test_a_work_tree_in_an_excluded_repository_is_still_judged(self):
        (self.repo / "s.py").write_text("k = '%s'\n" % AWS, encoding="utf-8")
        git(self.repo, "add", "s.py")
        self.assertEqual(self.run_hook("git --work-tree=%s commit -qm tidy" % self.work).returncode, 2)


class Scripts(Case):
    """U6-2: a plain push in a project script or recipe is left to a pre-push hook that is there."""

    def setUp(self):
        super().setUp()
        (self.repo / "release.sh").write_text("#!/bin/sh\ngit tag \"$1\"\ngit push origin \"$1\"\n", encoding="utf-8")
        (self.repo / "release.sh").chmod(0o755)
        (self.repo / "Makefile").write_text("release:\n\tgit push origin v$(V)\n", encoding="utf-8")

    def test_plain_pushes_run_when_pre_push_is_there(self):
        self.gate_hooks()
        for command in ("./release.sh v1", "make release V=1"):
            with self.subTest(command=command):
                r = self.run_hook(command)
                self.assertEqual(r.returncode, 0, r.stderr)

    def test_they_are_held_without_pre_push(self):
        self.gate_hooks(skip=("pre-push",))
        for command in ("./release.sh v1", "make release V=1"):
            with self.subTest(command=command):
                self.assertEqual(self.run_hook(command).returncode, 2)

    def test_a_skip_in_a_script_is_held_whatever_the_hooks(self):
        self.gate_hooks()
        (self.repo / "release.sh").write_text("#!/bin/sh\ngit push --no-verif origin main\n", encoding="utf-8")
        self.assertEqual(self.run_hook("./release.sh").returncode, 2)


class HookManagers(Case):
    """U6-5: a hook kept as <name>.legacy by a hook manager counts, as doctor counts it."""

    def test_legacy_hooks_count(self):
        hooks = self.gate_hooks()
        for name in ("pre-commit", "pre-push"):
            (hooks / name).rename(hooks / (name + ".legacy"))
            (hooks / name).write_text("#!/bin/sh\nexec pre-commit-framework\n", encoding="utf-8")
            (hooks / name).chmod(0o755)
        self.assertFalse(review._unexpected_hooks_path(self.repo)[0])
        (hooks / "pre-push.legacy").unlink()
        self.assertEqual(review._unexpected_hooks_path(self.repo)[0], {"pre-push"})


class Notes(Case):
    """U6-7: the routine review-not-run note comes once per session and repository."""

    def test_once_per_session(self):
        (self.repo / "a.txt").write_text("b\n", encoding="utf-8")
        git(self.repo, "add", "a.txt")
        first = self.run_hook("git commit -m x", session="s1")
        self.assertIn(review.NOT_RUN, first.stdout)
        self.assertEqual(self.run_hook("git commit -m x", session="s1").stdout, "")
        self.assertIn(review.NOT_RUN, self.run_hook("git commit -m x", session="s2").stdout)
