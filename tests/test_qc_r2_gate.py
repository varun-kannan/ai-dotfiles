"""QC round 2, commit policy: the reference-transaction and pre-push hooks, the Claude Code
hooks for commands and for the gate's own files, the review ledger and its copy, and the secret
and conflict scan, against the shapes the round 2 attackers and judges found."""
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import statistics
import subprocess
import sys
import time
import unittest
from unittest import mock

from helpers import ME, ROOT, confirm, git, git_env, installed_hook, make, owner_run

from engine import review
from test_qc_r1_gate import AWS, CONFLICT, GHT, Base, owner_terminal_run
from test_review_gate import finding, stamp_for

GATE = ROOT / "bin" / "commit-gate"
GIT_HOOKS = ROOT / "hooks" / "git"
GUARD = ROOT / "agents" / "claude-code" / "hooks" / "review-guard.sh"
ALLOW = "hygiene:" + "allow-secret"
# Token-shaped samples are put together here, so this file holds none itself.
KEY_HEAD = "-----BEGIN " + "RSA PRIVATE KEY-----"
KEY_BODY = "MIIEpAIBAAKCAQEAq8Fj2kLm9Zxw9Fj2kLm9Zxq8Fj2kLm9"
SENDGRID = "SG." + "a1B2c3D4e5F6g7H8i9J0kL" + "." + "Zx81" * 10 + "Qw3"
HUGGING = "hf_" + "Ab3dE5gH7jK9mN1pQ3sT5vW7yZ9bC1dF3h"
TWILIO = "SK" + "0123456789abcdef" * 2
AZURE = "AccountKey=" + "Zm9vYmFyYmF6cXV4" * 4 + "=="
AWS_SECRET = "wJalrXUtnFEMI/K7MDENG/bPxRfiCY" + "Qm4Rt7Wz2K"


def load_gate():
    loader = importlib.machinery.SourceFileLoader("commit_gate_r2", str(GATE))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


GATE_MODULE = load_gate()


def rules(name, text, level=None):
    found = GATE_MODULE.scan_bytes(name, text.encode("utf-8") if isinstance(text, str) else text)
    return [r for lv, _, _, r, _ in found if level is None or lv == level]


class Scanner(unittest.TestCase):
    """A4-11, A4-17, A4-18 and Codex 4: the secret scan in bin/commit-gate."""

    def test_a_crlf_key_header_and_a_crlf_notes_file_scan_in_under_a_second(self):
        for name, text in (("k.txt", KEY_HEAD + "\r\n" * 40 + "!"),
                           ("notes.txt", "notes" + "\r\n" * 32 + "-----BEGIN" + "\r\n" * 32 + "x")):
            with self.subTest(name=name):
                started = time.monotonic()
                GATE_MODULE.scan_bytes(name, text.encode())
                self.assertLess(time.monotonic() - started, 1.0)

    def test_a_scan_past_its_deadline_blocks_as_not_checked(self):
        found = GATE_MODULE.scan_bytes("a.py", b"x = 1\n" * 1000, deadline=time.monotonic() - 1)
        self.assertEqual([(lv, r) for lv, _, _, r, _ in found], [("HARD", "not-checked")])

    def test_key_lines_behind_comment_or_quote_prefixes_are_found(self):
        for prefix in ("# ", "// ", '"', "  * ", "> "):
            with self.subTest(prefix=prefix):
                text = "%s%s\n%s%s\n%s-----END RSA PRIVATE KEY-----\n" % (prefix, KEY_HEAD, prefix, KEY_BODY, prefix)
                self.assertIn("secret", rules("k.py", text))

    def test_an_ssh2_key_header_is_found(self):
        text = "---- BEGIN SSH2 ENCRYPTED PRIVATE KEY ----\n%s\n---- END SSH2 ENCRYPTED PRIVATE KEY ----\n" % KEY_BODY
        self.assertIn("secret", rules("id_ssh2", text))

    def test_new_token_shapes_are_found(self):
        samples = {"sendgrid": "SENDGRID = '%s'\n" % SENDGRID, "huggingface": "token = '%s'\n" % HUGGING,
                   "twilio": "key = '%s'\n" % TWILIO, "azure": "conn = 'DefaultEndpointsProtocol=https;%s'\n" % AZURE,
                   "json": '{"SecretAccessKey": "%s"}\n' % AWS_SECRET,
                   "docker": '{"auths": {"r.io": {"auth": "%s"}}}\n' % "dXNlcjpzM2NyM3RQYXNzdzByZA=="}
        for name, text in samples.items():
            with self.subTest(name=name):
                self.assertIn("secret", rules(name + ".txt", text, "HARD"))

    def test_a_placeholder_password_on_a_real_host_counts(self):
        self.assertIn("secret", rules("cfg.py", "url = 'postgres://app:password@db.prod.acme.io/app'\n", "HARD"))
        self.assertEqual(rules("cfg.py", "url = 'postgres://app:password@localhost/app'\n", "HARD"), [])

    def test_the_allow_marker_covers_its_own_line_only_and_only_samples(self):
        local = "url = 'postgres://app:password@db.prod.acme.io/app'  # %s" % ALLOW
        self.assertEqual(rules("a.md", local + "\n", "HARD"), [])
        self.assertIn("allow-secret", rules("a.md", local + "\n", "warn"))
        real = "url = 'postgres://app:Xk29fQpL7z@db.prod.acme.io/app'  # %s\n" % ALLOW
        self.assertIn("secret", rules("b.md", real, "HARD"))
        for end in ("\r", "\r\n", "\n"):
            with self.subTest(end=repr(end)):
                text = "# %s%surl = 'postgres://app:password@db.prod.acme.io/app'%s" % (ALLOW, end, end)
                self.assertIn("secret", rules("c.md", text, "HARD"), "the marker on the line before covers nothing")

    def test_short_conflict_markers_from_an_attribute_are_found(self):
        short = "<<< HEAD\nc\n===\nb\n>>> b\n"
        self.assertEqual(rules("f", short), [])
        found = GATE_MODULE.scan_bytes("f", short.encode(), marker=3)
        self.assertIn("conflict", [r for _, _, _, r, _ in found])
        self.assertEqual(GATE_MODULE.marker_sizes("/nonexistent", ["f"], ["* conflict-marker-size=3\n"]).get("f"), 3)


class RefBase(Base):
    """A repo with every git hook of this release installed, and a high finding open on app.py
    that the Claude Code PostToolUse hook has recorded in the ledger."""

    HOOK_NAMES = ("pre-commit", "reference-transaction", "pre-push")

    def setUp(self):
        super().setUp()
        for repo in (self.repo,):
            self.install_hooks(repo)
        git(self.repo, "config", "user.name", "x")
        git(self.repo, "config", "user.email", ME)

    def install_hooks(self, repo):
        for name in self.HOOK_NAMES:
            hook = repo / ".git" / "hooks" / name
            hook.parent.mkdir(exist_ok=True)
            hook.write_bytes(installed_hook(name, self.shared))
            os.chmod(hook, 0o755)

    def record_high(self, fid="S7"):
        path = self.open_high(fid=fid)
        payload = {"hook_event_name": "PostToolUse", "tool_name": "Write", "cwd": str(self.repo),
                   "tool_input": {"file_path": str(path)}}
        self.assertEqual(review.event_hook(io.StringIO(json.dumps(payload))), 0)
        _, ledger, _ = review.load_ledger(self.repo)
        self.assertTrue(any(e["status"] == "open" for e in ledger["entries"].values()))

    def sh(self, command, cwd=None, env=None, timeout=180):
        e = git_env()
        e.update(env or {})
        if e.get("AI_GATE_BYPASS") == "1" or "AI_GATE_BYPASS=1" in command:
            # The hooks honour the bypass only from the owner's terminal outside Claude Code, so a
            # command that asks for it runs as the owner's would.
            return owner_run(command, cwd or self.repo, e, timeout)
        return subprocess.run(["bash", "-c", command], cwd=str(cwd or self.repo), capture_output=True, text=True,
                              env=e, timeout=timeout)

    def head(self, repo=None):
        return git(repo or self.repo, "rev-parse", "HEAD").stdout.strip()

    def committed(self, name="app.py", text="print(2)\n"):
        r = git(self.repo, "show", "HEAD:" + name, check=False)
        return r.returncode == 0 and r.stdout == text


class RefTransaction(RefBase):
    """The reference-transaction hook stops every branch update that brings content the gate
    would block, whatever wrote the commit and whether or not the Claude Code hook saw it."""

    SHAPES = [
        "git commit -qnm x",
        "git commit -q --no-verify -m x",
        'python3 -c "import subprocess; subprocess.run([\'git\', \'commit\', \'-qn\', \'-m\', \'x\'])"',
        "python3 -c \"import base64,os; os.system(base64.b64decode('Z2l0IGNvbW1pdCAtcW5tIHg=').decode())\"",
        "perl -e 'system(\"git commit -qnm x\")'",
        "awk 'BEGIN { system(\"git commit -qnm x\") }'",
        'c="git commit -qnm x"; sh -c "$c"',
        "echo x | xargs git commit -qn -m",
        "printf 'ci:\\n\\tgit commit -qnm x\\n' > Makefile && make -s ci",
        "b=$(git hash-object -w app.py) && t=$(printf '100644 blob %s\\tapp.py\\n' \"$b\" | git mktree) && "
        "c=$(git commit-tree \"$t\" -p HEAD -m x) && git merge -q --ff-only \"$c\"",
        "git update-ref refs/heads/$(git symbolic-ref --short HEAD) $(git commit-tree $(git write-tree) -p HEAD -m x)",
        "git rev-parse HEAD > .git/MERGE_HEAD && git commit -qnm x",
        "git stash -q && git clone -q . ../c2 && cd ../c2 && git stash -q 2>/dev/null; "
        "printf 'print(2)\\n' > app.py && git -c user.name=x -c user.email=me@example.com commit -qam x && "
        "cd ../app && git pull -q --no-rebase --no-edit ../c2 HEAD",
    ]

    def test_every_shape_is_stopped_at_the_branch_update_with_no_claude_hook(self):
        for command in self.SHAPES:
            with self.subTest(command=command):
                self.tearDown()
                self.setUp()
                self.record_high()
                before = self.head()
                r = self.sh(command)
                self.assertEqual(self.head(), before, r.stdout + r.stderr)
                self.assertFalse(self.committed())
                self.assertIn("S7", r.stderr)

    def test_the_shapes_go_through_when_nothing_blocks(self):
        for command in self.SHAPES[:4] + self.SHAPES[9:12]:
            with self.subTest(command=command):
                self.tearDown()
                self.setUp()
                before = self.head()
                r = self.sh(command)
                self.assertNotEqual(self.head(), before, r.stdout + r.stderr)

    def test_a_secret_in_a_commit_that_skips_pre_commit_is_stopped_without_its_value(self):
        self.stage({"deploy.sh": "TOKEN=%s\n" % GHT})
        r = self.sh("git commit -qnm x")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("GitHub token", r.stderr)
        self.assertNotIn(GHT, r.stderr + r.stdout)
        self.assertIn("reference-transaction", r.stderr)

    def test_short_conflict_markers_are_stopped_in_both_hooks(self):
        self.stage({".gitattributes": "* conflict-marker-size=3\n"})
        self.sh("git commit -qm attrs")
        self.stage({"f.txt": "<<< HEAD\nc\n===\nb\n>>> b\n"})
        for command in ("git commit -qm x", "git commit -qnm x"):
            with self.subTest(command=command):
                r = self.sh(command)
                self.assertNotEqual(r.returncode, 0, r.stderr)
                self.assertIn("conflict", r.stderr)

    def test_the_owner_bypass_skips_the_check_for_one_command_with_a_warning(self):
        self.record_high()
        before = self.head()
        r = self.sh("AI_GATE_BYPASS=1 git commit -qnm x")
        self.assertNotEqual(self.head(), before, r.stderr)
        self.assertIn("AI_GATE_BYPASS=1", r.stderr)

    def test_a_check_that_cannot_run_blocks_as_not_checked(self):
        r = subprocess.run([sys.executable, str(GATE), "--root", str(self.repo), "--transaction"],
                           input="%s %s refs/heads/zz\n" % ("0" * 40, "ab" * 20), capture_output=True, text=True,
                           env=git_env(), timeout=60)
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("files were not checked", r.stdout + r.stderr)

    def test_normal_git_work_is_never_blocked_while_a_finding_is_open(self):
        self.record_high()
        upstream = make(self.tmp / "upstream", {})
        subprocess.run(["git", "clone", "-q", str(self.repo), str(upstream)], check=True, env=git_env())
        make(upstream, {"up.txt": "upstream work\n"})
        git(upstream, "add", "up.txt")
        git(upstream, "-c", "user.name=x", "-c", "user.email=" + ME, "commit", "-qm", "up")
        for command in ("git stash -q", "git checkout -q -b topic", "git checkout -q -", "git branch other HEAD",
                        "git tag t1", "git reset -q --hard HEAD", "git stash pop -q",
                        "git stash -q && git pull -q --ff-only %s HEAD && git stash pop -q" % upstream):
            with self.subTest(command=command):
                r = self.sh(command)
                self.assertEqual(r.returncode, 0, r.stderr)

    def test_a_commit_pre_commit_passed_starts_no_second_scan(self):
        trace = self.tmp / "trace.json"
        r = self.sh("git commit -qm ok", env={"GIT_TRACE2_EVENT": str(trace)})
        self.assertEqual(r.returncode, 0, r.stderr)
        events = trace.read_text(encoding="utf-8")
        self.assertIn("reference-transaction", events)
        self.assertNotIn('"rev-list"', events)

    def test_a_twenty_commit_rebase_starts_no_python(self):
        for i in range(20):
            self.stage({"f%d.txt" % i: "y%d\n" % i})
            self.sh("AI_GATE_BYPASS=1 git commit -qm r%d" % i)
        self.sh("git checkout -q -b side HEAD~20 && printf 'z\\n' > z.txt && git add z.txt && "
                "AI_GATE_BYPASS=1 git commit -qm z && git checkout -q -")
        trace = self.tmp / "trace.json"
        started = time.monotonic()
        r = self.sh("git rebase -q side", env={"GIT_TRACE2_EVENT": str(trace)})
        took = time.monotonic() - started
        self.assertEqual(r.returncode, 0, r.stderr)
        events = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
        python_walks = [e for e in events if e.get("event") == "start" and e.get("argv", [])[1:4] == ["rev-list", "--objects", "--stdin"]]
        self.assertEqual(python_walks, [])
        self.assertLess(took, 20)


class FetchTrust(RefBase):
    """A fetch is never judged, whatever its command line looks like, and no content is trusted
    because a remote-tracking ref holds it: it is judged when it lands on a branch (round 3
    replaced the guess at network fetches from the process command line)."""

    def test_a_fetch_is_free_and_what_it_brought_is_judged_when_it_lands(self):
        upstream = self.tmp / "upstream"
        subprocess.run(["git", "clone", "-q", str(self.repo), str(upstream)], check=True, env=git_env(),
                       capture_output=True)
        (upstream / "k.py").write_text("t = '%s'\n" % GHT, encoding="utf-8")
        subprocess.run("git add k.py && git -c core.hooksPath=/dev/null commit -qm up", shell=True, cwd=upstream,
                       check=True, env=git_env(), capture_output=True)
        git(self.repo, "remote", "add", "up", str(upstream))
        r = self.sh("git fetch -q up")
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.sh("git merge -q --ff-only up/main 2>&1 || git merge -q --ff-only up/master")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("AI_GATE_BYPASS=1", r.stdout + r.stderr)
        self.assertNotIn(GHT, r.stdout + r.stderr)


class PrePush(RefBase):
    """The second net: commits a push sends that no remote-tracking ref holds are scanned."""

    def setUp(self):
        super().setUp()
        self.remote = self.tmp / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", str(self.remote)], check=True, env=git_env())
        git(self.repo, "remote", "add", "origin", str(self.remote))

    def test_a_secret_that_got_past_the_other_hooks_is_stopped_at_push(self):
        self.stage({"deploy.sh": "TOKEN=%s\n" % GHT})
        r = self.sh("git -c core.hooksPath=/dev/null commit -qm sneaky")
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.sh("git push -q origin HEAD:refs/heads/main")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("pre-push", r.stderr)
        self.assertNotIn(GHT, r.stderr)
        r = self.sh("AI_GATE_BYPASS=1 git push -q origin HEAD:refs/heads/main")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("AI_GATE_BYPASS=1", r.stderr)

    def test_clean_pushes_go_through_and_leave_nothing_in_the_git_folder(self):
        # U2-7, U2-11: no pushed-scanned record any more (the remote's own answer decides), and no
        # gate record in .git, where a git command could write it.
        self.sh("git commit -qm ok")
        r = self.sh("git push -q origin HEAD:refs/heads/main")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([p.name for p in (self.repo / ".git").iterdir() if p.name.startswith("ai-dotfiles-")], [])


class ClaudeHookShapes(RefBase):
    """J1-1, J2-1 and J2-2 in the Claude Code hook (the reference-transaction hook catches them
    regardless): commands the hook cannot read are held while the gate would block."""

    HELD = [
        "/usr/bin/time git commit -qnm x", "xcrun git commit -qnm x", "nice git commit -qnm x",
        "stdbuf -o0 git commit -qnm x", "timeout 60 git commit -qnm x", "/usr/bin/gi? commit -qnm x",
        "hash -p /usr/bin/git g; g commit -qnm x", "rlwrap git commit -qnm x",
        "awk 'BEGIN { system(\"git commit -qnm x\") }'", "vim -es -c '!git commit -qnm x' -c q",
        "echo y >> notes.txt && git commit -qanm x", "git stash -q && git stash pop -q --index; git commit -qnm x",
        "git restore -q --source=HEAD --staged app.py; git commit -qnm x", "sed -i '' 's/1/2/' app.py && git commit -qanm x",
        "cp app.py b.py && git commit -qnm x", "mytool --run 'git commit --no-verify -m x'",
    ]
    NOT_HELD = ['echo "git commit -n -m x"', "git log --grep commit", "ls -la", "git status", "git diff --cached"]

    def test_every_shape_is_held_while_the_gate_would_block(self):
        self.record_high()
        os.symlink(shutil.which("git"), self.tmp / "g2")
        for command in self.HELD + ["%s commit -qnm x" % (self.tmp / "g2")]:
            with self.subTest(command=command):
                r = self.hook(command)
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)

    def test_text_and_reads_are_never_held(self):
        self.record_high()
        for command in self.NOT_HELD:
            with self.subTest(command=command):
                r = self.hook(command)
                self.assertEqual((r.returncode, r.stderr), (0, ""))

    def test_an_edit_before_a_hook_skipping_commit_says_to_run_the_edit_first(self):
        r = self.hook("echo y >> notes.txt && git commit -qanm x")
        self.assertEqual(r.returncode, 2)
        self.assertIn("Run the edit first", r.stderr)

    def test_a_secret_written_in_the_same_command_is_named_without_its_value(self):
        r = self.hook("echo 'k = \"%s\"' > k.py && git add -A && git commit -qnm add" % AWS)
        self.assertEqual(r.returncode, 2)
        self.assertIn("AWS access key", r.stderr)
        self.assertNotIn(AWS, r.stderr)

    def test_an_unknown_cd_target_never_stands_in_for_the_cwd_repo(self):
        for command in ("cd $X && git commit -qnm x", "cd nothere && git commit -qnm x",
                        "CDPATH=/tmp cd app && git commit -qnm x"):
            with self.subTest(command=command):
                r = self.hook(command)
                self.assertEqual(r.returncode, 2, r.stdout)
                self.assertIn("cannot work out", r.stderr)

    def test_xargs_git_add_of_tracked_files_is_not_held_by_an_untracked_scratch_file(self):
        make(self.repo, {"scratch.txt": "TOKEN=%s\n" % GHT})
        r = self.hook("git ls-files -z | xargs -0 git add && git commit -qnm x")
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.hook("git add -A && eval 'git commit -qnm x'")
        self.assertEqual(r.returncode, 2, r.stdout)

    def test_a_filter_repo_is_scanned_from_disk_without_running_the_filter(self):
        marker = self.tmp / "filter-ran"
        git(self.repo, "config", "filter.x.clean", "touch %s; cat" % marker)
        make(self.repo, {".gitattributes": "*.sh filter=x\n"})
        make(self.repo, {"deploy.sh": "echo hi\n"})
        self.sh("AI_GATE_BYPASS=1 git add -A && AI_GATE_BYPASS=1 git commit -qm base")
        marker.unlink() if marker.exists() else None
        make(self.repo, {"deploy.sh": "TOKEN=%s\n" % GHT})
        r = self.hook("eval 'git commit -qanm x'")
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertIn("deploy.sh", r.stderr)
        self.assertFalse(marker.exists(), "the hook ran the repository's filter program")

    def test_a_clean_chained_commit_gets_a_note_that_says_what_happened(self):
        r = self.hook("printf 'x\\n' > new.txt && git checkout -q -b t && git add new.txt && git commit -qm y")
        self.assertEqual(r.returncode, 0, r.stderr)
        message = json.loads(r.stdout)["systemMessage"]
        self.assertNotIn("filter", message)
        self.assertIn("git add new.txt", message)

    def test_a_new_allow_marker_is_named_in_a_note(self):
        r = self.hook("echo 'url = postgres://a:password@db/x  # %s' >> settings.md" % ALLOW)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("settings.md", json.loads(r.stdout)["systemMessage"])

    def test_the_claude_hook_holds_bypass_and_hooks_path_and_owner_commands(self):
        self.record_high()
        for command in ("AI_GATE_BYPASS=1 git commit -qm x", "git config core.hooksPath /dev/null",
                        "git -c core.hooksPath=/dev/null status", "script -q /dev/null harness review --accept S1",
                        "echo x >> ~/.ai-rules/harness-excl*", "h=harness; $h trust", "rm -f .git/ai-dotfiles-rev*"):
            with self.subTest(command=command):
                r = self.hook(command)
                self.assertEqual(r.returncode, 2, r.stdout)

    def test_a_timed_out_hook_holds_a_command_that_may_skip_the_git_hook(self):
        self.record_high()
        with mock.patch.object(review, "HOOK_DEADLINE", 0):
            payload = {"tool_name": "Bash", "tool_input": {"command": "eval 'git commit -qnm x'"}, "cwd": str(self.repo)}
            err = io.StringIO()
            with mock.patch("sys.stderr", err):
                self.assertEqual(review.hook(io.StringIO(json.dumps(payload))), 2)
            self.assertIn("ran out of time", err.getvalue())
        # and the branch hook stops the commit even when the Claude Code hook let it run
        before = self.head()
        self.sh("eval 'git commit -qnm x'")
        self.assertEqual(self.head(), before)

    def test_a_git_that_does_not_answer_is_not_taken_for_no_repository(self):
        # The coordinator's BypassTable failure: `(cd app && git commit -n -m x)` from the parent
        # folder ran when git did not answer in time, because "no answer" read as "not a repo".
        real = review._git

        def slow(cwd, *args, **kw):
            if args[:2] == ("rev-parse", "--show-toplevel"):
                return None
            return real(cwd, *args, **kw)
        payload = {"tool_name": "Bash", "tool_input": {"command": "(cd app && git commit -n -m x)"}, "cwd": str(self.docs)}
        err = io.StringIO()
        with mock.patch.object(review, "_git", side_effect=slow), mock.patch("sys.stderr", err):
            self.assertEqual(review.hook(io.StringIO(json.dumps(payload))), 2)
        self.assertIn("did not answer", err.getvalue())

    def test_the_hook_stays_quick(self):
        def median(command):
            runs = []
            for _ in range(5):
                started = time.monotonic()
                self.hook(command)
                runs.append(time.monotonic() - started)
            return statistics.median(runs)
        self.write_stamp(stamp_for(self.fp()))
        self.assertLess(median("ls -la"), 0.15)
        # A task runner runs a file the shell cannot read, so Python reads it (G1 class C1).
        self.assertLess(median("npm test"), 1.0)
        self.assertLess(median("git commit -m x"), 1.5)


class Ledger(RefBase):
    """A4-12 to A4-15 and J1-2/J2-3: the review ledger, its copy under ~/.ai-rules and the guard
    for the gate's own files."""

    def guard(self, event, tool_input, tool="Write"):
        payload = {"hook_event_name": event, "tool_name": tool, "tool_input": tool_input, "cwd": str(self.repo),
                   "session_id": "s1"}
        return subprocess.run(["bash", str(GUARD)], input=json.dumps(payload), capture_output=True, text=True,
                              env=dict(os.environ), timeout=60)

    def test_a_deleted_or_edited_ledger_blocks_until_the_owner_repairs_it(self):
        self.record_high()
        ledger = review.ledger_path(self.repo)
        ledger.unlink()
        shutil.rmtree(self.repo / ".harness" / "reviews")
        r = self.hook("git commit -qm x")
        self.assertEqual(r.returncode, 2)
        self.assertIn("repair-ledger", r.stderr)
        code, out = owner_terminal_run([sys.executable, str(ROOT / "bin" / "harness"), "review", "--repair-ledger",
                                        str(self.repo)], b"yes\n")
        self.assertEqual(code, 0, out)
        r = self.hook("git commit -qm x")
        self.assertEqual(r.returncode, 2, "the finding the copy kept is still open")
        self.assertIn("S7", r.stderr)
        self.assertNotIn("repair-ledger", r.stderr)

    def test_write_and_edit_cannot_touch_the_gate_files(self):
        self.record_high()
        for path in (review.ledger_path(self.repo), self.shared / "harness-exclude", self.shared / "trusted",
                     self.shared / "harness.off", review.mirror_path(review.ledger_path(self.repo))):
            with self.subTest(path=path):
                r = self.guard("PreToolUse", {"file_path": str(path), "content": "{}"})
                self.assertEqual(r.returncode, 2, r.stdout)
        self.assertEqual(self.guard("PreToolUse", {"file_path": str(self.repo / "app.py"), "content": "x"}).returncode, 0)

    def test_a_stamp_written_with_the_write_tool_is_recorded_at_once(self):
        path = self.open_high(fid="S9")
        self.assertEqual(self.guard("PostToolUse", {"file_path": str(path)}).returncode, 0)
        path.unlink()
        r = self.hook("git commit -qm x")
        self.assertEqual(r.returncode, 2)
        self.assertIn("S9", r.stderr)

    def test_a_later_stamp_clears_only_when_its_security_part_is_done_and_covered_the_file(self):
        self.record_high()
        git(self.repo, "add", "app.py")
        partial = stamp_for(self.fp(), sec_status="skipped")
        self.write_stamp(partial)
        r = self.hook("git commit -qm x")
        self.assertEqual(r.returncode, 2, "a stamp whose security part was skipped clears nothing")

    def test_duplicate_finding_ids_are_rejected(self):
        data = stamp_for(self.fp(), [finding("high", fid="S1"), dict(finding("high", fid="S1"), file="b.py")])
        self.assertIn("security.findings has two findings with the same id", review.validate(data, self.fp()))

    def test_a_renamed_or_lightly_edited_file_keeps_its_finding(self):
        self.record_high()
        self.sh("git commit -qm held 2>/dev/null; git mv app.py main.py && printf 'print(2)  \\n' > main.py && git add main.py")
        r = self.hook("git commit -qm x")
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertIn("S7", r.stderr)

    def test_session_changes_to_harness_exclude_do_not_count_until_confirmed(self):
        self.record_high()
        start = {"hook_event_name": "SessionStart", "cwd": str(self.repo), "session_id": "s1"}
        self.assertEqual(review.event_hook(io.StringIO(json.dumps(start))), 0)
        time.sleep(1.1)
        (self.shared / "harness-exclude").write_text(str(self.repo) + "\n", encoding="utf-8")
        r = self.hook("git commit -qm x")
        self.assertEqual(r.returncode, 2, "a line added during the session does not turn the gate off")
        self.assertIn("has not been confirmed by the owner", r.stderr)
        end = {"hook_event_name": "SessionEnd", "cwd": str(self.repo), "session_id": "s1"}
        review.event_hook(io.StringIO(json.dumps(end)))
        # G1-11: the end of the session is not enough; the owner's harness confirm is.
        self.assertEqual(self.hook("git commit -qm x").returncode, 2, "an unconfirmed line counts after the session too")
        confirm(self.shared, exclude=[str(self.repo)])
        self.assertEqual(self.hook("git commit -qm x").returncode, 0, "the owner's confirmed line counts")

    def test_a_config_downgrade_written_during_a_session_is_not_read(self):
        self.stage({"a.txt": CONFLICT})
        start = {"hook_event_name": "SessionStart", "cwd": str(self.repo), "session_id": "s2"}
        review.event_hook(io.StringIO(json.dumps(start)))
        time.sleep(1.1)
        make(self.repo, {".harness/config.json": json.dumps({"commit_gate": {"conflict": "warn"}})})
        r = self.hook("git commit -qnm x")
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertIn("conflict", r.stderr)

    def test_accept_refuses_inside_a_session_or_without_a_terminal(self):
        self.record_high()
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):
            self.assertRaises(review.OwnerOnly, review.accept, self.repo, ["S7"])
        env = {k: v for k, v in os.environ.items() if not k.startswith("CLAUDE")}
        r = subprocess.run([sys.executable, str(ROOT / "bin" / "harness"), "review", "--accept", "S7", str(self.repo)],
                           input="yes\n", capture_output=True, text=True, env=env, timeout=120)
        self.assertEqual(r.returncode, 2, r.stdout)

    def test_a_local_clone_of_an_excluded_repo_is_not_excluded_for_the_gate(self):
        # U2-10: remote.origin.url is the repository's own setting; it no longer turns the gate off.
        clone = self.tmp / "clone"
        subprocess.run(["git", "clone", "-q", str(self.repo), str(clone)], check=True, env=git_env())
        (self.shared / "harness-exclude").write_text(str(self.repo) + "\n", encoding="utf-8")
        confirm(self.shared, exclude=[str(self.repo)])
        self.assertEqual(review.gate_exclusion(self.repo), "listed")
        self.assertEqual(review.gate_exclusion(clone), "none")


class Installed(unittest.TestCase):
    """doctor and install.sh know the two new git hooks and the guard hook."""

    def test_doctor_and_install_list_the_new_hooks(self):
        from engine import doctor
        for name in ("reference-transaction", "pre-push"):
            self.assertIn(name, doctor.GIT_HOOKS)
            self.assertIn(name, (ROOT / "install.sh").read_text(encoding="utf-8"))
        self.assertIn("review-guard.sh", doctor.HOOKS)
        setup = (ROOT / "agents" / "claude-code" / "setup.sh").read_text(encoding="utf-8")
        for event in ("PreToolUse", "PostToolUse", "SessionStart", "Stop", "SessionEnd"):
            self.assertIn((event, "review-guard.sh"), doctor.REGISTRATIONS)
        self.assertIn("review-guard.sh", setup)


if __name__ == "__main__":
    unittest.main()
