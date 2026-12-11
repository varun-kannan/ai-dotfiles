"""Full audit, git side (U2 and the G1 gap items for it): message fast paths, what counts as judged,
what counts as held by a remote, gate records and exclusion that a git command or a caller could
write, the hooks standing down, fetches of upstream tags, malformed stamps and forged clears."""
import hashlib
import json
import os
import subprocess

from helpers import ROOT, confirm, git, git_env, make, owner_run
from engine import review
from test_qc_r1_gate import AWS, PEM
from test_qc_r3_gate import R3Base
from test_review_gate import finding, stamp_for

GIT_HOOKS = ROOT / "hooks" / "git"


def signal_of(name):
    """The hook's SIGNAL lines and its signal() function, as shell text to eval."""
    return "\n".join(l for l in (GIT_HOOKS / name).read_text().splitlines() if l.startswith(("SIGNAL=", "signal()")))


def signal_matches(name, data):
    # In a UTF-8 locale, as in a terminal: tr there stops at the first byte that is not UTF-8.
    r = subprocess.run(["bash", "-c", "eval \"$0\"; signal", signal_of(name)], input=data, capture_output=True,
                       env=dict(os.environ, LC_ALL="en_US.UTF-8"))
    return r.returncode == 0


class Base(R3Base):
    def setUp(self):
        super().setUp()
        self.sh("git commit -qm one")

    def bare(self, name):
        path = self.tmp / (name + ".git")
        subprocess.run(["git", "init", "-q", "--bare", str(path)], check=True, env=git_env())
        return path

    def remote_has(self, bare, text=AWS[:8]):
        out = subprocess.run(["git", "--git-dir", str(bare), "log", "--all", "-p", "--format=%B"],
                             capture_output=True, text=True, env=git_env()).stdout
        return text in out

    def branch_has_secret(self, ref="HEAD"):
        out = self.sh("git log -p --format=%%B %s" % ref).stdout
        return AWS[:8] in out


class MessageFastPaths(Base):
    """U2-1, U2-4, U2-5: no shell shortcut lets a message through that the scanner would hold."""

    def test_the_signal_is_one_pattern_and_a_superset_of_the_scanner(self):
        self.assertEqual(signal_of("reference-transaction"), signal_of("commit-msg"))
        samples = [AWS, "ghp_" + "Zx81" * 9, "glpat-" + "a" * 20, "xoxb-" + "1" * 12, "sk_live_" + "a" * 24,
                   "AIza" + "B" * 35, "npm_" + "a1" * 18, "SG." + "a" * 22 + "." + "b" * 43, "hf_" + "a" * 34,
                   "SK" + "0123456789abcdef" * 2, "AccountKey=" + "A" * 40, "accountkey=" + "a" * 40,
                   "SharedAccessKey=" + "A" * 44, "aws_secret_access_key = " + "A" * 40,
                   "AWS_SECRET_KEY=" + "a" * 40, PEM, PEM.lower(), "https://bob:hunter2x@db.prod.io/x",
                   '{"auths": {"r": {"auth": "%s"}}}' % "Ym9iOmh1bnRlcjJ4eQ==",
                   "sk-proj-" + "a" * 10 + "T3BlbkFJ" + "b" * 10,
                   "AccountKey=".replace("K", "\u212a") + "A" * 40, "aws_\u017fecret_key=" + "A" * 40,
                   "-----BEGIN RSA PR\u0130VATE KEY-----\n" + "A" * 64 + "\n-----END RSA PRIVATE KEY-----"]
        gate = self.gate_module()
        for text in samples:
            with self.subTest(text=text[:30]):
                for data in (text.encode(), b"\xff " + text.encode(), text.encode("utf-16"), text.encode("utf-16-le"),
                             text.encode("utf-32")):
                    if gate.scan_message("(m)", data):
                        self.assertTrue(signal_matches("reference-transaction", data))
                        self.assertTrue(signal_matches("commit-msg", data))
                self.assertTrue(gate.scan_message("(m)", text.encode()), "scanner misses the sample itself")
        self.assertFalse(signal_matches("reference-transaction", "Fix the parser for nested lists\n".encode()))

    def gate_module(self):
        import importlib.machinery
        import importlib.util
        loader = importlib.machinery.SourceFileLoader("commit_gate_audit", str(ROOT / "bin" / "commit-gate"))
        spec = importlib.util.spec_from_loader("commit_gate_audit", loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        return mod

    def test_a_stopped_commit_leaves_no_approval_for_a_no_verify_commit(self):
        make(self.repo, {"a.txt": "hello\n"})
        self.sh("git add a.txt")
        self.assertNotEqual(self.sh("git commit -qm 'deploy key %s'" % AWS).returncode, 0)
        self.sh("git commit -q --no-verify -m 'deploy key %s'" % AWS)
        self.assertFalse(self.branch_has_secret("HEAD -1"))

    def test_messages_the_old_shortcuts_let_through_are_held(self):
        for args in (["-c", "i18n.commitEncoding=IBM037", "commit", "--allow-empty", "--no-verify", "-qm", "k " + AWS],
                     ["commit", "--allow-empty", "-qm", "ACCOUNTKEY=" + "a" * 40],
                     ["commit", "--allow-empty", "--no-verify", "-qm", "accountkey=" + "a" * 40],
                     ["commit", "--allow-empty", "-qm", PEM.lower()]):
            with self.subTest(args=args[-1][:20]):
                before = self.head()
                git(self.repo, *args, check=False)
                self.assertEqual(self.head(), before)


class JudgedMeansJudged(Base):
    """U2-2, U2-3, U2-7: a cache, a branch or a symbolic ref never stands in for judging a push."""

    def test_a_judged_tip_does_not_carry_an_unjudged_parent_to_the_remote(self):
        up = self.bare("up")
        self.sh("git remote add up %s && git push -q up HEAD:main" % up)
        bad = self.secret_commit()
        self.sh("git update-ref refs/heads/%s %s" % (self.sh("git symbolic-ref --short HEAD").stdout.strip(), bad),
                env={"AI_GATE_BYPASS": "1"})
        self.sh("git reset -q --hard")
        make(self.repo, {"clean.txt": "ok\n"})
        self.sh("git add clean.txt && git commit -qm clean")
        self.assertNotEqual(self.sh("git push -q up HEAD:main").returncode, 0)
        self.assertNotEqual(self.sh("git push -q up HEAD:main").returncode, 0)
        self.assertFalse(self.remote_has(up))

    def test_no_symbolic_branch_is_made(self):
        result = self.sh("git symbolic-ref refs/heads/w refs/remotes/x/w")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("symbolic", result.stderr)
        self.assertEqual(self.sh("git rev-parse -q --verify refs/heads/w").returncode, 1)

    def test_a_push_to_one_remote_vouches_for_nothing_at_another(self):
        x, y = self.bare("x"), self.bare("y")
        bad = self.secret_commit()
        self.sh("git push -q %s %s:refs/heads/main" % (x, bad), env={"AI_GATE_BYPASS": "1"})
        p = self.sh("git commit-tree HEAD^{tree} -p %s -m p" % bad).stdout.strip()
        self.sh("git push -q %s %s:refs/heads/main" % (x, p))
        self.assertNotEqual(self.sh("git push -q %s %s:refs/heads/main" % (y, p)).returncode, 0)
        self.assertFalse(self.remote_has(y))

    def test_a_remote_tracking_tip_from_a_local_fetch_is_judged_at_push(self):
        real, fake = self.bare("real"), self.bare("fake")
        bad = self.secret_commit()
        self.sh("git push -q %s %s:refs/heads/main" % (fake, bad), env={"AI_GATE_BYPASS": "1"})
        self.sh("git remote add origin %s && git push -q origin HEAD:main" % real)
        self.sh("git -c remote.origin.url=%s fetch -q origin" % fake)
        self.sh("git fetch -q %s +refs/heads/main:refs/remotes/origin/main" % fake)
        self.assertNotEqual(self.sh("git push -q origin refs/remotes/origin/main:refs/heads/main").returncode, 0)
        self.assertFalse(self.remote_has(real))

    def test_a_new_branch_of_what_the_remote_holds_is_pushed_without_rescanning(self):
        up = self.bare("up2")
        bad = self.secret_commit()
        self.sh("git push -q %s %s:refs/heads/main" % (up, bad), env={"AI_GATE_BYPASS": "1"})
        self.sh("git remote add up %s && git fetch -q up" % up)
        self.sh("git branch feature refs/remotes/up/main", env={"AI_GATE_BYPASS": "1"})
        result = self.sh("git push -q up feature")
        self.assertEqual(result.returncode, 0, result.stderr)


class Records(Base):
    """U2-10, U2-11, G1-1: what a git command or any caller can write decides nothing."""

    def test_records_written_into_the_git_folder_are_not_read(self):
        up = self.bare("up")
        bad = self.secret_commit()
        for name in ("ai-dotfiles-scanned-commits", "ai-dotfiles-pushed-scanned", "ai-dotfiles-clone-baseline"):
            self.sh("git log -1 --format=%%H --output=.git/%s %s" % (name, bad))
        self.sh("git branch evil %s" % bad, env={"AI_GATE_BYPASS": "1"})
        self.assertNotEqual(self.sh("git push -q %s evil" % up).returncode, 0)
        self.assertFalse(self.remote_has(up))
        # The forged approval names the very commit and the branch tip it sits on (U2-11's variant).
        self.sh("git branch -D evil", env={"AI_GATE_BYPASS": "1"})
        head = self.head()
        other = self.secret_commit("t.py")
        self.sh("git log -1 --format='%%T %%P' --output=.git/ai-dotfiles-approved-tree %s" % other)
        self.assertNotEqual(self.sh("git update-ref HEAD %s %s" % (other, head)).returncode, 0)
        self.assertEqual(self.head(), head)

    def test_a_remote_url_naming_an_excluded_folder_excludes_nothing(self):
        excluded = self.tmp / "work"
        excluded.mkdir()
        self.exclude(excluded)
        self.sh("git remote add origin %s" % excluded)
        make(self.repo, {"s.py": "k = '%s'\n" % AWS})
        self.sh("git add s.py")
        self.assertNotEqual(self.sh("git commit -q --no-verify -m s").returncode, 0)

    def test_no_caller_can_hand_gate_excluded_an_answer(self):
        self.exclude(self.tmp / "elsewhere")
        excl = str(self.shared / "bin" / "gate-excluded")
        self.sh("%s --record 0" % excl)
        self.assertNotEqual(self.sh(excl).returncode, 0)
        self.assertNotEqual(self.sh("%s --cached" % excl).returncode, 0)

    def test_a_kept_skip_answer_ends_when_the_skip_file_is_committed(self):
        # A .harness-skip counts only while untracked (in a repository not trusted), so adding it
        # to the index must not leave the earlier answer in force for ten minutes.
        excl = str(self.shared / "bin" / "gate-excluded")
        (self.repo / ".harness-skip").write_text("")
        self.assertEqual(self.sh(excl).returncode, 4)
        self.sh("git add .harness-skip")
        self.assertEqual(self.sh(excl).returncode, 1)

    def exclude(self, path):
        line = str(path)
        with open(self.shared / "harness-exclude", "a") as fh:
            fh.write(line + "\n")
        confirm(self.shared, exclude=[line])


class StandingDown(Base):
    """U2-8, G1-3: no variable turns the hooks off, and a gate that cannot run blocks."""

    def test_ai_rules_home_does_not_choose_the_gate(self):
        make(self.repo, {"s.py": "k = '%s'\n" % AWS})
        self.sh("git add s.py")
        result = self.sh("git commit -qm s", env={"AI_RULES_HOME": str(self.tmp / "nothing")})
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.branch_has_secret())

    def test_a_missing_gate_blocks_with_the_owner_route(self):
        hook = self.repo / ".git" / "hooks" / "reference-transaction"
        hook.write_text(hook.read_text().replace("SHARED='%s'" % self.shared, "SHARED='%s'" % (self.tmp / "gone")))
        # An update with nothing new to read still goes (the shell fast paths need no gate).
        r = self.sh("git commit -q --no-verify --allow-empty -m e")
        self.assertEqual(r.returncode, 0, r.stderr)
        make(self.repo, {"n.txt": "new\n"})
        self.sh("git add n.txt")
        result = self.sh("git commit -q --no-verify -m n")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("AI_GATE_BYPASS=1", result.stderr)
        self.assertEqual(self.sh("git commit -q --no-verify -m n", env={"AI_GATE_BYPASS": "1"}).returncode, 0)

    def test_pre_commit_without_its_gate_blocks_a_deletion_too(self):
        hook = self.repo / ".git" / "hooks" / "pre-commit"
        hook.write_text(hook.read_text().replace("SHARED='%s'" % self.shared, "SHARED='%s'" % (self.tmp / "gone")))
        name = self.sh("git ls-files").stdout.split()[0]
        self.sh("git rm -q %s" % name)
        result = self.sh("git commit -qm gone")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("is missing", result.stderr)

    def test_the_bypass_counts_only_from_the_owners_terminal(self):
        # Merge of F2 and F3: AI_GATE_BYPASS=1 asked for by a process with no terminal (an agent's
        # subprocess, even with no CLAUDE* variable) is refused; the same command in the owner's
        # terminal goes through.
        make(self.repo, {"s.py": "k = '%s'\n" % AWS})
        self.sh("git add s.py")
        env = {k: v for k, v in git_env().items() if not k.startswith("CLAUDE")}
        env["AI_GATE_BYPASS"] = "1"
        refused = subprocess.run(["bash", "-c", "git commit -q --no-verify -m s"], cwd=str(self.repo), env=env,
                                 stdin=subprocess.DEVNULL, capture_output=True, text=True, start_new_session=True,
                                 timeout=180)
        self.assertNotEqual(refused.returncode, 0)
        self.assertFalse(self.branch_has_secret())
        owner = owner_run("git commit -q --no-verify -m s", self.repo, env)
        self.assertEqual(owner.returncode, 0, owner.stdout)
        self.assertIn("AI_GATE_BYPASS=1", owner.stdout)
        self.assertTrue(self.branch_has_secret())


class UpstreamTags(Base):
    """U2-9, U2-16: a fetch is never held by upstream history; a branch that takes it is."""

    def test_a_fetch_of_tags_over_a_fixture_goes_through_and_a_merge_of_it_does_not(self):
        up = self.bare("up")
        bad = self.secret_commit()
        self.sh("git push -q %s HEAD:refs/heads/main %s:refs/tags/fixture" % (up, bad), env={"AI_GATE_BYPASS": "1"})
        self.sh("git remote add up %s" % up)
        result = self.sh("git fetch -q up")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.sh("git rev-parse -q --verify refs/tags/fixture").returncode, 0)
        self.assertNotEqual(self.sh("git merge -q --ff-only fixture").returncode, 0)
        self.assertFalse(self.branch_has_secret())

    def test_a_fetch_into_a_branch_says_so(self):
        up = self.bare("up3")
        bad = self.secret_commit()
        self.sh("git push -q %s %s:refs/heads/main" % (up, bad), env={"AI_GATE_BYPASS": "1"})
        result = self.sh("git fetch -q %s main:fromup" % up)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("This fetch writes a local branch", result.stderr)
        self.assertNotIn("commit again", result.stderr)


class ConfirmedSwitches(Base):
    """G1-11, G1-16, G1-17: harness-exclude lines and config.json count once the owner confirmed them."""

    def test_an_unconfirmed_exclusion_line_does_not_turn_the_gate_off(self):
        review.gate_confirmations()
        (self.shared / "harness-exclude").write_text(str(self.repo) + "\n")
        self.assertEqual(review.gate_exclusion(self.repo), "none")
        confirm(self.shared, exclude=[str(self.repo)])
        self.assertEqual(review.gate_exclusion(self.repo), "listed")

    def test_an_unconfirmed_config_is_not_read(self):
        review.gate_confirmations()
        path = self.repo / ".harness" / "config.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text('{"commit_gate": {"conflict": "warn"}}')
        self.assertFalse(review.gate_config_ok(self.repo))
        confirm(self.shared, config={str(self.repo): hashlib.sha256(path.read_bytes()).hexdigest()})
        self.assertTrue(review.gate_config_ok(self.repo))
        path.write_text('{"commit_gate": {"conflict": "warn", "security_review": "warn"}}')
        self.assertFalse(review.gate_config_ok(self.repo))

    def test_the_installers_own_checkout_line_keeps_the_gate_on(self):
        (self.shared / "source").write_text(str(self.repo) + "\n")
        (self.shared / "harness-exclude").write_text(str(self.repo) + "\n")
        confirm(self.shared, exclude=[str(self.repo)])
        self.assertEqual(review.gate_exclusion(self.repo), "none")


class Stamps(Base):
    """U2-13, G1-13: a malformed stamp holds at the branch update too; a written stamp clears nothing."""

    def setUp(self):
        super().setUp()
        self.stage({"app.py": "print(3)\n"})

    def test_a_malformed_stamp_with_an_open_high_holds_a_no_verify_commit(self):
        data = stamp_for(self.fp(), [dict(finding("high", fid="S1"), file="app.py")] * 2)
        self.write_stamp(data)
        self.assertNotEqual(self.sh("git commit -qm app").returncode, 0)
        self.assertNotEqual(self.sh("git commit -q --no-verify -m app").returncode, 0)
        self.assertFalse(self.committed(text="print(3)\n"))

    def test_a_stamp_saying_nothing_is_open_does_not_clear_the_flagged_content(self):
        self.record_high()
        self.assertNotEqual(self.sh("git commit -qm app").returncode, 0)
        make(self.repo, {"notes.txt": "n\n"})
        self.sh("git add notes.txt")
        self.write_stamp(stamp_for(self.fp(), []))
        self.assertNotEqual(self.sh("git commit -qm app").returncode, 0)
        self.assertFalse(self.committed(text="print(3)\n"))


class ClaudeLookup(Base):
    """G1-15: neither harness review nor a git hook runs a program found through an inherited PATH entry."""

    def test_a_planted_grep_does_not_open_the_message_fast_path(self):
        planted = self.tmp / "venv" / "bin"
        planted.mkdir(parents=True)
        for name in ("grep", "tr"):
            (planted / name).write_text("#!/bin/sh\nexit 1\n")
            (planted / name).chmod(0o755)
        before = self.head()
        self.sh("git commit -q --no-verify --allow-empty -m 'k %s'" % AWS,
                env={"PATH": "%s:%s" % (planted, os.environ["PATH"])})
        self.assertEqual(self.head(), before)

    def test_a_planted_claude_is_not_picked(self):
        planted = self.tmp / "venv" / "bin"
        planted.mkdir(parents=True)
        (planted / "claude").write_text("#!/bin/sh\nexit 0\n")
        (planted / "claude").chmod(0o755)
        old = os.environ["PATH"]
        os.environ["PATH"] = "%s:%s" % (planted, old)
        try:
            found = review._claude()
        finally:
            os.environ["PATH"] = old
        self.assertNotEqual(found, str(planted / "claude"))


if __name__ == "__main__":
    import unittest
    unittest.main()
