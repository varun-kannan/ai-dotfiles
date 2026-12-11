"""Changes made when the audit fixes were merged: each closes a gap that sat between two fixers'
files (F1 command hook, F2 git hooks, F3 write guard)."""

import json
import os
import subprocess

from helpers import ROOT, Sandbox, commit_all, git_init

from engine import review

HOOK = ROOT / "agents" / "claude-code" / "hooks" / "pre-commit-review.sh"
HYGIENE = ROOT / "bin" / "content-hygiene"


class Merge(Sandbox):
    def setUp(self):
        super().setUp()
        self.link_shared()
        self.repo = git_init(self.docs / "repo", files={"a.txt": "a\n"})
        commit_all(self.repo)

    def run_hook(self, tool, command):
        payload = {"tool_name": tool, "tool_input": {"command": command}, "cwd": str(self.repo)}
        return subprocess.run([str(HOOK)], input=json.dumps(payload), capture_output=True, text=True,
                              env=dict(os.environ), timeout=60, cwd=str(self.tmp))

    def test_powershell_and_monitor_commands_are_read_like_bash(self):
        # setup.sh routes these tools to the hook; the reader must not wave them through.
        for tool in ("Bash", "PowerShell", "Monitor"):
            with self.subTest(tool=tool):
                self.assertEqual(self.run_hook(tool, "git -c core.hooksPath=/dev/null commit -m x").returncode, 2)
                self.assertEqual(self.run_hook(tool, "git status --short").returncode, 0)

    def test_git_exec_path_is_the_owners_decision(self):
        # Hooks no longer take PATH from the caller, but GIT_EXEC_PATH can still put a folder first.
        for command in ("GIT_EXEC_PATH=/tmp/x git commit -m y", "export GIT_EXEC_PATH=/tmp/x",
                        "env GIT_EXEC_PATH=/tmp/x git push"):
            with self.subTest(command=command):
                self.assertIsNotNone(review.owner_only(command, str(self.repo)))
        self.assertIsNone(review.owner_only("git --exec-path", str(self.repo)))

    def test_the_git_hooks_take_the_bypass_only_outside_claude(self):
        for name in ("pre-commit", "pre-push", "reference-transaction", "commit-msg"):
            text = (ROOT / "hooks" / "git" / name).read_text(encoding="utf-8")
            with self.subTest(hook=name):
                self.assertIn("bypass_ok()", text)
                self.assertIn("gate_bypass_allowed", text)
                # Only the helper itself reads the variable.
                self.assertEqual(text.count('"${AI_GATE_BYPASS:-0}" = "1"'), 1)
                self.assertNotIn('"${AI_GATE_BYPASS:-0}" != "1"', text)
        env = dict(os.environ, AI_GATE_BYPASS="1", CLAUDECODE="1")
        script = ("SHARED=%s\n" % ROOT) + (ROOT / "hooks" / "git" / "pre-push").read_text(encoding="utf-8").split(
            "bypass_ok() {", 1)[1].split("\n}\n", 1)[0].join(["bypass_ok() {", "\n}\nbypass_ok"])
        self.assertNotEqual(subprocess.run(["sh", "-c", script], env=env).returncode, 0)

    def test_the_commit_scan_holds_text_past_the_size_cap(self):
        big = self.tmp / "big.py"
        big.write_text("x = 1\n" * 400000, encoding="utf-8")
        held = subprocess.run([str(HYGIENE), "--security", str(big)], capture_output=True, text=True)
        self.assertEqual(held.returncode, 1)
        self.assertIn("not-checked", held.stdout)
        plain = subprocess.run([str(HYGIENE), str(big)], capture_output=True, text=True)
        self.assertEqual(plain.returncode, 0)


class FinalRound(Merge):
    """Holes the final attack round found."""

    def setUp(self):
        super().setUp()
        (self.repo / "Makefile").write_text(
            "deploy:\n\tgit -c core.hooksPath=/dev/null push -q --no-verify origin HEAD:main\n", encoding="utf-8")
        (self.repo / "up.txt").write_text("git -c core.hooksPath=/dev/null push --no-verify\n", encoding="utf-8")

    def test_a_wrapper_before_a_task_runner_does_not_hide_the_recipe(self):
        for command in ("make deploy", "nice make deploy", "timeout 600 make deploy", "nohup make deploy",
                        "command make deploy", "sudo make deploy", "nice -n 5 timeout 60 make deploy"):
            with self.subTest(command=command):
                self.assertEqual(self.run_hook("Bash", command).returncode, 2)
        self.assertEqual(self.run_hook("Bash", "nice ls").returncode, 0)

    def test_busybox_runs_its_applet_on_the_file(self):
        self.assertEqual(self.run_hook("Bash", "busybox sh up.txt").returncode, 2)
