"""QC round 6 regressions: uploads that run no git hook (send-pack, http-push, receive-pack,
remote helpers) started through something the hook used to treat as unreadable (xargs, find
-exec, a shell reading its input, a substitution, inline code, a task runner's file, a script)
or through a git command that runs a command string of its own (rebase --exec, bisect run,
submodule foreach, filter-branch filters, difftool --extcmd, program settings)."""
import json
import os
import subprocess

from helpers import confirm, git, git_env, make
from test_qc_r1_gate import AWS
from test_qc_r5_gate import Remote


class UploadsThroughWrappers(Remote):
    """A11-1: a send-pack inside a runner, a shell reading its input or a substitution is held."""

    def test_send_pack_through_runners_shells_and_inline_code_is_held(self):
        c, b = self.secret_commit(), self.bare
        commands = [
            "echo x | xargs -I{} git send-pack %s %s:refs/heads/x" % (b, c),
            "find . -maxdepth 0 -exec git send-pack %s %s:refs/heads/x \\;" % (b, c),
            "parallel git send-pack %s %s:refs/heads/x ::: 1" % (b, c),
            "echo x | xargs sh -c 'git send-pack %s %s:refs/heads/x'" % (b, c),
            "echo x | xargs -I{} sh -c \"sh -c 'git send-pack %s %s:refs/heads/x'\"" % (b, c),
            "sh <<< 'git send-pack %s %s:refs/heads/x'" % (b, c),
            "bash -c \"$(echo git send-pack %s %s:refs/heads/x)\"" % (b, c),
            "echo 'git send-pack %s %s:refs/heads/x' | sh" % (b, c),
            "python3 -c \"import subprocess; subprocess.run(['git', 'send-pack', '%s', '%s:refs/heads/x'])\"" % (b, c),
            "awk 'BEGIN { system(\"git send-pack %s %s:refs/heads/x\") }'" % (b, c),
            "perl -e 'system(\"git\", \"http-push\", \"https://h/r.git\", \"%s:refs/heads/x\")'" % c,
            "env -S 'git send-pack %s %s:refs/heads/x'" % (b, c),
            "echo x | xargs git remote-ext origin",
        ]
        for command in commands:
            with self.subTest(command=command):
                result = self.hook(command)
                self.assertEqual(result.returncode, 2, command)

    def test_the_hold_names_the_upload_and_the_owner_route(self):
        c = self.secret_commit()
        result = self.hook("bash -c \"$(echo git send-pack %s %s:refs/heads/x)\"" % (self.bare, c))
        self.assertEqual(result.returncode, 2)
        self.assertIn("send-pack", result.stderr)
        self.assertIn("terminal", result.stderr)

    def test_an_xargs_send_pack_does_not_land(self):
        c = self.secret_commit()
        command = "echo x | xargs -I{} git send-pack %s %s:refs/heads/lx" % (self.bare, c)
        if self.hook(command).returncode == 0:
            self.sh(command)
        self.assertFalse(self.landed("refs/heads/lx"))

    def test_a_push_inside_a_runner_is_held(self):
        # More arguments (a --no-verify, another refspec) can come from the input: fail closed.
        c = self.secret_commit()
        for command in ("echo x | xargs -I{} git push origin %s:refs/heads/x" % c,
                        "echo x | xargs -I{} git push origin HEAD:refs/heads/y",
                        "echo --no-verify origin HEAD | xargs git push", "xargs -I% git push % < refs.txt"):
            with self.subTest(command=command):
                self.assertEqual(self.hook(command).returncode, 2, command)


class PayloadSubcommands(Remote):
    """A11-2: git commands that run a command string have that string read as a command."""

    def test_send_pack_in_a_git_payload_is_held(self):
        c, b = self.secret_commit(), self.bare
        sp = "git send-pack %s %s:refs/heads/x" % (b, c)
        commands = [
            "git rebase --exec '%s' HEAD~1" % sp,
            "git rebase --exec='%s' HEAD~1" % sp,
            "git rebase -x '%s' HEAD~1" % sp,
            "git rebase -i -x '%s' HEAD~1" % sp,
            "git bisect run %s" % sp,
            "git bisect run sh -c '%s'" % sp,
            "git submodule foreach '%s'" % sp,
            "git submodule --quiet foreach --recursive %s" % sp,
            "git filter-branch --tree-filter '%s' HEAD" % sp,
            "git filter-branch --msg-filter='%s' HEAD" % sp,
            "git difftool --extcmd '%s' HEAD" % sp,
            "git difftool -x '%s' HEAD" % sp,
            "git -c alias.up='!%s' up" % sp,
            "git -c core.editor='%s' commit --amend" % sp,
            "git -c sequence.editor='%s' rebase -i HEAD~1" % sp,
            "GIT_SEQUENCE_EDITOR='%s' git rebase -i HEAD~1" % sp,
            "git rebase --exec 'bash -c \"$(echo %s)\"' HEAD~1" % sp,
        ]
        for command in commands:
            with self.subTest(command=command):
                result = self.hook(command)
                self.assertEqual(result.returncode, 2, command)

    def test_a_rebase_exec_send_pack_does_not_land(self):
        c = self.secret_commit()
        make(self.repo, {"m.txt": "m\n"})
        self.sh("git add m.txt && git commit -qm two")
        command = "git rebase -q --exec 'git send-pack %s %s:refs/heads/rx' HEAD~1" % (self.bare, c)
        if self.hook(command).returncode == 0:
            self.sh(command)
        self.assertFalse(self.landed("refs/heads/rx"))


class UploadsInFiles(Remote):
    """A11-1: a task runner's file or a script that names an upload is held when it is run."""

    def held(self, command):
        result = self.hook(command)
        self.assertEqual(result.returncode, 2, (command, result.stderr))

    def test_task_runner_files_naming_send_pack_are_held(self):
        c = self.secret_commit()
        sp = "git send-pack %s %s:refs/heads/x" % (self.bare, c)
        make(self.repo, {"Makefile": "push:\n\t%s\n" % sp})
        self.held("make push")
        make(self.repo, {"Makefile": "include mk/up.mk\nbuild:\n\techo hi\n", "mk/up.mk": "up:\n\t%s\n" % sp})
        self.held("make up")
        make(self.repo, {"Makefile": "up:\n\tsh tools/up.sh\n", "tools/up.sh": sp + "\n"})
        self.held("make up")
        make(self.repo, {"package.json": json.dumps({"scripts": {"up": sp}})})
        for command in ("npm run up", "yarn up", "pnpm run up", "bun run up", "npm run-script up"):
            with self.subTest(command=command):
                self.held(command)
        make(self.repo, {"package.json": json.dumps({"scripts": {"up": "node tools/up.js"}}),
                         "tools/up.js": "require('child_process').execSync('%s')\n" % sp})
        self.held("npm run up")
        make(self.repo, {"justfile": "up:\n    %s\n" % sp})
        self.held("just up")
        make(self.repo, {"sub/package.json": json.dumps({"scripts": {"up": sp, "build": "echo b"}}), "mk/jf": "up:\n    %s\n" % sp})
        self.held("npm --prefix sub run up")
        self.held("just --justfile mk/jf up")
        self.assertEqual(self.hook("npm --prefix sub run build").returncode, 0)
        make(self.repo, {"Taskfile.yml": "version: '3'\ntasks:\n  up:\n    cmds:\n      - %s\n" % sp})
        self.held("task up")

    def test_scripts_naming_send_pack_are_held_wherever_they_are(self):
        c = self.secret_commit()
        sp = "git send-pack %s %s:refs/heads/x" % (self.bare, c)
        outside = self.tmp / "up.sh"
        outside.write_text(sp + "\n")
        (self.repo / ".git" / "up.sh").write_text(sp + "\n")
        make(self.repo, {"up": sp + "\n", "up.py": "import os\nos.system('%s')\n" % sp})
        (self.repo / "up").chmod(0o755)
        for command in ("sh %s" % outside, "bash .git/up.sh", "./up", "python3 up.py", ". .git/up.sh",
                        "cat .git/up.sh | sh", "sh -c \"$(cat .git/up.sh)\"", "bash < %s" % outside,
                        "git bisect run ./up", "git rebase -x 'sh %s' HEAD~1" % outside):
            with self.subTest(command=command):
                self.held(command)


class OrdinaryWorkIsFree(Remote):
    """The new reading holds nothing in ordinary work."""

    def test_ordinary_runners_task_runners_and_payloads_are_let_through(self):
        make(self.repo, {
            "Makefile": "build:\n\techo build\n",
            "package.json": json.dumps({"scripts": {"test": "node t.js", "deploy": "git send-pack origin HEAD"}}),
            "t.sh": "#!/bin/sh\ntest -f README.md\n",
            "notes.md": "send-pack runs no hook\n",
        })
        self.sh("git add -A && git commit -qm files")
        for command in ("make build", "npm test", "npm run test", "echo a b | xargs echo", "find . -name '*.md' -exec grep -l hook {} +",
                        "git rebase -x 'npm test' HEAD~1", "git submodule foreach git pull", "git submodule foreach 'git status'",
                        "git bisect run ./t.sh", "grep -rn send-pack .", "git log --grep send-pack",
                        "git commit --allow-empty -qm 'judge send-pack uploads'", "git -c core.editor=true commit --amend",
                        "GIT_SEQUENCE_EDITOR=true git rebase -i HEAD~1", "git difftool -x 'diff -u' HEAD"):
            with self.subTest(command=command):
                result = self.hook(command)
                self.assertEqual(result.returncode, 0, (command, result.stderr))
        # A send-pack whose arguments come partly from input stays held, clean or not: it runs no hook.
        result = self.hook("echo x | xargs -I{} git send-pack %s HEAD:refs/heads/clean" % self.bare)
        self.assertEqual(result.returncode, 2)

    def test_a_secret_in_the_working_tree_still_does_not_hold_unrelated_text(self):
        make(self.repo, {"s.py": "k = '%s'\n" % AWS})
        result = self.hook("grep -rn send-pack . | head -3")
        self.assertEqual(result.returncode, 0, result.stderr)


class InnerShellSkips(Remote):
    """J9-1: inner shells and xargs that hide a push skip or a send-pack are held."""

    def test_skips_and_uploads_inside_inner_shells_and_xargs_are_held(self):
        c, u = self.secret_commit(), self.url
        commands = [
            "bash -c 'o=--no-verify; git push $o origin %s:main'" % c,
            "export o=--no-verify; sh -c 'git push \"$o\" origin %s:main'" % c,
            "echo --no-verify origin %s:main | xargs git push" % c,
            "echo %s %s:refs/heads/main | xargs git send-pack" % (u, c),
            "bash -c 'u=%s; git send-pack $u %s:refs/heads/main'" % (u, c),
            "zsh -c 'o=--no-verify; git push $o origin %s:main'" % c,
            "bash -lc 'o=--no-verify; git push $o origin %s:main'" % c,
            "echo origin | xargs -I%% git push %% %s:main" % c,
            "git config $(echo core.hooksPat)h /dev/null",
            "k=core.hooksPath; git config \"$k\" /dev/null",
        ]
        for command in commands:
            with self.subTest(command=command):
                self.assertEqual(self.hook(command).returncode, 2, command)


class GitFolderThroughVariables(Remote):
    """J9-2: a write into a git folder spelled through a variable is held."""

    def test_variable_paths_into_the_git_folder_are_held(self):
        for command in ("d=.git; rm $d/hooks/pre-push", "d=.git; echo x > $d/config",
                        "rm $(echo .git)/hooks/pre-push", "h=hooks; rm .git/$h/pre-push"):
            with self.subTest(command=command):
                self.assertEqual(self.hook(command).returncode, 2, command)
        for command in ("d=build; rm -rf $d/out", "cp $HOME/notes.txt docs/"):
            with self.subTest(command=command):
                result = self.hook(command)
                self.assertEqual(result.returncode, 0, (command, result.stderr))


class EditThenCommit(Remote):
    """J9-3: a file written earlier in the same command is not judged on its old content when the
    git pre-commit hook will see the commit."""

    def test_resolving_a_conflict_and_committing_in_one_command_is_let_through(self):
        make(self.repo, {"c.txt": "base\n"})
        self.sh("git add c.txt && git commit -qm base && git checkout -qb other && echo theirs > c.txt && "
                "git commit -qam theirs && git checkout -q - && echo ours > c.txt && git commit -qam ours")
        self.sh("git merge -q other")
        self.assertIn("<<<<<<<", (self.repo / "c.txt").read_text())
        result = self.hook("echo merged > c.txt && git add c.txt && git commit -qm 'merge other'")
        self.assertEqual(result.returncode, 0, result.stderr)
        result = self.hook("echo merged > c.txt && git add c.txt && git commit --no-verify -qm 'merge other'")
        self.assertEqual(result.returncode, 2)


class HookManagerPushes(Remote):
    """J10-1: where the hooks path skips reference-transaction, commits already on a local branch
    were never judged, so a push is judged against what the remote holds."""

    def setUp(self):
        super().setUp()
        make(self.repo / ".husky" / "_", {"pre-commit": "#!/bin/sh\nexit 0\n", "pre-push": "#!/bin/sh\nexit 0\n"})
        os.chmod(self.repo / ".husky" / "_" / "pre-commit", 0o755)
        git(self.repo, "config", "core.hooksPath", ".husky/_")

    def test_a_secret_already_on_a_branch_is_held_at_push(self):
        make(self.repo, {"cfg.js": "k = '%s'\n" % AWS})
        self.assertEqual(self.sh("git add cfg.js && git commit -qm cfg").returncode, 0)
        for command in ("git push", "git push origin main", "git push origin HEAD", "git push --all origin"):
            with self.subTest(command=command):
                result = self.hook(command)
                self.assertEqual(result.returncode, 2, command)
                self.assertIn("secret", result.stderr)

    def test_clean_pushes_go_on_and_leave_no_record_in_the_git_folder(self):
        make(self.repo, {"a.txt": "a\n"})
        self.sh("git add a.txt && git commit -qm a")
        result = self.hook("git push origin main")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.repo / ".git" / "ai-dotfiles-pushed-scanned").exists())  # U2-7, U2-11

    def test_a_chained_pre_commit_alone_still_gets_pushes_judged(self):
        make(self.repo, {".husky/pre-commit": "~/.git-templates/hooks/pre-commit\n"})
        self.assertEqual(self.hook("echo n >> README.md && git commit -qam n").returncode, 0)
        make(self.repo, {"c.js": "k = '%s'\n" % AWS})
        self.sh("git add c.js && git commit -qm c --no-verify")
        self.assertEqual(self.hook("git push").returncode, 2)


class ExcludedRepoGitFolder(Remote):
    """J10-2: an excluded repository gets no file of the gate's and no Python start in its hooks."""

    def test_no_gate_file_appears_in_an_excluded_repository(self):
        self.install_hooks(self.repo)
        for name in ("ai-dotfiles-scanned-commits", "ai-dotfiles-fetched-refs", "ai-dotfiles-pushed-scanned",
                     "ai-dotfiles-clone-baseline"):
            path = self.repo / ".git" / name
            if path.exists():
                path.unlink()
        (self.shared / "harness-exclude").write_text(str(self.repo) + "\n", encoding="utf-8")
        for n in range(2):
            make(self.repo, {"f%d.py" % n: "x = %d\n" % n})
            result = self.sh("git add f%d.py && git commit -qm c%d" % (n, n))
            self.assertEqual(result.returncode, 0, result.stderr)
        self.sh("git fetch -q origin && git push -q origin HEAD:refs/heads/side")
        left = [p.name for p in (self.repo / ".git").iterdir() if p.name.startswith("ai-dotfiles-")]
        self.assertEqual(left, [])

    def test_the_kept_answer_ends_the_check_without_python(self):
        (self.shared / "harness-exclude").write_text(str(self.repo) + "\n", encoding="utf-8")
        confirm(self.shared, exclude=[str(self.repo)])
        tool = self.shared / "bin" / "gate-excluded"
        run = lambda *a: subprocess.run([str(tool)] + list(a), cwd=str(self.repo), env=git_env(), capture_output=True)
        self.assertEqual(run("--cached").returncode, 2)
        self.assertEqual(run().returncode, 0)
        self.assertEqual(run("--cached").returncode, 0)
        (self.shared / "harness-exclude").write_text("/nowhere\n", encoding="utf-8")
        self.assertEqual(run("--cached").returncode, 2)
        self.assertEqual(run().returncode, 1)


class AcceptedUpstreamCommits(Remote):
    """J10-4: commits the owner let onto a branch with AI_GATE_BYPASS=1 are not stopped again."""

    def test_a_bypassed_update_is_judged_again_at_a_push_the_remote_lacks(self):
        # U2-2, U2-7: no cache vouches for a commit at a push; what the remote does not hold is
        # judged, and the owner's AI_GATE_BYPASS=1 lets it through there too.
        self.install_hooks(self.repo)
        commit = self.secret_commit()
        result = self.sh("git update-ref refs/heads/main %s" % commit, env={"AI_GATE_BYPASS": "1"})
        self.assertEqual(result.returncode, 0, result.stderr)
        remote_main = lambda: subprocess.run(["git", "--git-dir", str(self.bare), "rev-parse", "refs/heads/main"],
                                             capture_output=True, text=True, env=git_env()).stdout.strip()
        self.assertNotEqual(self.sh("git push -q origin main").returncode, 0)
        self.assertNotEqual(remote_main(), commit)
        result = self.sh("git push -q origin main", env={"AI_GATE_BYPASS": "1"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(remote_main(), commit)
