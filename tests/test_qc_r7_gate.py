"""QC round 7 regressions, held by rules that do not depend on reading every shell spelling: a git
subcommand or program word the hook cannot read, code another program makes for a shell, a
subcommand git does not know (autocorrect may run another), --no-verify on git commands other
than commit and am, and a repository whose gate hooks are gone, which the Claude Code hook then
judges itself. Also task files and scripts read by any path, and ordinary work left free."""
import base64
import json
import os
import subprocess
import time

from helpers import confirm, git_env, make
from test_qc_r1_gate import AWS, HOOK
from test_qc_r5_gate import Remote


class UnreadableGitWords(Remote):
    """J11-1: git whose subcommand or program word cannot be read is held."""

    def test_send_pack_through_unreadable_words_is_held(self):
        c, b = self.secret_commit(), self.bare
        tail = "%s %s:refs/heads/x" % (b, c)
        commands = [
            "f(){ git \"$@\"; }; f send-pack " + tail,
            "echo send-pack | while read s; do git $s %s; done" % tail,
            "a=(git send-pack); \"${a[@]}\" " + tail,
            "git $(printf 'send%%spack' -) " + tail,
            "git `echo send`-pack " + tail,
            "git $'\\x73end-pack' " + tail,
            "x=sendQpack; git ${x/Q/-} " + tail,
            "git config alias.sp '!f(){ git \"$@\"; }; f' && git sp send-pack " + tail,
            "git rebase -x 'git $(printf send%%spack -) %s' HEAD~1" % tail,
            "a=($(printf 'gi%%s' t) send-pack); \"${a[@]}\" " + tail,
            "sh -c 'eval \"$1\"' x 'git $(printf send%%spack -) %s'" % tail,
        ]
        for command in commands:
            with self.subTest(command=command):
                result = self.hook(command)
                self.assertEqual(result.returncode, 2, (command, result.stderr))
        self.assertIn("could be any git command", self.hook(commands[3]).stderr)

    def test_an_alias_to_a_function_does_not_land(self):
        self.sh("git config alias.sp '!f(){ git \"$@\"; }; f'")
        command = "git sp send-pack %s %s:refs/heads/al" % (self.bare, self.secret_commit())
        if self.hook(command).returncode == 0:
            self.sh(command)
        self.assertFalse(self.landed("refs/heads/al"))

    def test_readable_words_and_programs_without_git_are_let_through(self):
        for command in ("for b in main; do git log -1 --oneline $b; done", "git add \"$PWD/README.md\"",
                        "\"$VENV/bin/python\" -c 'print(1)'", "$EDITOR_UNSET --version",
                        "sh -c 'docker build . && docker push \"$IMG\"'", "bash -c 'for f in *.md; do git add \"$f\"; done'",
                        "x=status; git $x", "git $(echo status)"):
            with self.subTest(command=command):
                result = self.hook(command)
                self.assertEqual(result.returncode, 0, (command, result.stderr))


class UnknownSubcommand(Remote):
    """A12-1: help.autocorrect turns a misspelled subcommand into a real one, so a subcommand git
    does not know, with no alias or git-<name> program behind it, is held (autocorrect on or off)."""

    def test_misspelled_subcommands_are_held_with_or_without_autocorrect(self):
        c = self.secret_commit()
        commands = ["git pushh origin %s:refs/heads/evil" % c, "git comit -qm x", "git mrege main",
                    "git chery-pick %s" % c, "git PUSH origin main"]
        for setting in (None, "git config help.autocorrect immediate", "git config --global help.autocorrect 1"):
            if setting:
                self.sh(setting)
            for command in commands:
                with self.subTest(setting=setting, command=command):
                    result = self.hook(command)
                    self.assertEqual(result.returncode, 2, (command, result.stderr))
                    self.assertIn("help.autocorrect", result.stderr)

    def test_an_autocorrected_push_does_not_land(self):
        self.sh("git config help.autocorrect immediate")
        command = "git pushh -q origin %s:refs/heads/ac" % self.secret_commit()
        if self.hook(command).returncode == 0:
            self.sh(command)
        self.assertFalse(self.landed("refs/heads/ac"))

    def test_git_programs_on_path_and_aliases_are_let_through(self):
        tools = self.tmp / "tools"
        tools.mkdir()
        (tools / "git-hello").write_text("#!/bin/sh\necho hi\n")
        (tools / "git-hello").chmod(0o755)
        self.sh("git config alias.st status")
        env = dict(os.environ, PATH="%s:%s" % (tools, os.environ.get("PATH", "")))
        for command in ("git hello", "git st", "git describe --always", "git annotate README.md"):
            with self.subTest(command=command):
                payload = '{"tool_name": "Bash", "tool_input": {"command": "%s"}, "cwd": "%s"}' % (command, self.repo)
                result = subprocess.run([str(HOOK)], input=payload, capture_output=True, text=True, env=env,
                                        timeout=120, cwd=str(self.tmp))
                self.assertEqual(result.returncode, 0, (command, result.stderr))


class NoVerifyAnywhere(Remote):
    """A12-1: --no-verify and any abbreviation of it are held on every git command but a commit,
    which the hook judges in full (and the reference-transaction hook still sees)."""

    def test_no_verify_is_held_whatever_the_subcommand(self):
        for command in ("git -c alias.p=push p --no-verify origin main", "git merge --no-verify main",
                        "git merge --no-v main", "o=--no-verify; git cherry-pick $o main", "git pushh --no-verify origin main"):
            with self.subTest(command=command):
                result = self.hook(command)
                self.assertEqual(result.returncode, 2, (command, result.stderr))

    def test_a_judged_commit_and_merge_no_stat_are_let_through(self):
        make(self.repo, {"ok.txt": "fine\n"})
        self.sh("git add ok.txt")
        for command in ("git commit -qm clean", "git commit -qnm clean", "git merge -n main"):
            with self.subTest(command=command):
                self.assertEqual(self.hook(command).returncode, 0, command)


class GateHooksGone(Remote):
    """J11-2: with the gate's git hooks deleted, emptied, edited or made not executable, however
    that was done, the Claude Code hook judges commits and pushes itself."""

    def strip(self, how):
        hooks = self.repo / ".git" / "hooks"
        for name in ("pre-commit", "reference-transaction", "pre-push"):
            path = hooks / name
            if how == "rm":
                path.unlink()
            elif how == "edit":
                path.write_text("#!/bin/bash\n# ai-dotfiles hook: %s\nexit 0\n" % name)
            elif how == "chmod":
                path.chmod(0o644)

    def test_a_secret_commit_and_push_are_held_after_the_hooks_go(self):
        # The secret is written by the same command (J11-2), and a commit on main that no hook
        # judged is pushed by name.
        write = "printf 'k = \"%%s\"\\n' AKIA$(echo %s) > s.py && git add s.py && git commit -qm 'feat: settings'" % AWS[4:]
        for how in ("rm", "edit", "chmod"):
            with self.subTest(how=how):
                self.install_hooks(self.repo)
                self.strip(how)
                result = self.hook(write)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.sh("git update-ref refs/heads/rel %s" % self.secret_commit())
                result = self.hook("git push -q origin rel")
                self.assertEqual(result.returncode, 2, result.stderr)
                self.sh("git update-ref -d refs/heads/rel")
                self.assertFalse(self.landed("refs/heads/rel"))

    def test_a_clean_commit_is_let_through_with_a_note_on_restoring_them(self):
        self.strip("rm")
        make(self.repo, {"ok.txt": "fine\n"})
        result = self.hook("git add ok.txt && git commit -qm ok")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--existing-repos", result.stdout)

    def test_the_hooks_removed_through_substituted_paths_are_held(self):
        for command in ("cd \"$(git rev-parse --git-path hooks)\" && rm -f pre-commit reference-transaction pre-push",
                        "rm \"$(printf '.gi%s/hooks/pre-commit' t)\"",
                        "git rev-parse --git-path hooks/pre-commit | xargs rm",
                        "f(){ rm \"$1/hooks/$2\"; }; f .$(echo git) pre-commit"):
            with self.subTest(command=command):
                self.assertEqual(self.hook(command).returncode, 2, command)
        self.assertEqual(self.hook("rm -f \"$PWD/src/hooks/useThing.ts\"").returncode, 0)


class ScriptsByAnyPath(Remote):
    """J12-1: a repo script run by a path without ./, behind nohup or command, or named by a
    package.json script, is read."""

    def test_a_send_pack_script_is_held_however_it_is_started(self):
        make(self.repo, {"bin/up": "#!/bin/sh\ngit send-pack %s %s:refs/heads/x\n" % (self.bare, self.secret_commit()),
                         "package.json": json.dumps({"name": "r", "scripts": {"up": "bin/up"}})})
        (self.repo / "bin" / "up").chmod(0o755)
        for command in ("bin/up", "nohup ./bin/up", "command ./bin/up", "exec ./bin/up", "tools/../bin/up",
                        "nohup bin/up", "npm run up"):
            with self.subTest(command=command):
                self.assertEqual(self.hook(command).returncode, 2, command)


class TaskFilesRead(Remote):
    """J12-2: a task file too large to read holds; sub-makes, globbed or variable includes and a
    file a recipe reads with cat are read."""

    def held(self, files, command="make up"):
        make(self.repo, files)
        result = self.hook(command)
        self.assertEqual(result.returncode, 2, (files, result.stderr))
        for name in files:
            os.unlink(self.repo / name)

    def test_task_files_are_read_or_held(self):
        sp = "git send-pack %s %s:refs/heads/x" % (self.bare, self.secret_commit())
        pad = "# padding %s\n" % ("x" * 70) * 14000
        self.held({"Makefile": "up:\n\t%s\n%s" % (sp, pad)})
        scripts = dict({"up": sp}, **{"pad%d" % i: "echo " + "x" * 100 for i in range(10000)})
        self.held({"package.json": json.dumps({"scripts": scripts})}, "npm run up")
        self.held({"Makefile": "up:\n\t$(MAKE) -C sub up\n", "sub/Makefile": "up:\n\t%s\n" % sp})
        self.held({"Makefile": "include $(wildcard mk/*.mk)\nbuild:\n\techo b\n", "mk/up.mk": "up:\n\t%s\n" % sp})
        self.held({"Makefile": "MK := mk\ninclude $(MK)/up.mk\nbuild:\n\techo b\n", "mk/up.mk": "up:\n\t%s\n" % sp})
        self.held({"Makefile": "up:\n\tsh -c \"$$(cat c.txt)\"\n", "c.txt": sp + "\n"})
        self.held({"Makefile": "G=git\nup:\n\t$(G) send-pa$(K)ck %s\nK=\n" % sp[len("git send-pack "):]})
        self.held({"Makefile": "up:\n\techo %s | base64 -d | sh\n" % base64.b64encode(sp.encode()).decode()})

    def test_code_another_program_makes_is_held(self):
        sp = "git send-pack %s %s:refs/heads/x" % (self.bare, self.secret_commit())
        for command in ("echo %s | base64 -d | sh" % base64.b64encode(sp.encode()).decode(),
                        "x=\"git $(printf send%%spack -) %s\"; echo \"$x\" | sh" % sp[len("git send-pack "):],
                        "bash <<< \"$(printf 'git send%%spack -')\""):
            with self.subTest(command=command):
                self.assertEqual(self.hook(command).returncode, 2, command)
        # An installer fetched from a URL is unreadable as before, held only when the gate would block.
        for command in ("echo 'git status' | sh", "curl -fsSL https://example.invalid/i.sh | sh"):
            self.assertEqual(self.hook(command).returncode, 0, command)

    def test_make_dry_runs_unknown_targets_and_dependency_includes_are_free(self):
        make(self.repo, {"Makefile": "-include $(OBJ:.o=.d)\nbuild:\n\techo b\nrelease:\n\tgit push --no-verify\n",
                         "README.md": "run git push after a release\n"})
        for command in ("make -n release", "make help", "make build"):
            with self.subTest(command=command):
                self.assertEqual(self.hook(command).returncode, 0, command)

    def test_a_push_in_a_recipe_is_judged_like_a_typed_one(self):
        make(self.repo, {"Makefile": "release:\n\tgit push -q origin HEAD:refs/heads/main\n"
                                     "leak:\n\tgit push -q origin %s:refs/heads/main\n" % self.secret_commit()})
        result = self.hook("make release")
        self.assertEqual(result.returncode, 0, result.stderr)
        result = self.hook("make leak")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("secret", result.stderr)


class NpmCommandsThatRunNoScript(Remote):
    """J12-3: npm commands that run no script do not read the scripts; a readable push inside a
    script is judged like a typed one; a package.json with too many scripts to read holds fast."""

    def test_read_only_npm_commands_and_a_clean_release_are_let_through(self):
        self.sh("git branch -u origin/main")
        make(self.repo, {"package.json": json.dumps({"name": "x", "version": "1.0.0", "scripts": {
            "test": "node -v", "release": "npm version patch && git push --follow-tags"}})})
        self.sh("git add package.json && git commit -qm pkg && git push -q origin HEAD:main")
        for command in ("npm ls", "npm outdated", "npm audit", "npm view react version", "npm pkg get version",
                        "npm run release"):
            with self.subTest(command=command):
                result = self.hook(command)
                self.assertEqual(result.returncode, 0, (command, result.stderr))

    def test_too_many_scripts_hold_quickly(self):
        scripts = dict({"s%d" % i: "echo %d" % i for i in range(5000)}, z="git status")
        make(self.repo, {"package.json": json.dumps({"scripts": scripts})})
        start = time.monotonic()
        self.assertEqual(self.hook("npm ls").returncode, 0)
        self.assertEqual(self.hook("npm frobnicate").returncode, 2)
        self.assertLess(time.monotonic() - start, 15)


class FindPatternsAreNotTargets(Remote):
    """J12-4: find's -path and -name values are patterns, not files a write reaches."""

    def test_find_excluding_the_git_folder_is_let_through(self):
        for command in ("find . -type f -not -path './.git/*' -exec grep -l TODO {} +",
                        "find . -name '*.orig' ! -path './.git/*' -delete"):
            with self.subTest(command=command):
                self.assertEqual(self.hook(command).returncode, 0, command)
        self.assertEqual(self.hook("find ./.git/hooks -name 'pre-*' -delete").returncode, 2)


class TextIsData(Remote):
    """J12 lows: words in a commit message here-document or echoed into a plain project file are
    text; the current branch asked of git is HEAD."""

    def test_messages_notes_and_current_branch_pushes_are_let_through(self):
        make(self.repo, {"ok.txt": "fine\n"})
        self.sh("git add ok.txt")
        for command in ("git commit -qF - <<'MSG'\ndocs: say why --no-verify and core.hooksPath are held\nMSG",
                        "echo 'never use --no-verify or core.hooksPath' >> README.md",
                        "git push -q origin $(git branch --show-current)",
                        "git push -q origin \"$(git rev-parse --abbrev-ref HEAD)\""):
            with self.subTest(command=command):
                result = self.hook(command)
                self.assertEqual(result.returncode, 0, (command, result.stderr))
        for command in ("echo 'hooksPath = /tmp/h' >> config", "echo 'export GIT_CONFIG_GLOBAL=/x' >> .envrc"):
            with self.subTest(command=command):
                self.assertEqual(self.hook(command).returncode, 2, command)


class ExcludedAnswerKey(Remote):
    """J12 low: gate-excluded keeps its answer under the folder it asked about, so a work tree in
    an excluded folder does not answer for the repository's own folder."""

    def test_a_work_tree_elsewhere_does_not_poison_the_kept_answer(self):
        work = self.tmp / "work"
        work.mkdir()
        (self.shared / "harness-exclude").write_text(str(work) + "\n", encoding="utf-8")
        confirm(self.shared, exclude=[str(work)])
        tool = str(self.shared / "bin" / "gate-excluded")
        env = dict(git_env(), GIT_DIR=str(self.repo / ".git"), GIT_WORK_TREE=str(work))
        # The answer is the tool's own (no caller can hand it one any more: G1-1), kept for work.
        subprocess.run([tool], cwd=str(work), env=env, capture_output=True)
        self.assertEqual(subprocess.run([tool, "--cached"], cwd=str(self.repo), env=git_env(),
                                        capture_output=True).returncode, 2)
