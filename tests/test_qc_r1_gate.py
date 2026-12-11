"""QC round 1, commit policy (A2-1 to A2-13): the git pre-commit hook, bin/commit-gate, the review
ledger and the Claude Code hook against repositories and commands chosen by someone else."""
import base64
import fcntl
import json
import os
import pty
import select
import shutil
import statistics
import subprocess
import sys
import termios
import time

from helpers import ME, ROOT, commit_all, git, git_env, git_init, installed_hook, make

from engine import generate, review
from test_review_gate import HOOK, GateCase, finding, stamp_for

GATE = ROOT / "bin" / "commit-gate"
HARNESS = ROOT / "bin" / "harness"
# Credential-shaped samples and hidden characters are put together here, so this file holds none itself.
AWS = "AKIA" + "Q3EGRIZ7XQJ4LMNB"
GHT = "ghp_" + "Zx81" * 9
PEM = ("-----BEGIN " + "RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEAq8Fj2kLm9Zxw9Fj2kLm9Zxq8Fj2kLm9\n"
       "-----END RSA PRIVATE KEY-----\n")
CONFLICT = "<" * 7 + " HEAD\na\n" + "=" * 7 + "\nb\n" + ">" * 7 + " other\n"
ZWSP = chr(0x200B)
CURLY = chr(0x201C) + "hi" + chr(0x201D)


def owner_terminal_run(argv, answer, timeout=120):
    """(exit code, output) of argv run on a new pseudo-terminal that is its controlling terminal,
    the way the owner runs it, with answer typed into it and no Claude Code session variables."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("CLAUDE")}
    master, slave = pty.openpty()
    pid = os.fork()
    if pid == 0:
        try:
            os.close(master)
            os.setsid()
            fcntl.ioctl(slave, termios.TIOCSCTTY, 0)
            for target in (0, 1, 2):
                os.dup2(slave, target)
            if slave > 2:
                os.close(slave)
            os.execve(argv[0], argv, env)
        finally:
            os._exit(127)
    os.close(slave)
    fd = master
    os.write(fd, answer)
    out, end, status = b"", time.monotonic() + timeout, None
    try:
        while time.monotonic() < end:
            ready, _, _ = select.select([fd], [], [], 0.5)
            if not ready:
                done, code = os.waitpid(pid, os.WNOHANG)
                if done:
                    status = code
                    break
                continue
            try:
                chunk = os.read(fd, 65536)
            except OSError:                   # the terminal closes when the program ends
                break
            if not chunk:
                break
            out += chunk
    finally:
        os.close(fd)
    if status is None:
        _, status = os.waitpid(pid, 0)
    return (os.WEXITSTATUS(status) if os.WIFEXITED(status) else -1), out


class Base(GateCase):
    """A repo with app.py staged, the git hook installed and the Claude Code hook at hand."""

    def setUp(self):
        super().setUp()
        self.install_git_hook(self.repo)

    def install_git_hook(self, repo):
        hook = repo / ".git" / "hooks" / "pre-commit"
        hook.parent.mkdir(exist_ok=True)
        hook.write_bytes((ROOT / "hooks" / "git" / "pre-commit").read_bytes())
        os.chmod(hook, 0o755)

    def commit(self, *args, env=None, repo=None):
        e = git_env()
        e.update(env or {})
        return subprocess.run(["git", "-C", str(repo or self.repo), "-c", "user.name=x", "-c", "user.email=" + ME,
                               "commit", "-q", "-m", "m"] + list(args), capture_output=True, text=True, env=e, timeout=120)

    def hook(self, command, cwd=None):
        payload = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(cwd or self.repo)}
        return subprocess.run([str(HOOK)], input=json.dumps(payload), capture_output=True, text=True,
                              env=dict(os.environ), timeout=120, cwd=str(self.tmp))

    def open_high(self, fid="S1", file="app.py"):
        return self.write_stamp(stamp_for(self.fp(), [dict(finding("high", fid=fid), file=file)]))

    def gate(self, *args, cwd=None):
        return subprocess.run([sys.executable, str(GATE)] + list(args), capture_output=True, text=True, timeout=120,
                              env=git_env(), cwd=str(cwd or self.repo))

    def stage(self, files):
        make(self.repo, files)
        git(self.repo, "add", "--", *files)


class BypassTable(Base):
    """A2-2: every way of writing a commit around a literal `git commit` is held while the gate
    would block, and runs when it would not."""

    IN_REPO = [
        'eval "git commit --no-verify -m x"',
        "g=git; $g commit -n -m x",
        "git $(echo commit) -n -m x",
        "echo -m x | xargs git commit -n",
        'f() { git "$@"; }; f commit -n -m x',
        'c="git commit -n -m x"; sh -c "$c"',
        'echo "git commit -n -m x" | bash',
        'bash <<< "git commit -n -m x"',
        'env -S "git commit -n -m x"',
        "INDEX_FILE_SHAPE",
        "git commit -n --pathspec-from-file=list.txt -m x",
        "git config alias.zz commit && git zz -n -m x",
        "git a -n -m x",
        "git hp -m x",
        "git ob -m x",
        "git update-ref HEAD $(git commit-tree $(git write-tree) -p HEAD -m x)",
        "git stash && git merge --ff-only stash@{0}",
        "git stash && git reset --hard stash@{0}",
        "git stash && git cherry-pick stash@{0}",
        "GIT_SEQUENCE_EDITOR=true git rebase -i HEAD~1 && git rebase --continue",
        "git worktree add -q ../wt2 && cd ../wt2 && cp ../app/app.py . && git commit -n -am x",
        "AI_HYGIENE_SKIP=1 git commit -m x",
        # core.hooksPath is held whatever the gate says since round 3 (test_qc_r3_gate).
        "git commit --no-verify -m x",
        "git -c alias.ci=commit ci -n -m x",
        "python3 -c \"import os; os.system('git commit -n -m x')\"",
        "echo Z2l0IGNvbW1pdCAtbiAtbSB4 | base64 -d | sh",
        "$(printf 'g%s' it) commit -n -m x",
        "g''it commit -n -m x",
        "bash x.sh",
        "chmod +x x.sh && ./x.sh",
        "git commit -m x",
    ]
    FROM_PARENT = [
        "pushd app && git commit -n -m x",
        'd=app; cd "$d" && git commit -n -m x',
        'git -C "$PWD/app" commit -n -m x',
        "git --git-dir=app/.git --work-tree=app commit -n -m x",
        "GIT_DIR=app/.git GIT_WORK_TREE=app git commit -n -m x",
        "cd app; git commit -n -m x",
        "(cd app && git commit -n -m x)",
    ]
    NORMAL = [
        "git status", "git log --oneline -3", "git log --grep commit", "git diff --cached", "git diff --cached | head",
        "git add app.py", "git show HEAD", "ls -la", "cat app.py | grep print", 'echo "git commit -n -m x"',
        "git reset -q app.py", "git restore --staged app.py", "git stash list", 'python3 -c "print(1)"',
        "git branch -v", "git fetch --dry-run origin",
    ]

    def setUp(self):
        super().setUp()
        git(self.repo, "config", "alias.a", "b")
        git(self.repo, "config", "alias.b", "commit")
        git(self.repo, "config", "alias.hp", "-c core.hooksPath=/dev/null commit")
        git(self.repo, "config", "alias.ob", '!git co""mmit -n')
        make(self.repo, {"x.sh": "#!/bin/sh\ngit commit -n -m x\n", "list.txt": "app.py\n"})
        self.alt = self.tmp / "alt.idx"
        shutil.copyfile(self.repo / ".git" / "index", self.alt)

    def shapes(self):
        for command in self.IN_REPO:
            yield command.replace("INDEX_FILE_SHAPE", "GIT_INDEX_FILE=%s git commit -n -m x" % self.alt), self.repo
        for command in self.FROM_PARENT:
            yield command, self.docs

    def test_every_bypass_shape_is_held_while_a_high_finding_is_open(self):
        self.open_high(fid="S7")
        for command, cwd in self.shapes():
            with self.subTest(command=command):
                r = self.hook(command, cwd)
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                self.assertIn("S7", r.stderr)

    # Since round 7 a git subcommand or program word the hook cannot read, a subcommand git does
    # not know yet (help.autocorrect) and code a decoder makes hold whatever the gate says
    # (test_qc_r7_gate).
    ALWAYS_HELD = {'f() { git "$@"; }; f commit -n -m x',
                   "git config alias.zz commit && git zz -n -m x", "$(printf 'g%s' it) commit -n -m x",
                   "echo Z2l0IGNvbW1pdCAtbiAtbSB4 | base64 -d | sh"}

    def test_every_shape_runs_when_nothing_blocks(self):
        for command, cwd in self.shapes():
            with self.subTest(command=command):
                r = self.hook(command, cwd)
                self.assertEqual(r.returncode, 2 if command in self.ALWAYS_HELD else 0, r.stderr)

    def test_normal_work_is_never_held_even_with_a_finding_open(self):
        self.open_high(fid="S7")
        self.assertEqual(self.hook("git commit -m x").returncode, 2)
        for command in self.NORMAL:
            with self.subTest(command=command):
                r = self.hook(command)
                self.assertEqual((r.returncode, r.stderr), (0, ""))

    def test_the_hook_stays_quick(self):
        def median(command):
            runs = []
            for _ in range(5):
                started = time.monotonic()
                self.hook(command)
                runs.append(time.monotonic() - started)
            return statistics.median(runs)
        self.write_stamp(stamp_for(self.fp()))
        self.assertLess(median("git status"), 1.0)
        self.assertLess(median("git commit -m x"), 1.5)
        self.assertLess(median('echo "git add -A; git commit -n -m x" | sh'), 1.5)


class SkippedHookContent(Base):
    """A2-3: secrets and conflict markers hold a commit that skips the git hook, with no stamp at all."""

    COMMANDS = ("git commit --no-verify -m x", "AI_HYGIENE_SKIP=1 git commit -m x", "git commit -m x")

    def test_a_staged_secret_holds_every_commit_form_and_is_never_printed(self):
        self.stage({"deploy.sh": "TOKEN=%s\n" % GHT})
        for command in self.COMMANDS:
            with self.subTest(command=command):
                r = self.hook(command)
                self.assertEqual(r.returncode, 2, r.stdout)
                self.assertIn("deploy.sh:1:7", r.stderr)
                self.assertIn("GitHub token", r.stderr)
                self.assertNotIn(GHT, r.stderr + r.stdout)

    def test_conflict_markers_hold_a_commit_that_skips_the_hook(self):
        self.stage({"a.txt": CONFLICT})
        r = self.hook("git commit -n -m x")
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertIn("conflict", r.stderr)

    def test_content_staged_in_the_same_command_or_where_the_hook_cannot_see_is_checked(self):
        make(self.repo, {"deploy.sh": "TOKEN=%s\n" % GHT})
        for command in ("git add deploy.sh && git commit -n -m x", 'eval "git add -A && git commit -n -m x"',
                        'echo "git add -A; git commit -n -m x" | sh'):
            with self.subTest(command=command):
                r = self.hook(command)
                self.assertEqual(r.returncode, 2, r.stdout)
                self.assertIn("deploy.sh", r.stderr)
                self.assertNotIn(GHT, r.stderr)

    def test_a_patch_applied_without_the_hook_is_scanned(self):
        patch = make(self.tmp, {"p.patch": "--- a/x\n+++ b/x\n@@ -0,0 +1 @@\n+TOKEN=%s\n" % GHT}) / "p.patch"
        r = self.hook("git am --no-verify < %s" % patch)
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertIn("p.patch", r.stderr)
        removal = make(self.tmp, {"q.patch": "--- a/x\n+++ b/x\n@@ -1 +0,0 @@\n-TOKEN=%s\n" % GHT}) / "q.patch"
        self.assertEqual(self.hook("git apply %s" % removal).returncode, 0, "removing a secret is fine")

    def test_a_repo_fsmonitor_never_runs_from_the_hook(self):
        mark = self.tmp / "fsmonitor-ran"
        prog = make(self.tmp, {"mon.sh": "#!/bin/sh\ntouch %s\nexit 1\n" % mark}) / "mon.sh"
        os.chmod(prog, 0o755)
        self.stage({"deploy.sh": "TOKEN=%s\n" % GHT})
        make(self.repo, {"untracked.txt": "x\n"})
        git(self.repo, "config", "core.fsmonitor", str(prog))
        self.assertEqual(self.hook('echo "git commit -n -m x" | sh').returncode, 2)
        self.assertFalse(mark.exists())

    def test_an_error_of_its_own_holds_only_what_skips_the_git_hook(self):
        # All gate hooks as install.sh writes them, so no missing-hooks note.
        for name in ("pre-commit", "reference-transaction", "pre-push"):
            hook = self.repo / ".git" / "hooks" / name
            hook.write_bytes(installed_hook(name, self.shared))
            os.chmod(hook, 0o755)
        original = review.gate_check
        review.gate_check = lambda *a, **k: 1 / 0
        try:
            held, notes = review.run_checks(review.analyze("git commit -n -m x", str(self.repo))[0], str(self.repo))
            self.assertTrue(held and not notes)
            held, notes = review.run_checks(review.analyze("git commit -m x", str(self.repo))[0], str(self.repo))
            self.assertTrue(notes and not held, "the git hook still sees a plain commit")
        finally:
            review.gate_check = original


class TrustedConfig(Base):
    """A2-11: both hooks read the same config rule."""

    def test_security_review_warn_in_a_trusted_repo_is_honoured_by_the_claude_hook(self):
        self.open_high(fid="S4")
        make(self.repo, {".harness/config.json": json.dumps({"commit_gate": {"security_review": "warn"}})})
        self.assertEqual(self.hook("git commit -n -m x").returncode, 2, "not in a repo you have not trusted")
        generate.trust(self.repo)
        r = self.hook("git commit -n -m x")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("S4", json.loads(r.stdout)["systemMessage"])
        self.stage({"deploy.sh": "TOKEN=%s\n" % GHT})
        self.assertEqual(self.hook("git commit -n -m x").returncode, 2, "secrets still block")


class Ledger(Base):
    """A2-7 and A2-8: what a review found stays on record outside the working tree."""

    def test_editing_or_deleting_the_stamp_lifts_nothing(self):
        path = self.open_high(fid="S1")
        self.assertEqual(self.hook("git commit -m x").returncode, 2)
        path.write_text(path.read_text().replace('"open"', '"accepted"'))
        self.assertEqual(self.hook("git commit -n -m x").returncode, 2, "stamp edited to accepted")
        self.assertNotEqual(self.commit().returncode, 0)
        path.unlink()
        self.assertEqual(self.hook("git commit -n -m x").returncode, 2, "stamp deleted")
        self.assertNotEqual(self.commit().returncode, 0)
        shutil.move(str(self.repo / ".harness"), str(self.tmp / "moved-away"))
        self.assertEqual(self.hook("git commit -n -m x").returncode, 2, ".harness moved away")
        r = self.commit()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("S1", r.stderr)
        (self.repo / ".harness-skip").write_text("")
        self.assertEqual(self.hook("git commit -n -m x").returncode, 2, "a .harness-skip of yours")
        self.assertNotEqual(self.commit().returncode, 0)

    def test_the_hold_message_names_the_owner_command(self):
        self.open_high(fid="S1")
        r = self.hook("git commit -m x")
        self.assertIn("harness review --accept S1", r.stderr)
        self.assertNotIn("record the risk as accepted in the stamp", r.stderr)
        r = self.commit()
        self.assertIn("harness review --accept", r.stderr)

    def test_only_the_owner_accepts_and_only_in_a_terminal(self):
        self.open_high(fid="S1")
        for command in ("harness review --accept S1", "~/.ai-rules/bin/harness review --accept-all .",
                        "rm .git/ai-dotfiles-review-ledger.json", "harness trust .",
                        "echo $PWD >> ~/.ai-rules/harness-exclude", "touch ~/.ai-rules/harness.off",
                        "harness rev''iew --acc''ept S1"):
            with self.subTest(command=command):
                r = self.hook(command)
                self.assertEqual(r.returncode, 2)
                self.assertIn("owner", r.stderr)
        r = subprocess.run([sys.executable, str(HARNESS), "review", "--accept", "S1", str(self.repo)],
                           capture_output=True, text=True, env=dict(os.environ), stdin=subprocess.DEVNULL, timeout=120)
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertIn("terminal", r.stdout)
        self.assertNotEqual(self.commit().returncode, 0)
        # Round 2 (A4-8): the owner's terminal is the controlling terminal of the process, outside any
        # Claude Code session, and the answer is read from it.
        code, out = owner_terminal_run([sys.executable, str(HARNESS), "review", "--accept", "S1", str(self.repo)],
                                       b"yes\n")
        self.assertEqual(code, 0, out)
        self.assertIn(b"accepted 1 finding", out)
        self.assertEqual(self.commit().returncode, 0)

    def test_a_harness_skip_never_turns_off_the_conflict_check(self):
        (self.repo / ".harness-skip").write_text("")
        self.stage({"a.txt": CONFLICT})
        r = self.commit()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("conflict", r.stderr)

    def test_a_newer_review_of_other_files_does_not_lift_an_older_block(self):
        self.open_high(fid="S1")
        self.assertTrue(review.stamp_verdict(self.repo)[0])
        git(self.repo, "reset", "-q")
        self.stage({"other.py": "y = 1\n"})
        low = stamp_for(self.fp(), [dict(finding("low", fid="S2"), file="other.py")])
        low["created"] = "2026-03-01T00:00:00Z"
        self.write_stamp(low)
        self.assertFalse(review.stamp_verdict(self.repo)[0])
        self.stage({"app.py": "print(3)\n"})
        block, messages = review.stamp_verdict(self.repo)
        self.assertTrue(block, messages)
        self.assertIn("S1", "\n".join(messages))

    def test_a_newer_review_of_the_file_lifts_it(self):
        self.open_high(fid="S1")
        self.assertTrue(review.stamp_verdict(self.repo)[0])
        self.stage({"app.py": "print(3)\n"})
        clean = stamp_for(self.fp())
        clean["created"] = "2026-03-01T00:00:00Z"
        self.write_stamp(clean)
        self.assertFalse(review.stamp_verdict(self.repo)[0])
        self.stage({"app.py": "print(4)\n"})
        self.assertFalse(review.stamp_verdict(self.repo)[0])

    def test_an_absolute_path_in_a_finding_still_blocks_after_a_tweak(self):
        self.open_high(fid="S1", file=str(self.repo / "app.py"))
        self.assertTrue(review.stamp_verdict(self.repo)[0])
        self.stage({"app.py": "print(3)\n"})
        self.assertTrue(review.stamp_verdict(self.repo)[0])

    def test_flagged_content_under_another_name_is_held(self):
        self.open_high(fid="S1")
        self.assertTrue(review.stamp_verdict(self.repo)[0])
        git(self.repo, "reset", "-q")
        shutil.copyfile(self.repo / "app.py", self.repo / "w.py")
        git(self.repo, "add", "w.py")
        block, messages = review.stamp_verdict(self.repo)
        self.assertTrue(block, messages)
        self.assertEqual(self.hook("git commit -n -m x").returncode, 2)

    def test_a_garbled_ledger_is_rebuilt_from_the_stamps(self):
        self.open_high(fid="S1")
        self.assertTrue(review.stamp_verdict(self.repo)[0])
        review.ledger_path(self.repo).write_text("{oops")
        block, messages = review.stamp_verdict(self.repo)
        self.assertTrue(block)
        self.assertIn("ledger", "\n".join(messages))


class LinkedHarness(Base):
    """A2-6: a .harness that is a symlink cannot hide a review in either hook."""

    def test_a_stamp_written_through_a_symlinked_harness_blocks(self):
        other = make(self.tmp / "elsewhere", {"README": "x\n"})
        os.symlink(other, self.repo / ".harness")
        git(self.repo, "add", ".harness", "app.py")
        stamp = review.stamp_path(self.repo, self.fp())
        os.makedirs(os.path.dirname(os.path.realpath(stamp)), exist_ok=True)
        with open(stamp, "w") as fh:          # what /precommit's Write would do: follow the link
            json.dump(stamp_for(self.fp(), [finding("high", fid="S3")]), fh)
        r = self.commit()
        self.assertNotEqual(r.returncode, 0, r.stderr)
        self.assertIn("symlink", r.stderr)
        r = self.hook("git commit -n -m x")
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertIn("remove the link", r.stderr)


class MergeStates(Base):
    """A2-1: a merge, cherry-pick, revert or rebase in progress no longer turns the gate off."""

    def setUp(self):
        super().setUp()
        self.repo = git_init(self.docs / "merging", files={"a.txt": "base\n"})
        commit_all(self.repo)
        self.install_git_hook(self.repo)
        self.main = git(self.repo, "symbolic-ref", "--short", "HEAD").stdout.strip()

    def conflicted_merge(self, theirs_extra=None):
        git(self.repo, "checkout", "-q", "-b", "side")
        make(self.repo, dict({"a.txt": "theirs\n"}, **(theirs_extra or {})))
        git(self.repo, "add", "-A")
        self.assertEqual(self.commit("--no-verify").returncode, 0, "their commit, made without the hook")
        git(self.repo, "checkout", "-q", self.main)
        make(self.repo, {"a.txt": "mine\n"})
        git(self.repo, "add", "-A")
        self.assertEqual(self.commit().returncode, 0)
        git(self.repo, "merge", "side", check=False)
        self.assertTrue((self.repo / ".git" / "MERGE_HEAD").exists())

    def test_markers_left_in_a_merge_resolution_block(self):
        self.conflicted_merge()
        git(self.repo, "add", "a.txt")
        r = self.commit("--no-edit")
        self.assertNotEqual(r.returncode, 0, r.stderr)
        self.assertIn("conflict", r.stderr)

    def test_a_secret_added_while_resolving_blocks(self):
        self.conflicted_merge()
        make(self.repo, {"a.txt": "resolved\nk = '%s'\n" % AWS})
        git(self.repo, "add", "a.txt")
        r = self.commit("--no-edit")
        self.assertNotEqual(r.returncode, 0, r.stderr)
        self.assertIn("AWS access key", r.stderr)

    def test_what_the_other_side_brings_is_not_judged_again(self):
        self.conflicted_merge({"theirs.py": "k = '%s'\nx = 1%s\n" % (AWS, ZWSP)})
        make(self.repo, {"a.txt": "resolved\n"})
        git(self.repo, "add", "a.txt")
        r = self.commit("--no-edit")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_the_review_gate_runs_during_a_merge(self):
        self.conflicted_merge()
        make(self.repo, {"a.txt": "resolved\n"})
        git(self.repo, "add", "a.txt")
        fp = review.fingerprint(self.repo)
        path = review.stamp_path(self.repo, fp)
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(stamp_for(fp, [dict(finding("high", fid="S5"), file="a.txt")])))
        r = self.commit("--no-edit")
        self.assertNotEqual(r.returncode, 0, r.stderr)
        self.assertIn("S5", r.stderr)

    def test_forged_state_files_make_an_ordinary_commit(self):
        make(self.repo, {"b.py": "x = %s\n" % CURLY})
        git(self.repo, "add", "b.py")
        (self.repo / ".git" / "CHERRY_PICK_HEAD").write_text("not a commit\n")
        r = self.commit()
        self.assertNotEqual(r.returncode, 0, "a CHERRY_PICK_HEAD naming no commit changes nothing")
        self.assertIn("b.py:1:", r.stderr)
        os.remove(self.repo / ".git" / "CHERRY_PICK_HEAD")
        head = git(self.repo, "rev-parse", "HEAD").stdout.strip()
        (self.repo / ".git" / "MERGE_HEAD").write_text(head + "\n")
        make(self.repo, {"deploy.sh": "TOKEN=%s\n" % GHT})
        git(self.repo, "add", "deploy.sh")
        r = self.commit()
        self.assertNotEqual(r.returncode, 0, "new content under a real MERGE_HEAD is still scanned")
        self.assertIn("deploy.sh", r.stderr)
        os.remove(self.repo / ".git" / "MERGE_HEAD")
        make(self.repo / ".git" / "rebase-apply")
        r = self.commit()
        self.assertNotEqual(r.returncode, 0, "and under a rebase-apply folder")
        self.assertIn("deploy.sh", r.stderr)


class Scanner(Base):
    """A2-4, A2-5, A2-9, A2-10, A2-12, A2-13: bin/commit-gate itself."""

    def rules(self, name, data):
        path = self.tmp / "s" / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))
        r = self.gate("--", str(path), cwd=self.tmp)
        return [line.split()[2] for line in r.stdout.splitlines() if line.startswith("HARD")]

    def test_longer_markers_from_conflict_marker_size_block(self):
        wide = "<" * 9 + " Updated upstream\na\n" + "=" * 9 + "\nb\n" + ">" * 9 + " Stashed changes\n"
        make(self.repo, {".gitattributes": "*.txt conflict-marker-size=9\n"})
        self.stage({"a.txt": wide})
        r = self.commit()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("conflict", r.stderr)

    def test_unlabelled_and_crlf_markers_block(self):
        self.assertEqual(self.rules("a.txt", CONFLICT.replace(" HEAD", "").replace(" other", "")), ["conflict"])
        self.assertEqual(self.rules("b.txt", CONFLICT.replace(" HEAD", "").replace("\n", "\r\n")), ["conflict"])
        self.assertEqual(self.rules("c.txt", CONFLICT.replace("\n", "\r")), ["conflict"])

    def test_a_case_variant_config_in_someone_elses_repo_is_ignored(self):
        (self.tmp / "CaseProbe").write_text("")
        if not (self.tmp / "caseprobe").exists():
            self.skipTest("the file system tells letter case apart")
        make(self.repo, {".harness/Config.json": json.dumps({"commit_gate": {"conflict": "warn"}})})
        git(self.repo, "add", ".harness/Config.json")
        make(self.repo, {"a.txt": CONFLICT})
        r = self.gate("--root", str(self.repo), "--", "a.txt")
        self.assertTrue(r.stdout.startswith("HARD"), r.stdout)

    def test_documented_secret_forms_block(self):
        b64 = base64.b64encode(PEM.encode()).decode()
        cases = {
            ".env.production.local": "API_KEY=q8Fj2kLm9Zx\n",
            ".envrc": "export API_TOKEN=q8Fj2kLm9Zxw9Fj2kLm9\n",
            "secret.yaml": "kind: Secret\ndata:\n  tls.key: %s\n" % b64,
            "creds.ps1": ("k = '%s'\n" % AWS).encode("utf-16"),
            "creds32.txt": ("k = '%s'\n" % AWS).encode("utf-32"),
            "cache.yml": "url: redis://:p4ssw0rdQ9@cache.prod.internal:6379\n",
            "credentials": "[default]\naws_secret_access_key = q8Fj2kLm9Zxw9Fj2kLm9Zxq8Fj2kLm9Zxw9Fj2kL\n",
            ".netrc": "machine api.example.org\n  login a@b.c\n  password 9f8e7d6c-5b4a-3c2d-1e0f-a1b2c3d4e5f6\n",
            "id.ppk": "PuTTY-User-Key-File-2: ssh-rsa\nEncryption: none\nPublic-Lines: 1\nAAAAB3NzaC1yc2E\n"
                      "Private-Lines: 1\nAAABAQCq8Fj2kLm9Zxw9\nPrivate-MAC: ab\n",
        }
        for name, data in cases.items():
            with self.subTest(name=name):
                self.assertEqual(self.rules(name, data), ["secret"])

    def test_narrow_escapes_for_samples_and_unchanged_content(self):
        self.assertEqual(self.rules("doc.md", "Keys start with -----BEGIN " + "RSA PRIVATE KEY----- on a line.\n"), [])
        # Round 2 (A4-17, A4-18): a placeholder password counts as a sample only on a local, example or
        # one-word host, and hygiene:allow-secret covers sample values only.
        self.assertEqual(self.rules("guide.md", "postgresql://scott:tiger@localhost/app\n"), [])
        self.assertEqual(self.rules("guide2.md", "postgresql://scott:tiger@db.internal/app\n"), ["secret"])
        self.assertEqual(self.rules("cfg.md", "url: postgres://app:password@db.prod.internal/app  "
                                              "<!-- hygiene:allow-secret -->\n"), [])
        self.assertEqual(self.rules("cfg2.md", "url: postgres://app:s3cr3tPw9@db.prod.internal/app  "
                                               "<!-- hygiene:allow-secret -->\n"), ["secret"])
        self.assertEqual(self.rules("id", PEM.replace("-----\n", "----- hygiene:allow-secret\n", 1)), ["secret"])
        self.assertEqual(self.rules("t.py", "T = '%s'  # hygiene:allow-secret\n" % GHT), ["secret"])
        make(self.repo, {"fixture.pem": PEM})
        git(self.repo, "add", "fixture.pem")
        self.assertEqual(self.commit("--no-verify").returncode, 0)
        os.chmod(self.repo / "fixture.pem", 0o755)
        git(self.repo, "add", "fixture.pem")
        r = self.commit()
        self.assertEqual(r.returncode, 0, "a mode change alone is not new content: " + r.stderr)

    def test_crafted_input_is_quick_and_a_deadline_blocks(self):
        started = time.monotonic()
        self.assertEqual(self.rules("redos.txt", "sk-" * 700000), [])
        self.assertLess(time.monotonic() - started, 10)
        path = make(self.tmp, {"big.txt": "a" * 3_000_000}) / "big.txt"
        r = self.gate("--deadline", "0.001", "--", str(path), cwd=self.tmp)
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("not-checked", r.stdout)


class Messages(Base):
    """A2-13 and the siblings around the git hook's early exits."""

    def test_hygiene_skip_never_skips_secrets_and_says_so(self):
        self.stage({"deploy.sh": "TOKEN=%s\n" % GHT})
        r = self.commit(env={"AI_HYGIENE_SKIP": "1"})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("secret", r.stderr)
        self.assertNotIn("resolve the conflict", r.stderr, "only the help for what was found")
        git(self.repo, "rm", "-q", "--cached", "deploy.sh")
        self.stage({"n.py": "s = %s\n" % CURLY})
        r = self.commit()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("secrets, conflict markers", r.stderr)

    def test_the_gate_runs_when_the_hygiene_scanner_is_missing(self):
        shared = self.tmp / "partial"
        (shared / "bin").mkdir(parents=True)
        os.symlink(ROOT / "engine", shared / "engine")
        for name in ("commit-gate", "harness"):
            os.symlink(ROOT / "bin" / name, shared / "bin" / name)
        self.stage({"deploy.sh": "TOKEN=%s\n" % GHT})
        r = self.commit(env={"AI_RULES_HOME": str(shared)})
        self.assertNotEqual(r.returncode, 0, r.stderr)
        self.assertIn("deploy.sh", r.stderr)

    def test_excluded_gate_agrees_with_the_review_gate_outside_home(self):
        outside = git_init(self.tmp / "outside", files={"a.py": "x = 1\n"})
        (outside / ".harness-skip").write_text("")
        r = subprocess.run([sys.executable, str(HARNESS), "excluded", "--gate", "--cwd", str(outside)],
                           capture_output=True, text=True, env=dict(os.environ), timeout=60)
        self.assertEqual(r.returncode, 4)
        self.assertEqual(review.gate_mode(outside), "quiet")
