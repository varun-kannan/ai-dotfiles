"""The pre-commit review gate: stamps, the git hook reader, the Claude Code hook and `harness review`."""
import copy
import hashlib
import json
import os
import subprocess
import sys
import textwrap

from helpers import ROOT, Sandbox, commit_all, git, git_init

from engine import review

HOOK = ROOT / "agents" / "claude-code" / "hooks" / "pre-commit-review.sh"
HARNESS = ROOT / "bin" / "harness"
# The line docs/pending/gate.md gives for hooks/git/pre-commit.
GIT_HOOK_LINE = (
    "python3 -I -c 'import sys; sys.path.insert(0, sys.argv[1]); from engine.review import stamp_verdict; "
    "b, m = stamp_verdict(sys.argv[2]); sys.stderr.write(\"\".join(\"pre-commit: %s\\n\" % x for x in m)); "
    "sys.exit(3 if b else 0)' \"${AI_RULES_HOME:-$HOME/.ai-rules}\" \"$PWD\"; [ $? -eq 3 ] && exit 1"
)


def finding(severity="high", status="open", fid="S1"):
    return {"id": fid, "severity": severity, "title": "shell injection", "file": "app.py", "line": 3,
            "status": status}


def stamp_for(fp, findings=(), qc_fail=0, qc_status="done", sec_status="done"):
    return {"version": 1, "fingerprint": fp, "created": "2026-01-31T14:05:00Z",
            "qc": {"status": qc_status, "report": ".harness/qc/2026-01-31-x.md" if qc_status == "done" else "",
                   "counts": {"pass": 3, "fail": qc_fail, "rare": 1}},
            "security": {"status": sec_status,
                         "report": ".harness/security/2026-01-31-staged.md" if sec_status == "done" else "",
                         "findings": list(findings)}}


class GateCase(Sandbox):
    def setUp(self):
        super().setUp()
        self.link_shared()
        self.repo = git_init(self.docs / "app", files={"app.py": "print(1)\n"})
        commit_all(self.repo)
        (self.repo / "app.py").write_text("print(2)\n", encoding="utf-8")
        git(self.repo, "add", "app.py")

    def fp(self):
        return review.fingerprint(self.repo)

    def write_stamp(self, data, fp=None):
        fp = fp or self.fp()
        path = review.stamp_path(self.repo, fp)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
        return path


class Fingerprint(GateCase):
    def test_fingerprint_is_the_sha256_of_the_cached_diff(self):
        raw = subprocess.run(["git", "-C", str(self.repo), "diff", "--cached", "--binary", "--no-color",
                              "--no-ext-diff"], capture_output=True, check=True).stdout
        self.assertEqual(self.fp(), hashlib.sha256(raw).hexdigest())

    def test_fingerprint_is_stable_and_ignores_unstaged_edits(self):
        first = self.fp()
        self.assertEqual(first, self.fp())
        (self.repo / "app.py").write_text("print(3)\n", encoding="utf-8")
        (self.repo / "new.txt").write_text("untracked\n", encoding="utf-8")
        self.assertEqual(first, self.fp(), "only what is staged counts")
        git(self.repo, "add", "app.py")
        self.assertNotEqual(first, self.fp())

    def test_nothing_staged_is_the_empty_fingerprint_and_says_nothing(self):
        git(self.repo, "reset", "-q")
        self.assertEqual(self.fp(), review.EMPTY)
        self.assertEqual(review.stamp_verdict(self.repo), (False, []))

    def test_fingerprint_follows_the_index_git_names(self):
        index = self.tmp / "other-index"
        env = dict(os.environ, GIT_INDEX_FILE=str(index))
        subprocess.run(["git", "-C", str(self.repo), "read-tree", "HEAD"], env=env, check=True)
        os.environ["GIT_INDEX_FILE"] = str(index)
        self.assertEqual(review.fingerprint(self.repo), review.EMPTY)


class Stamps(GateCase):
    def test_missing_stamp_warns_and_never_blocks(self):
        block, messages = review.stamp_verdict(self.repo)
        self.assertFalse(block)
        self.assertIn("security and QC review not run for these changes", messages[0])

    def test_stamp_for_other_changes_is_stale_and_warns(self):
        self.write_stamp(stamp_for(self.fp(), [finding("critical")]))
        (self.repo / "app.py").write_text("print(4)\n", encoding="utf-8")
        git(self.repo, "add", "app.py")
        block, messages = review.stamp_verdict(self.repo)
        self.assertFalse(block, "a critical finding in an old review does not block new changes")
        self.assertIn("other changes", messages[0])

    def test_stamp_naming_other_changes_inside_is_stale(self):
        self.write_stamp(stamp_for("a" * 64, [finding("critical")]))
        self.assertEqual(review.load_stamp(self.repo, self.fp()), ("stale", None))
        self.assertFalse(review.stamp_verdict(self.repo)[0])

    def test_malformed_stamps_are_rejected_and_never_block(self):
        fp = self.fp()
        good = stamp_for(fp, [finding("critical")])
        broken = ["{not json", "[]", json.dumps(dict(good, version=True)), json.dumps(dict(good, version=2))]
        for mutate in (
            lambda d: d.pop("qc"),
            lambda d: d.pop("created"),
            lambda d: d.update(created="31/01/2026"),
            lambda d: d.update(created="2026-13-45T99:00:00Z"),
            lambda d: d["qc"].update(status="finished"),
            lambda d: d["qc"]["counts"].update(fail="2"),
            lambda d: d["qc"]["counts"].pop("rare"),
            lambda d: d["qc"].update(report="/etc/passwd"),
            lambda d: d["security"].update(report="../outside.md"),
            lambda d: d["security"].update(report=""),
            lambda d: d["security"].update(findings={}),
            lambda d: d["security"]["findings"][0].update(severity="severe"),
            lambda d: d["security"]["findings"][0].update(line="3"),
            lambda d: d["security"]["findings"][0].update(status="ignored"),
            lambda d: d["security"]["findings"][0].pop("title"),
            lambda d: d.update(fingerprint="not-hex"),
        ):
            data = copy.deepcopy(good)
            mutate(data)
            broken.append(json.dumps(data))
        for text in broken:
            with self.subTest(text=text[:80]):
                self.write_stamp(text, fp)
                state, problems = review.load_stamp(self.repo, fp)
                self.assertEqual(state, "malformed")
                self.assertTrue(problems)
                block, messages = review.stamp_verdict(self.repo)
                self.assertFalse(block)
                self.assertIn("malformed", messages[0])

    def test_a_valid_stamp_passes_validation(self):
        fp = self.fp()
        self.assertEqual(review.validate(stamp_for(fp, [finding()]), fp), [])
        skipped = stamp_for(fp, qc_status="skipped", sec_status="skipped")
        self.assertEqual(review.validate(skipped, fp), [])
        whole_file = stamp_for(fp, [dict(finding(), line=0)])
        self.assertEqual(review.validate(whole_file, fp), [], "line 0 is a finding about a whole file")

    def test_blocks_only_on_open_critical_or_high(self):
        cases = [
            ([finding("critical")], True),
            ([finding("high")], True),
            ([finding("medium"), finding("low", fid="S2"), finding("info", fid="S3")], False),
            ([finding("high", "fixed")], False),
            ([finding("critical", "accepted")], False),
            ([finding("critical", "accepted"), finding("high", fid="S2")], True),
            ([], False),
        ]
        for findings, blocked in cases:
            with self.subTest(findings=[(f["severity"], f["status"]) for f in findings]):
                self.write_stamp(stamp_for(self.fp(), findings))
                block, messages = review.stamp_verdict(self.repo)
                self.assertEqual(block, blocked)
                if blocked:
                    self.assertTrue(any("S" in m and "app.py:3" in m for m in messages))

    def test_lower_findings_skipped_reviews_and_qc_failures_warn(self):
        self.write_stamp(stamp_for(self.fp(), [finding("medium")], qc_fail=2, sec_status="skipped"))
        block, messages = review.stamp_verdict(self.repo)
        self.assertFalse(block)
        text = "\n".join(messages)
        self.assertIn("lower-severity", text)
        self.assertIn("security review was skipped", text)
        self.assertIn("2 fail and error cases", text)

    def test_excluded_repo_has_no_verdict(self):
        self.write_stamp(stamp_for(self.fp(), [finding("critical")]))
        (self.shared / "harness-exclude").write_text(str(self.repo) + "\n", encoding="utf-8")
        self.assertEqual(review.stamp_verdict(self.repo), (False, []))

    def test_errors_in_the_check_are_a_warning_not_a_block(self):
        original = review.load_stamp
        review.load_stamp = lambda root, fp: 1 / 0
        try:
            block, messages = review.stamp_verdict(self.repo)
        finally:
            review.load_stamp = original
        self.assertFalse(block)
        self.assertIn("not checked", messages[0])


class GitHookLine(GateCase):
    """The one line docs/pending/gate.md adds to hooks/git/pre-commit, run as git runs it."""

    def install_hook(self):
        hooks = self.tmp / "hooks"
        hooks.mkdir()
        script = hooks / "pre-commit"
        script.write_text("#!/bin/bash\nset -uo pipefail\n" + GIT_HOOK_LINE + "\nexit 0\n", encoding="utf-8")
        script.chmod(0o755)
        git(self.repo, "config", "core.hooksPath", str(hooks))

    def commit(self, *args):
        return git(self.repo, "-c", "user.name=x", "-c", "user.email=x@y", "commit", "-q", "-m", "m", *args,
                   check=False)

    def test_commit_blocked_only_by_open_high_finding(self):
        self.install_hook()
        self.write_stamp(stamp_for(self.fp(), [finding("high")]))
        r = self.commit()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("pre-commit: 1 open critical or high security finding", r.stderr)
        self.write_stamp(stamp_for(self.fp(), [finding("high", "accepted")]))
        self.assertEqual(self.commit().returncode, 0)

    def test_missing_stamp_warns_and_commits(self):
        self.install_hook()
        r = self.commit()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("security and QC review not run", r.stderr)

    def test_commit_a_is_judged_on_the_index_git_builds(self):
        self.install_hook()
        git(self.repo, "reset", "-q")
        fp = review.commit_fingerprint(self.repo, self.repo, {"all": True, "paths": []})
        self.assertNotEqual(fp, review.EMPTY)
        self.write_stamp(stamp_for(fp, [finding("critical")]), fp)
        r = self.commit("-a")
        self.assertNotEqual(r.returncode, 0, "git hands the hook the index with -a applied")

    def test_missing_engine_lets_the_commit_through(self):
        self.install_hook()
        os.environ["AI_RULES_HOME"] = str(self.tmp / "nowhere")
        self.assertEqual(self.commit().returncode, 0)


class CommandParsing(GateCase):
    def commits(self, command, cwd="/w"):
        return review.find_commits(command, cwd)

    def test_finds_git_commit_in_its_many_forms(self):
        for command in [
            "git commit -m 'x'",
            "git commit",
            "git commit -am wip",
            "git commit --all -m wip",
            "FOO=1 BAR='a b' git commit -m x",
            "env FOO=1 git commit -m x",
            "env -u HOME git commit -m x",
            "nohup git commit -m x",
            "git status; git commit -m x",
            "git status\ngit commit -m x",
            "true && git commit -m x || echo failed",
            "(git commit -m x)",
            "git commit -m x 2>&1 | tee log",
            "git -c user.name=x commit -m y",
            "git --no-pager commit -m y",
            "/usr/bin/git commit -m y",
            "bash -c 'git commit -m x'",
            "git commit -m \"line one\nline two\"",
            "git commit --amend --no-edit",
            "if git commit -m x; then echo ok; fi",
        ]:
            with self.subTest(command=command):
                self.assertEqual(len(self.commits(command)), 1)

    def test_ignores_what_is_not_a_commit(self):
        for command in [
            "git commit-tree HEAD^{tree} -m x",
            "echo git commit",
            "echo 'git commit -m x'",
            "printf '%s' \"git commit\"",
            "git log --grep 'git commit'",
            "grep -rn 'git commit' .",
            "git status",
            "gitk commit",
            "git commit -m 'unbalanced",
            "",
        ]:
            with self.subTest(command=command):
                self.assertEqual(self.commits(command), [])

    def test_options_and_paths(self):
        opts = self.commits("git commit -am 'fix it'")[0]["options"]
        self.assertTrue(opts["all"])
        self.assertEqual(opts["paths"], [])
        opts = self.commits("git commit -m x --author 'A <a@b>' -- a.py b.py")[0]["options"]
        self.assertEqual(opts["paths"], ["a.py", "b.py"])
        self.assertFalse(opts["all"])
        self.assertEqual(self.commits("git commit -mfix a.py")[0]["options"]["paths"], ["a.py"])
        self.assertFalse(self.commits("git commit -i a.py -m x")[0]["options"]["only"])
        self.assertTrue(self.commits("git commit --dry-run")[0]["options"]["dry_run"])
        self.assertEqual(self.commits("git commit -m x 2>&1")[0]["options"]["paths"], [])
        self.assertEqual(self.commits("git commit -F msg.txt -S")[0]["options"]["paths"], [])

    def test_folder_follows_cd_and_dash_c(self):
        self.assertEqual(self.commits("cd sub && git commit -m x")[0]["folder"], "/w/sub")
        self.assertEqual(self.commits("git -C /elsewhere commit -m x")[0]["folder"], "/elsewhere")
        self.assertEqual(self.commits("git -C rel commit")[0]["folder"], "/w/rel")

    def test_staging_before_the_commit_is_recorded(self):
        c = self.commits("git add a.py && git stage -A && git commit -m x")[0]
        self.assertEqual(c["adds"], [("/w", ["a.py"]), ("/w", ["-A"])])
        c = self.commits("git rm old.py && git commit -m x")[0]
        self.assertEqual(c["other"], [("/w", "rm")])
        self.assertEqual(self.commits("git checkout -b topic && git commit -m x")[0]["other"], [])


class ClaudeHook(GateCase):
    def run_hook(self, command, cwd=None, raw=None, env=None):
        payload = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(cwd or self.repo)}
        e = dict(os.environ)
        e.update(env or {})
        return subprocess.run([str(HOOK)], input=raw if raw is not None else json.dumps(payload),
                              capture_output=True, text=True, env=e, timeout=60, cwd=str(self.tmp))

    def test_commit_without_a_stamp_warns_and_runs(self):
        r = self.run_hook("git commit -m x")
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        self.assertIn("/precommit", json.loads(r.stdout)["systemMessage"])
        self.write_stamp(stamp_for(self.fp()))
        r = self.run_hook("git commit -m x")
        self.assertEqual((r.returncode, r.stderr, r.stdout), (0, "", ""))

    def test_open_high_findings_are_listed_and_hold_the_commit(self):
        self.write_stamp(stamp_for(self.fp(), [finding("high", fid="S7")]))
        r = self.run_hook("git add app.py && git commit -m x")
        self.assertEqual(r.returncode, 2)
        self.assertIn("S7", r.stderr)
        self.assertIn("app.py:3", r.stderr)

    def test_fixed_and_accepted_findings_do_not_hold_the_commit(self):
        self.write_stamp(stamp_for(self.fp(), [finding("critical", "accepted"), finding("high", "fixed", "S2"),
                                               finding("medium", fid="S3")]))
        self.assertEqual(self.run_hook("git commit -m x").returncode, 0)

    def test_malformed_stamp_does_not_count(self):
        data = stamp_for(self.fp())
        data["security"]["findings"] = [dict(finding(), severity="urgent")]
        self.write_stamp(data)
        r = self.run_hook("git commit -m x")
        self.assertEqual(r.returncode, 0)
        self.assertIn("malformed", json.loads(r.stdout)["systemMessage"])

    def test_changes_staged_in_the_same_command_warn_unless_findings_are_open(self):
        self.write_stamp(stamp_for(self.fp()))
        (self.repo / "extra.py").write_text("x = 1\n", encoding="utf-8")
        r = self.run_hook("git add extra.py && git commit -m x")
        self.assertEqual(r.returncode, 0, "the stamp covers the index before extra.py was added")
        self.assertIn("not staged yet", json.loads(r.stdout)["systemMessage"])
        (self.repo / "app.py").write_text("print(5)\n", encoding="utf-8")
        self.assertEqual(self.run_hook("git commit -am x").returncode, 0)
        r = self.run_hook("git rm -q --cached app.py && git commit -m x")
        self.assertEqual(r.returncode, 0)
        self.assertIn("git rm", json.loads(r.stdout)["systemMessage"])
        # Open high findings on the staged changes cannot be slipped past by staging more or by git rm first.
        self.write_stamp(stamp_for(self.fp(), [finding("high", fid="S9")]))
        for command in ("git add extra.py && git commit -m x", "git commit -am x",
                        "git rm -q --cached app.py && git commit -m x"):
            with self.subTest(command=command):
                r = self.run_hook(command)
                self.assertEqual(r.returncode, 2)
                self.assertIn("S9", r.stderr)

    def test_not_a_commit_and_dry_runs_pass(self):
        for command in ("git status", "git commit-tree HEAD^{tree} -m x", "echo git commit",
                        "git commit --dry-run", "ls"):
            with self.subTest(command=command):
                self.assertEqual(self.run_hook(command).returncode, 0)

    def test_nothing_staged_passes(self):
        git(self.repo, "reset", "-q")
        self.assertEqual(self.run_hook("git commit --amend -m 'new message'").returncode, 0)

    def test_never_fires_in_excluded_repos(self):
        (self.shared / "harness-exclude").write_text(str(self.repo) + "\n", encoding="utf-8")
        self.assertEqual(self.run_hook("git commit -m x").returncode, 0)
        (self.shared / "harness-exclude").write_text("", encoding="utf-8")
        (self.repo / ".harness-skip").write_text("", encoding="utf-8")
        self.assertEqual(self.run_hook("git commit -m x").returncode, 0)
        (self.repo / ".harness-skip").unlink()
        r = self.run_hook("git commit -m x", env={"AI_HARNESS_OFF": "1"})
        self.assertEqual((r.returncode, r.stdout), (0, ""))
        self.assertIn("systemMessage", self.run_hook("git commit -m x").stdout)

    def test_fails_open_and_logs_on_its_own_errors(self):
        log = self.shared / "logs" / "pre-commit-review.log"
        self.assertEqual(self.run_hook("", raw="not json").returncode, 0)
        r = self.run_hook("", raw=json.dumps({"tool_name": "Bash", "tool_input": ["git commit -m x"]}))
        self.assertEqual(r.returncode, 0)
        self.assertIn('"event": "error"', log.read_text(encoding="utf-8"))

    def test_fails_open_when_the_engine_is_broken_or_missing(self):
        broken = self.tmp / "broken-shared"
        (broken / "engine").mkdir(parents=True)
        (broken / "engine" / "__init__.py").write_text("", encoding="utf-8")
        (broken / "engine" / "review.py").write_text("this is not python(\n", encoding="utf-8")
        r = self.run_hook("git commit -m x", env={"AI_RULES_HOME": str(broken)})
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        self.assertIn("import-error", (broken / "logs" / "pre-commit-review.log").read_text(encoding="utf-8"))
        r = self.run_hook("git commit -m x", env={"AI_RULES_HOME": str(self.tmp / "empty")})
        self.assertEqual(r.returncode, 0)


FAKE_CLAUDE = textwrap.dedent("""\
    #!{python}
    import json, os, re, sys
    if sys.argv[1:] == ["--help"]:
        print(os.environ.get("FAKE_HELP", "-p, --print  --permission-prompts <target>  --allowedTools <tools...>"))
        sys.exit(0)
    with open(os.environ["FAKE_LOG"], "w") as fh:
        json.dump({{"argv": sys.argv[1:], "cwd": os.getcwd()}}, fh)
    fp = re.search(r"fingerprint: ([0-9a-f]{{64}})", sys.argv[2]).group(1)
    mode = os.environ.get("FAKE_MODE", "good")
    if mode != "none":
        os.makedirs(".harness/reviews", exist_ok=True)
        stamp = json.loads(os.environ["FAKE_STAMP"].replace("FP", fp))
        with open(".harness/reviews/%s.json" % fp, "w") as fh:
            fh.write(json.dumps(stamp) if mode != "garbage" else "{{oops")
    if mode == "restage":
        with open("app.py", "w") as fh:
            fh.write("changed under the review\\n")
        os.system("git add app.py")
    print("review summary")
    """)


class HarnessReview(GateCase):
    def setUp(self):
        super().setUp()
        self.bin = self.tmp / "fakebin"
        self.bin.mkdir()
        claude = self.bin / "claude"
        claude.write_text(FAKE_CLAUDE.format(python=sys.executable), encoding="utf-8")
        claude.chmod(0o755)
        self.log = self.tmp / "claude-call.json"

    def harness(self, *args, path=None, **env):
        e = dict(os.environ, PATH=path or "%s:/usr/bin:/bin" % self.bin, FAKE_LOG=str(self.log),
                 FAKE_STAMP=json.dumps(stamp_for("FP")))
        e.update(env)
        return subprocess.run([sys.executable, str(HARNESS), "review", *map(str, args)], capture_output=True,
                              text=True, env=e, timeout=120)

    def test_runs_the_reviews_headless_and_checks_the_stamp(self):
        r = self.harness(self.repo)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        call = json.loads(self.log.read_text(encoding="utf-8"))
        argv = call["argv"]
        self.assertEqual(argv[0], "-p")
        self.assertIn(self.fp(), argv[1])
        self.assertIn("qc-analyst", argv[1])
        self.assertIn("security-reviewer", argv[1])
        self.assertEqual(argv[argv.index("--permission-prompts") + 1], "none")
        self.assertIn("Write(.harness/**)", argv[argv.index("--allowedTools") + 1])
        self.assertEqual(os.path.realpath(call["cwd"]), os.path.realpath(self.repo))
        self.assertIn("verdict     ok", r.stdout)

    def test_blocking_stamp_exits_1(self):
        r = self.harness(self.repo, FAKE_STAMP=json.dumps(stamp_for("FP", [finding("critical")])))
        self.assertEqual(r.returncode, 1)
        self.assertIn("verdict     blocked", r.stdout)

    def test_malformed_stamp_is_moved_aside(self):
        r = self.harness(self.repo, FAKE_MODE="garbage")
        self.assertEqual(r.returncode, 1)
        self.assertIn("malformed", r.stdout)
        path = review.stamp_path(self.repo, self.fp())
        self.assertFalse(path.exists())
        self.assertTrue(path.with_name(path.name + ".rejected").exists())

    def test_no_stamp_or_moved_changes_fail(self):
        r = self.harness(self.repo, FAKE_MODE="none")
        self.assertEqual(r.returncode, 1)
        self.assertIn("wrote no stamp", r.stdout)
        r = self.harness(self.repo, FAKE_MODE="restage")
        self.assertEqual(r.returncode, 1)
        self.assertIn("changed during the review", r.stdout)

    def test_status_reads_without_running(self):
        r = self.harness("--status", self.repo)
        self.assertEqual(r.returncode, 0)
        self.assertIn("security and QC review not run", r.stdout)
        self.assertIn(self.fp(), r.stdout)
        self.write_stamp(stamp_for(self.fp(), [finding("high")]))
        r = self.harness("--status", self.repo)
        self.assertEqual(r.returncode, 1)
        self.assertIn("[high] S1", r.stdout)
        self.assertFalse(self.log.exists(), "--status never starts claude")

    def test_excluded_repo_is_a_no_op(self):
        (self.shared / "harness-exclude").write_text(str(self.repo) + "\n", encoding="utf-8")
        r = self.harness(self.repo)
        self.assertEqual(r.returncode, 0)
        self.assertIn("excluded", r.stdout)
        self.assertFalse(self.log.exists())

    def test_nothing_staged_is_a_no_op(self):
        git(self.repo, "reset", "-q")
        r = self.harness(self.repo)
        self.assertEqual(r.returncode, 0)
        self.assertIn("nothing is staged", r.stdout)
        self.assertFalse(self.log.exists())

    def test_missing_claude_or_flags_exit_2(self):
        r = self.harness(self.repo, path="/usr/bin:/bin")
        self.assertEqual(r.returncode, 2)
        self.assertIn("claude command was not found", r.stdout)
        r = self.harness(self.repo, FAKE_HELP="-p, --print only")
        self.assertEqual(r.returncode, 2)
        self.assertIn("--permission-prompts", r.stdout)
        self.assertFalse(self.log.exists())

    def test_not_a_repo_and_bad_options(self):
        plain = self.docs / "plain"
        plain.mkdir()
        self.assertEqual(self.harness(plain).returncode, 3)
        self.assertEqual(self.harness("--all", self.repo).returncode, 3)
