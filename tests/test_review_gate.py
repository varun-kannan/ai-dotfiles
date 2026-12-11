"""The pre-commit review gate: stamps, the git hook reader, the Claude Code hook and `harness review`."""
import copy
import hashlib
import json
import os
import shutil
import subprocess
import sys
import textwrap
import time
from unittest import mock

from helpers import ROOT, Sandbox, commit_all, git, git_init

from engine import generate, review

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


def _lists_open_critical(text):
    try:
        data = json.loads(text)
    except ValueError:
        return False
    findings = data.get("security", {}).get("findings") if isinstance(data, dict) else None
    return isinstance(findings, list) and any(
        f.get("severity") in ("critical", "high") and f.get("status") == "open" for f in findings)


class Fingerprint(GateCase):
    def test_fingerprint_is_the_sha256_of_the_cached_diff(self):
        raw = subprocess.run(["git", "-C", str(self.repo), "diff", "--cached", "--binary", "--no-color",
                              "--no-ext-diff", "--no-textconv"], capture_output=True, check=True).stdout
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
        self.write_stamp(stamp_for(self.fp(), [dict(finding("critical"), file="gone.py")]))
        (self.repo / "app.py").write_text("print(4)\n", encoding="utf-8")
        git(self.repo, "add", "app.py")
        block, messages = review.stamp_verdict(self.repo)
        self.assertFalse(block, "a critical finding in an old review on a file not staged now does not block")
        self.assertIn("other changes", messages[0])

    def test_stamp_naming_other_changes_inside_is_stale(self):
        self.write_stamp(stamp_for("a" * 64, [finding("critical")]))
        self.assertEqual(review.load_stamp(self.repo, self.fp()), ("stale", None))
        self.assertFalse(review.stamp_verdict(self.repo)[0])

    def test_malformed_stamps_are_rejected_and_block_only_on_open_critical_or_high(self):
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
                # U2-13: a malformed stamp's open critical or high findings now reach the ledger, so
                # each case starts from an empty ledger, as the cases above do.
                ledger = review.ledger_path(self.repo)
                for path in (ledger, review.mirror_path(ledger), review._existed_path()):
                    if path.exists():
                        path.unlink()
                self.write_stamp(text, fp)
                state, problems = review.load_stamp(self.repo, fp)
                self.assertEqual(state, "malformed")
                self.assertTrue(problems)
                block, messages = review.stamp_verdict(self.repo)
                # Round 3 (J4-4): a stamp the format rejects still blocks on the open critical or
                # high findings it lists; one that lists none only warns.
                self.assertEqual(block, _lists_open_critical(text))
                self.assertIn("does not match the format" if block else "malformed", messages[0])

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
                # Each case is a review of its own: the ledger keeps what an earlier case left open.
                # Round 2: the ledger has a copy under ~/.ai-rules, and deleting one alone is tampering.
                ledger = review.ledger_path(self.repo)
                # Round 3: losing both copies is noticed through the existence record, so it goes too.
                for path in (ledger, review.mirror_path(ledger), review._existed_path()):
                    if path.exists():
                        path.unlink()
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
        self.assertNotEqual(self.commit().returncode, 0, "the ledger keeps it open whatever the stamp says now")
        with mock.patch.object(review, "owner_terminal", return_value=(True, "")):          # accept() is the owner's, in a terminal
            self.assertEqual(len(review.accept(self.repo, ["S1"])), 1)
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

    def test_commit_a_after_a_bank_append_still_blocks(self):
        bank = self.repo / ".harness" / "memory" / "bank" / "13-errors.md"
        bank.parent.mkdir(parents=True)
        bank.write_text("# Errors\n", encoding="utf-8")
        git(self.repo, "add", str(bank))
        git(self.repo, "-c", "user.name=x", "-c", "user.email=x@y", "commit", "-q", "-m", "bank", "--", str(bank))
        self.install_hook()
        self.write_stamp(stamp_for(self.fp(), [finding("high", fid="S11")]))
        with open(bank, "a", encoding="utf-8") as fh:
            fh.write("- a new pitfall\n")
        r = self.commit("-a")
        self.assertNotEqual(r.returncode, 0, r.stderr)
        self.assertIn("S11", r.stderr)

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

    def test_malformed_pretooluse_input_blocks_and_logs(self):
        log = self.shared / "logs" / "pre-commit-review.log"
        self.assertEqual(self.run_hook("", raw="not json").returncode, 2)
        r = self.run_hook("", raw=json.dumps({"tool_name": "Bash", "tool_input": ["git commit -m x"]}))
        self.assertEqual(r.returncode, 2)
        self.assertIn('"event": "error"', log.read_text(encoding="utf-8"))

    def test_a_broken_engine_fails_open_and_a_missing_one_holds(self):
        broken = self.tmp / "broken-shared"
        (broken / "engine").mkdir(parents=True)
        (broken / "engine" / "__init__.py").write_text("", encoding="utf-8")
        (broken / "engine" / "review.py").write_text("this is not python(\n", encoding="utf-8")
        r = self.run_hook("git commit -m x", env={"AI_RULES_HOME": str(broken)})
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        self.assertIn("import-error", (broken / "logs" / "pre-commit-review.log").read_text(encoding="utf-8"))
        # A missing engine holds (A2-3): pointing AI_RULES_HOME at an empty folder gains nothing.
        r = self.run_hook("git commit -m x", env={"AI_RULES_HOME": str(self.tmp / "empty")})
        self.assertEqual(r.returncode, 2)


FAKE_CLAUDE = textwrap.dedent("""\
    #!{python}
    import json, os, re, sys
    if sys.argv[1:] == ["--help"]:
        print(os.environ.get("FAKE_HELP", "-p, --print  --permission-prompts <target>  --allowedTools <tools...>  "
                             "--disallowedTools <tools...>  --setting-sources <sources>  --strict-mcp-config  "
                             "--agents <json>"))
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


class ReviewCLICase(GateCase):
    def setUp(self):
        super().setUp()
        self.bin = self.tmp / "fakebin"
        self.bin.mkdir()
        claude = self.bin / "claude"
        claude.write_text(FAKE_CLAUDE.format(python=sys.executable), encoding="utf-8")
        claude.chmod(0o755)
        self.log = self.tmp / "claude-call.json"
        # harness review runs only in a repository you trust, with a real .harness folder, and
        # hands Claude the agent definitions from the install.
        generate.trust(self.repo)
        (self.repo / ".harness").mkdir()
        os.symlink(ROOT / "agents", self.shared / "agents")

    def harness(self, *args, path=None, **env):
        # claude is looked up where the installer recorded it, not on PATH (G1-15): the record
        # names the first PATH folder here, so the fake (or, with /usr/bin, none) is found.
        (self.shared / "data").mkdir(exist_ok=True)
        (self.shared / "data" / "claude-path").write_text((path or str(self.bin)).split(":")[0] + "\n")
        e = dict(os.environ, PATH=path or "%s:/usr/bin:/bin" % self.bin, FAKE_LOG=str(self.log),
                 FAKE_STAMP=json.dumps(stamp_for("FP")))
        e.update(env)
        return subprocess.run([sys.executable, str(HARNESS), "review", *map(str, args)], capture_output=True,
                              text=True, env=e, timeout=120)


class HarnessReview(ReviewCLICase):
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
        self.assertIn("Edit(.harness/**)", argv[argv.index("--allowedTools") + 1].split(","))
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


def definition(name):
    """(frontmatter dict, body) of an agent definition in the repo."""
    text = (ROOT / "agents" / "definitions" / (name + ".md")).read_text(encoding="utf-8")
    _, head, body = text.split("---\n", 2)
    meta = dict(line.split(": ", 1) for line in head.strip().splitlines())
    return meta, body.strip()


class HarnessReviewIsolation(ReviewCLICase):
    """harness review starts Claude headless in the repo, where the workspace trust dialog never shows."""

    def call(self):
        return json.loads(self.log.read_text(encoding="utf-8"))["argv"]

    def test_a_repo_you_have_not_trusted_is_refused(self):
        (self.shared / "trusted").write_text("", encoding="utf-8")
        r = self.harness(self.repo)
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertIn("harness trust", r.stdout)
        self.assertFalse(self.log.exists())

    def test_harness_and_reviews_must_be_real_folders(self):
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        shutil.rmtree(self.repo / ".harness")
        os.symlink(elsewhere, self.repo / ".harness")
        r = self.harness(self.repo)
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertIn(".harness", r.stdout)
        os.unlink(self.repo / ".harness")
        (self.repo / ".harness").mkdir()
        os.symlink(elsewhere, self.repo / ".harness" / "reviews")
        r = self.harness(self.repo)
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertIn(".harness/reviews", r.stdout)
        self.assertFalse(self.log.exists())
        self.assertEqual(os.listdir(elsewhere), [])

    def test_repo_settings_mcp_servers_and_agents_are_kept_out(self):
        r = self.harness(self.repo)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        argv = self.call()
        self.assertEqual(argv[argv.index("--setting-sources") + 1], "user")
        self.assertIn("--strict-mcp-config", argv)
        agents = json.loads(argv[argv.index("--agents") + 1])
        self.assertEqual(set(agents), {"qc-analyst", "security-reviewer"})
        for name, spec in agents.items():
            meta, body = definition(name)
            self.assertEqual(spec["prompt"].strip(), body)
            self.assertEqual(spec["description"], meta["description"])
            self.assertEqual(spec["model"], meta["model"])
            self.assertNotIn("Bash", spec["tools"])
            self.assertIn("Write", spec["tools"])

    def test_the_allow_list_reads_only_the_repo_and_writes_only_harness(self):
        self.assertEqual(self.harness(self.repo).returncode, 0)
        argv = self.call()
        self.assertEqual(argv[argv.index("--disallowedTools") + 1], "Bash")
        allowed = argv[argv.index("--allowedTools") + 1].split(",")
        self.assertFalse([t for t in allowed if t.startswith("Bash")], allowed)
        self.assertNotIn("Read", allowed, "a bare Read reaches files outside the repo")
        self.assertIn("Read(./**)", allowed)
        self.assertIn("Edit(.harness/**)", allowed)
        self.assertNotIn("Write(.harness/**)", allowed, "Claude Code matches writes against Edit rules only")
        self.assertEqual(argv[-2:], ["--allowedTools", ",".join(allowed)], "the variadic list goes last")

    def test_the_staged_diff_is_written_for_the_agents(self):
        fp = self.fp()
        self.assertEqual(self.harness(self.repo).returncode, 0)
        diff = self.repo / ".harness" / "reviews" / (fp + ".diff")
        self.assertEqual(hashlib.sha256(diff.read_bytes()).hexdigest(), fp)
        self.assertIn(".harness/reviews/%s.diff" % fp, self.call()[1])

    def test_missing_agent_definitions_exit_2(self):
        os.unlink(self.shared / "agents")
        r = self.harness(self.repo)
        self.assertEqual(r.returncode, 2)
        self.assertIn("run install.sh to update the agents", r.stdout)
        self.assertFalse(self.log.exists())

    def test_a_claude_without_the_isolation_flags_exit_2(self):
        for flag in ("--setting-sources", "--strict-mcp-config", "--agents", "--disallowedTools"):
            with self.subTest(flag=flag):
                full = "-p, --print  --permission-prompts x  --allowedTools x  --disallowedTools x  " \
                       "--setting-sources x  --strict-mcp-config  --agents x"
                r = self.harness(self.repo, FAKE_HELP=full.replace(flag, "--other"))
                self.assertEqual(r.returncode, 2)
                self.assertIn(flag, r.stdout)
        self.assertFalse(self.log.exists())


class NewestStamp(GateCase):
    """Without a stamp for exactly the staged changes, the newest review still holds back files it found open problems in."""

    def restage(self, text="print(22)\n"):
        (self.repo / "app.py").write_text(text, encoding="utf-8")
        git(self.repo, "add", "app.py")

    def test_changing_the_staged_diff_does_not_lift_a_block(self):
        self.write_stamp(stamp_for(self.fp(), [finding("high", fid="S7")]))
        self.restage()
        block, messages = review.stamp_verdict(self.repo)
        self.assertTrue(block)
        text = "\n".join(messages)
        self.assertIn("S7", text)
        self.assertIn("review the new changes with /precommit", text)

    def test_only_while_the_file_is_still_staged(self):
        self.write_stamp(stamp_for(self.fp(), [finding("high")]))
        git(self.repo, "reset", "-q")
        (self.repo / "other.py").write_text("x = 1\n", encoding="utf-8")
        git(self.repo, "add", "other.py")
        block, messages = review.stamp_verdict(self.repo)
        self.assertFalse(block)
        self.assertIn("other changes", messages[0])

    def test_a_newer_clean_review_lifts_it(self):
        self.write_stamp(stamp_for(self.fp(), [finding("critical")]))
        self.restage()
        later = stamp_for(self.fp())
        later["created"] = "2026-02-01T09:00:00Z"
        self.write_stamp(later)
        # The engine learns which files a review covered when it sees the stamp for the staged
        # changes (harness review --status, either hook).
        self.assertFalse(review.stamp_verdict(self.repo)[0])
        self.restage("print(23)\n")
        self.assertFalse(review.stamp_verdict(self.repo)[0])

    def test_a_stamp_dated_in_the_future_is_not_the_newest(self):
        self.write_stamp(stamp_for(self.fp(), [finding("high")]))
        fake = stamp_for("b" * 64)
        fake["created"] = "2999-01-01T00:00:00Z"
        self.write_stamp(fake, "b" * 64)
        self.restage()
        self.assertTrue(review.stamp_verdict(self.repo)[0])

    def test_a_fingerprint_that_cannot_be_read_blocks_when_findings_are_open(self):
        self.write_stamp(stamp_for(self.fp(), [finding("high", fid="S8")]))
        original = review.fingerprint
        review.fingerprint = lambda *a, **k: None
        try:
            block, messages = review.stamp_verdict(self.repo)
            commit = review.find_commits("git commit -m x", str(self.repo))[0]
            held = review.check_commit(commit)
        finally:
            review.fingerprint = original
        self.assertTrue(block)
        self.assertIn("S8", "\n".join(messages))
        self.assertTrue(held and held[0], held)

    def test_the_commit_hook_hashes_the_staged_diff_once(self):
        calls = []
        original = review.fingerprint
        review.fingerprint = lambda *a, **k: calls.append(1) or original(*a, **k)
        try:
            review.check_commit(review.find_commits("git commit -m x", str(self.repo))[0])
        finally:
            review.fingerprint = original
        self.assertEqual(len(calls), 1)


class Pruning(GateCase):
    def put(self, name, text, days):
        path = self.repo / ".harness" / "reviews" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        then = time.time() - days * 86400
        os.utime(path, (then, then))
        return path

    def test_old_stamps_diffs_and_rejects_go_but_the_newest_stays(self):
        old_clean = stamp_for("a" * 64)
        old_clean["created"] = "2026-01-01T00:00:00Z"
        a = self.put("a" * 64 + ".json", json.dumps(old_clean), 40)
        a_diff = self.put("a" * 64 + ".diff", "diff\n", 40)
        rejected = self.put("c" * 64 + ".json.rejected", "{", 40)
        newest = stamp_for("d" * 64, [finding("high")])
        newest["created"] = "2026-02-01T00:00:00Z"
        d = self.put("d" * 64 + ".json", json.dumps(newest), 35)
        recent = self.put("e" * 64 + ".diff", "diff\n", 2)
        mine = self.put("notes.txt", "keep\n", 90)
        block, _ = review.stamp_verdict(self.repo)
        self.assertTrue(block, "the newest stamp still lists app.py as open high")
        for path in (a, a_diff, rejected):
            self.assertFalse(path.exists(), path.name)
        for path in (d, recent, mine):
            self.assertTrue(path.exists(), path.name)


class Sanitising(GateCase):
    def test_finding_text_cannot_carry_control_characters(self):
        f = dict(finding(), title="x\x1b[31mred\n[high] S9 forged", file="a\rb.py")
        line = review._finding(f)
        self.assertNotIn("\x1b", line)
        self.assertNotIn("\n", line)
        self.assertNotIn("\r", line)


class Hardening(GateCase):
    def run_hook(self, command, env=None):
        payload = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(self.repo)}
        e = dict(os.environ)
        e.update(env or {})
        return subprocess.run([str(HOOK)], input=json.dumps(payload), capture_output=True, text=True, env=e,
                              timeout=60, cwd=str(self.tmp))

    def test_fingerprint_never_runs_a_textconv_program(self):
        mark = self.tmp / "textconv-ran"
        git(self.repo, "config", "diff.conv.textconv", "touch %s; cat" % mark)
        (self.repo / ".gitattributes").write_text("app.py diff=conv\n", encoding="utf-8")
        raw = subprocess.run(["git", "-C", str(self.repo), "diff", "--cached", "--binary", "--no-color",
                              "--no-ext-diff", "--no-textconv"], capture_output=True, check=True).stdout
        self.assertEqual(self.fp(), hashlib.sha256(raw).hexdigest())
        self.assertFalse(mark.exists())

    def test_a_configured_filter_stops_the_replay_and_keeps_the_block(self):
        mark = self.tmp / "filter-ran"
        git(self.repo, "config", "filter.x.clean", "touch %s; exit 1" % mark)
        git(self.repo, "config", "filter.x.required", "true")
        (self.repo / ".gitattributes").write_text("extra.py filter=x\n", encoding="utf-8")
        (self.repo / "extra.py").write_text("x = 1\n", encoding="utf-8")
        self.write_stamp(stamp_for(self.fp(), [finding("high", fid="S4")]))
        r = self.run_hook("git add extra.py && git commit -m x")
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertIn("S4", r.stderr)
        self.assertFalse(mark.exists(), "the clean filter must not run")
        self.assertIsNone(review.commit_fingerprint(self.repo, self.repo, adds=[(str(self.repo), ["extra.py"])]))

    def test_no_verify_is_held_while_findings_are_open(self):
        self.write_stamp(stamp_for(self.fp(), [finding("high", fid="S5")]))
        (self.repo / "extra.py").write_text("x = 1\n", encoding="utf-8")
        for command in ("git add extra.py && git commit --no-verify -m x", "git add extra.py && git commit -n -m x",
                        "git add extra.py && git commit -nm x"):
            with self.subTest(command=command):
                r = self.run_hook(command)
                self.assertEqual(r.returncode, 2)
                self.assertIn("S5", r.stderr)
        fp = review.commit_fingerprint(self.repo, self.repo, adds=[(str(self.repo), ["extra.py"])])
        self.write_stamp(stamp_for(fp), fp)
        self.assertEqual(self.run_hook("git add extra.py && git commit -m x").returncode, 0,
                         "a clean review of exactly what is committed")

    def test_restaging_in_a_separate_call_still_holds_the_commit(self):
        self.write_stamp(stamp_for(self.fp(), [finding("high", fid="S6")]))
        (self.repo / "app.py").write_text("print(9)\n", encoding="utf-8")
        git(self.repo, "add", "app.py")
        r = self.run_hook("git commit -m x")
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertIn("S6", r.stderr)
        self.assertIn("/precommit", r.stderr)

    def test_aliases_of_commit_are_commits(self):
        for command in ("git -c alias.ci=commit ci -m x", "git -c alias.ci='commit -a' ci",
                        "git --config-env=alias.ci=CMD ci -m x", "git --config-env alias.ci=CMD ci",
                        "git -c alias.ci='!git commit' ci"):
            with self.subTest(command=command):
                self.assertEqual(len(review.find_commits(command, "/w")), 1)
        self.assertEqual(review.find_commits("git -c alias.st=status st", "/w"), [])
        git(self.repo, "config", "alias.ci", "commit")
        self.write_stamp(stamp_for(self.fp(), [finding("high", fid="S3")]))
        r = self.run_hook("git ci -m x")
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertIn("S3", r.stderr)
        git(self.repo, "config", "alias.st", "status")      # an unknown subcommand holds since round 7
        self.assertEqual(self.run_hook("git st").returncode, 0)

    def test_a_committed_harness_skip_does_not_turn_the_gate_off(self):
        (self.repo / ".harness-skip").write_text("", encoding="utf-8")
        git(self.repo, "add", ".harness-skip")
        self.write_stamp(stamp_for(self.fp(), [finding("high", fid="S2")]))
        self.assertTrue(review.stamp_verdict(self.repo)[0])
        self.assertEqual(self.run_hook("git commit -m x").returncode, 2)
        generate.trust(self.repo)
        block, messages = review.stamp_verdict(self.repo)
        self.assertTrue(block, "in a repo you trust it is your own, but it does not lift a finding on record")
        self.assertTrue(all("not run" not in m for m in messages), "and the gate says nothing else")
        with mock.patch.object(review, "owner_terminal", return_value=(True, "")):
            review.accept(self.repo, everything=True)
        self.assertEqual(review.stamp_verdict(self.repo), (False, []))
