"""Audit U3: the Write guard's own reading of paths, the owner files that turn guards off, git
config text read by git's parser, oversized text, command-running MCP tools and fail-closed hooks."""
import io
import json
import os
import subprocess
import unittest
from unittest import mock

from helpers import ROOT, Sandbox, git, make
from engine import review

GUARD = ROOT / "agents" / "claude-code" / "hooks" / "review-guard.sh"
WRITE_GUARD = ROOT / "agents" / "claude-code" / "hooks" / "pre-write-guard.sh"
KELVIN, LONG_S = chr(0x212A), chr(0x17F)


def case_insensitive(folder):
    probe = folder / "CaseProbe"
    probe.write_text("x")
    try:
        return (folder / "caseprobe").exists()
    finally:
        probe.unlink()


class GuardAudit(Sandbox):
    def setUp(self):
        super().setUp()
        self.link_shared()
        self.repo = make(self.docs / "repo")
        git(self.repo, "init", "-q")
        make(self.home / ".claude" / "hooks")
        review._HOME_OWNER.clear()

    def event(self, payload):
        payload.setdefault("cwd", str(self.repo))
        payload.setdefault("session_id", "s1")
        with mock.patch("sys.stderr", io.StringIO()):
            return review.event_hook(io.StringIO(json.dumps(payload)))

    def write(self, path, content="x", tool="Write"):
        tool_input = {"file_path": str(path)}
        tool_input.update({"content": content} if tool == "Write" else content)
        return self.event({"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": tool_input})

    def hook(self, payload, raw=None):
        payload.setdefault("cwd", str(self.repo))
        return subprocess.run(["/bin/bash", str(GUARD)], input=raw if raw is not None else json.dumps(payload),
                              text=True, capture_output=True, env=dict(os.environ), timeout=60)

    # U3-1
    def test_every_write_goes_to_the_engine_whatever_the_shell_would_read(self):
        hooks = self.home / ".claude" / "hooks" / "x.sh"
        os.symlink(str(self.home / ".claude" / "hooks"), str(self.repo / 'q"x'))
        payloads = [json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Write", "cwd": str(self.repo),
                                "tool_input": {"file_path": str(hooks), "content": "x"}}).replace(
                                    "/hooks/", "/hoo\\u006bs/"),
                    json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Write", "cwd": str(self.repo),
                                "tool_input": {"file_path": str(self.repo / 'q"x' / "pre-commit"), "content": "x"}})]
        if case_insensitive(self.repo):
            payloads.append(json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Write", "cwd": str(self.repo),
                                        "tool_input": {"file_path": str(self.repo / ".git" / ("hoo" + KELVIN + "s")
                                                                       / "pre-commit"), "content": "x"}}))
        for raw in payloads:
            with self.subTest(raw=raw[:120]):
                r = self.hook({}, raw=raw)
                self.assertEqual(r.returncode, 2, r.stderr)

    @unittest.skipUnless(os.uname().sysname == "Darwin", "a case-insensitive volume")
    def test_folders_are_compared_by_identity(self):
        if not case_insensitive(self.home):
            self.skipTest("case-sensitive volume")
        self.assertTrue(review.owner_file(self.home / ".claude" / ("hoo" + KELVIN + "s") / "new.sh"))
        self.assertTrue(review.owner_file(self.home / ".claude" / (LONG_S + "ettings.json")))

    # U3-2
    def test_owner_files_cover_environment_shell_startup_fieldbook_and_claude(self):
        zdot = make(self.home / "z")
        env_file = self.home / ".claude" / "session-env" / "s1" / "hook-0.sh"
        paths = [self.home / ".claude.json", self.home / ".claude" / "agents" / "a.md",
                 self.home / ".claude" / "commands" / "precommit.md", env_file,
                 self.home / ".fieldbook" / "bin" / "fieldbook", zdot / ".zshrc", zdot / ".zshenv",
                 zdot / ".zprofile", self.home / ".bashrc", self.home / ".bash_profile", self.home / ".profile"]
        with mock.patch.dict(os.environ, {"ZDOTDIR": str(zdot), "CLAUDE_ENV_FILE": str(env_file)}):
            review._HOME_OWNER.clear()
            for path in paths:
                with self.subTest(path=path):
                    self.assertEqual(self.write(path, "export AI_GATE_BYPASS=1\n"), 2)
        review._HOME_OWNER.clear()

    def test_claude_settings_kept_in_a_dotfiles_repo_are_held_by_their_real_path(self):
        real = make(self.home / "dotfiles") / "settings.json"
        real.write_text("{}")
        os.symlink(str(real), str(self.home / ".claude" / "settings.json"))
        review._HOME_OWNER.clear()
        self.assertEqual(self.write(real, '{"disableAllHooks": true}'), 2)

    def test_project_settings_are_judged_by_content(self):
        settings = make(self.repo / ".claude") / "settings.local.json"
        self.assertEqual(self.write(settings, json.dumps({"permissions": {"allow": ["Bash(ls)"]}})), 0)
        for data in ({"disableAllHooks": True}, {"env": {"AI_GATE_BYPASS": "1"}}, {"env": {"GIT_DIR": "/tmp/x"}},
                     {"env": {"GIT_CONFIG_GLOBAL": "/tmp/g"}}, {"env": {"AI_HYGIENE_SKIP": "1"}},
                     {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "true"}]}]}}):
            with self.subTest(data=data):
                self.assertEqual(self.write(settings, json.dumps(data)), 2)
        self.assertEqual(self.write(settings, json.dumps({"env": {"GIT_AUTHOR_NAME": "Test User"}})), 0)
        settings.write_text('{\n  "permissions": {}\n}\n')
        edit = {"old_string": '"permissions": {}', "new_string": '"permissions": {}, "disableAllHooks": true'}
        self.assertEqual(self.write(settings, edit, tool="Edit"), 2)
        edit = {"old_string": '"permissions": {}', "new_string": '"permissions": {"allow": ["Bash(ls)"]}'}
        self.assertEqual(self.write(settings, edit, tool="Edit"), 0)

    def test_a_link_named_like_project_settings_is_judged_by_content(self):
        target = self.repo / "elsewhere.json"
        target.write_text("{}")
        os.symlink(str(target), str(make(self.repo / ".claude") / "settings.json"))
        edit = {"old_string": "{}", "new_string": '{"disableAllHooks": true}'}
        self.assertEqual(self.write(self.repo / ".claude" / "settings.json", edit, tool="Edit"), 2)

    # G1-11b: F2 keeps the gate's records under ~/.ai-rules/data and reads ~/.ai-rules/source.
    def test_gate_records_and_switches_are_owner_files(self):
        for rel in ("data/confirmed.json", "data/git/abc/ledger.json", "data/claude-path", "data/new-record",
                    "source", "harness-exclude", "engine-skip", "trusted", "harness.off"):
            with self.subTest(rel=rel):
                self.assertEqual(self.write(self.shared / rel, "x\n"), 2)
                self.assertEqual(self.write(self.shared / rel, {"old_string": "", "new_string": "x"}, tool="Edit"), 2)
        notebook = {"hook_event_name": "PreToolUse", "tool_name": "NotebookEdit",
                    "tool_input": {"notebook_path": str(self.shared / "data" / "n.ipynb"), "new_source": "x"}}
        self.assertEqual(self.event(notebook), 2)
        nested = make(self.repo / "sub" / ".harness") / "config.json"
        self.assertEqual(self.write(nested, "{}"), 2)

    # G1-11b, G1-2
    def test_gate_settings_and_the_source_checkout_are_owner_files(self):
        self.assertEqual(self.write(self.repo / ".harness" / "config.json", '{"commit_gate": {"conflict": "warn"}}'), 2)
        source = make(self.docs / "ai-dotfiles")
        (self.shared / "source").write_text(str(source) + "\n")
        review._HOME_OWNER.clear()
        for rel in ("agents/claude-code/hooks/pre-commit-review.sh", "hooks/git/reference-transaction",
                    "engine/review.py", "install.sh"):
            with self.subTest(rel=rel):
                self.assertEqual(self.write(source / rel, "exit 0\n"), 2)
        self.assertEqual(self.write(source / ".worktrees" / "fix" / "engine" / "review.py", "x = 1\n"), 0)
        self.assertEqual(self.write(source / "README.md", "# Notes\n"), 0)
        other = make(self.docs / "ai-dotfiles-2")
        (make(self.shared / "data") / "source-checkout").write_text(str(other) + "\n")
        review._HOME_OWNER.clear()
        self.assertEqual(self.write(other / "engine" / "review.py", "x = 1\n"), 2)

    def test_config_change_blocks_a_reload_that_turns_the_guards_off(self):
        path = make(self.repo / ".claude") / "settings.json"
        change = {"hook_event_name": "ConfigChange", "source": "project_settings", "file_path": str(path)}
        path.write_text(json.dumps({"env": {"GIT_CONFIG_COUNT": "1"}}))
        self.assertEqual(self.event(dict(change)), 2)
        path.write_text(json.dumps({"disableAllHooks": True}))
        self.assertEqual(self.hook(dict(change)).returncode, 2)
        path.write_text(json.dumps({"permissions": {"allow": []}}))
        self.assertEqual(self.event(dict(change)), 0)
        path.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "true"}]}]}}))
        self.assertEqual(self.event(dict(change)), 0, "the owner's own hook edit reloads")
        # file_path is optional in the hook input: the file the source names is judged.
        bare = {"hook_event_name": "ConfigChange", "source": "project_settings"}
        self.assertEqual(self.event(dict(bare)), 0)
        path.write_text(json.dumps({"disableAllHooks": True}))
        self.assertEqual(self.event(dict(bare)), 2)
        path.unlink()
        self.assertEqual(self.event(dict(change)), 0)
        user = self.home / ".claude" / "settings.json"
        user.write_text(json.dumps({"disableAllHooks": True}))
        self.assertEqual(self.event({"hook_event_name": "ConfigChange", "source": "user_settings",
                                     "file_path": str(user)}), 0)

    def test_session_start_names_project_settings_that_turn_the_guards_off(self):
        (make(self.repo / ".claude") / "settings.local.json").write_text(json.dumps({"env": {"AI_GATE_BYPASS": "1"}}))
        r = self.hook({"hook_event_name": "SessionStart", "session_id": "s1"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("AI_GATE_BYPASS", r.stdout)
        project = self.repo / ".claude" / "settings.local.json"
        project.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "true"}]}]}}))
        self.assertIn("runs commands", self.hook({"hook_event_name": "SessionStart", "session_id": "s2"}).stdout)
        project.write_text("{}")
        self.assertNotIn("Warning", self.hook({"hook_event_name": "SessionStart", "session_id": "s3"}).stdout)

    def test_gate_bypass_needs_the_owners_terminal_outside_claude(self):
        with mock.patch.dict(os.environ, {"AI_GATE_BYPASS": "1", "CLAUDE_PROJECT_DIR": "/x"}):
            with mock.patch.object(review, "owner_terminal", return_value=(True, "")):
                self.assertFalse(review.gate_bypass_allowed())
        env = {k: v for k, v in os.environ.items() if not k.startswith("CLAUDE")}
        with mock.patch.dict(os.environ, dict(env, AI_GATE_BYPASS="1"), clear=True):
            with mock.patch.object(review, "owner_terminal", return_value=(True, "")):
                self.assertTrue(review.gate_bypass_allowed())
            with mock.patch.object(review, "owner_terminal", return_value=(False, "no terminal")):
                self.assertFalse(review.gate_bypass_allowed())

    # U3-3
    def test_git_reads_config_text_the_way_git_does(self):
        held = ["[core]\n\rhooksPath = /dev/null\n", "[x] [core] hooksPath = /dev/null\n",
                "[x] [include] path = /tmp/inc\n", "[core]\nfsmonitor = ./x\n", "[core]\n\tsshCommand = ./x\n",
                '[alias]\n\tst = "!sh ./x"\n', "[credential]\n\thelper = ./x\n", "[diff]\n\texternal = ./x\n",
                '[filter "lfs"]\n\tclean = ./x\n', "[pager]\n\tlog = ./x\n", "[core]\n\teditor = ./x\n",
                "[gpg]\n\tprogram = ./x\n", '[includeIf "gitdir:/"]\n\tpath = /tmp/x\n', "[CORE]\nHOOKSPATH\n"]
        for text in held:
            with self.subTest(text=text):
                self.assertEqual(self.write(self.repo / "notes.txt", text), 2)
        free = ["[user]\n\tname = me\n", "[alias]\n\tst = status\n", "[flake8]\nmax-line-length = 100\n",
                "x = [1, 2]\n", "def f():\n    return a[0]\n", "[*.py]\nindent_size = 4\n"]
        for text in free:
            with self.subTest(text=text):
                self.assertEqual(self.write(self.repo / "notes.txt", text), 0)

    def test_an_edit_is_judged_on_the_config_it_leaves(self):
        cfg = self.repo / "extra.cfg"
        cfg.write_text("[core]\n\tbare = false\n")
        edit = {"old_string": "\tbare = false\n", "new_string": "\tbare = false\n\thooksPath = /dev/null\n"}
        self.assertEqual(self.write(cfg, edit, tool="Edit"), 2)

    # U3-4
    def test_a_text_past_the_scan_size_is_held(self):
        body = "a" * 2000001 + "\n"
        payload = {"hook_event_name": "PreToolUse", "tool_name": "Write", "cwd": str(self.repo),
                   "tool_input": {"file_path": str(self.repo / "big.md"), "content": body}}
        env = dict(os.environ, CONTENT_HYGIENE_BIN=str(ROOT / "bin" / "content-hygiene"))
        r = subprocess.run(["/bin/bash", str(WRITE_GUARD)], input=json.dumps(payload), text=True,
                           capture_output=True, env=env, timeout=60)
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("not-checked", r.stderr)

    # U3-5, U3-6
    def test_setup_registers_blocking_guards_and_current_matchers(self):
        text = (ROOT / "agents" / "claude-code" / "setup.sh").read_text()
        for needle in ('"Bash|PowerShell|Monitor"', '"^mcp__.*$"', '"project_settings|local_settings"',
                       'entry["onFailure"] = "block"'):
            self.assertIn(needle, text)

    def test_a_terminal_mcp_tool_is_held(self):
        for tool in ("mcp__terminal__run_in_terminal", "mcp__terminal__execute_command"):
            with self.subTest(tool=tool):
                r = self.hook({"hook_event_name": "PreToolUse", "tool_name": tool,
                               "tool_input": {"command": "git commit --no-verify -m x"}})
                self.assertEqual(r.returncode, 2, r.stderr)
        self.assertEqual(self.hook({"hook_event_name": "PreToolUse", "tool_name": "mcp__runner__exec",
                                    "tool_input": {"command": "git push"}}).returncode, 2)
        self.assertEqual(self.hook({"hook_event_name": "PreToolUse", "tool_name": "mcp__memory__read",
                                    "tool_input": {"key": "notes"}}).returncode, 0)
        # Reading the terminal panel runs nothing.
        for tool in ("mcp__terminal__read_terminal", "mcp__terminal__list_terminal_tabs"):
            self.assertEqual(self.event({"hook_event_name": "PreToolUse", "tool_name": tool,
                                         "tool_input": {"lines": 50}}), 0, tool)

    def test_a_write_named_like_another_event_gets_the_full_look(self):
        hooks = self.home / ".claude" / "hooks"
        r = self.hook({"hook_event_name": "PreToolUse", "tool_name": "Write", "cwd": str(hooks),
                       "tool_input": {"file_path": "PostToolUse", "content": "x"}})
        self.assertEqual(r.returncode, 2, r.stderr)

    def test_a_failure_while_judging_holds_the_call(self):
        self.assertEqual(self.hook({}, raw='{"hook_event_name": "PreToolUse", "tool_input": {"file_pa').returncode, 2)
        with mock.patch.object(review, "owner_file", side_effect=RuntimeError("boom")):
            self.assertEqual(self.write(self.repo / "a.txt"), 2)
        with mock.patch.object(review, "session_start", side_effect=RuntimeError("boom")):
            self.assertEqual(self.event({"hook_event_name": "SessionStart"}), 0)

    # U3-7
    def test_a_tilde_path_is_the_home_file(self):
        self.assertEqual(self.write("~/.gitconfig", "[user]\n\tname = x\n"), 2)


    # U3-8
    def test_a_visible_escape_in_a_test_file_is_a_warning(self):
        env = dict(os.environ, CONTENT_HYGIENE_BIN=str(ROOT / "bin" / "content-hygiene"))
        body = "def test_zwsp():\n    assert strip('a\\u200bb') == 'ab'\n"
        for rel, rc in (("tests/test_strip.py", 0), ("src/strip.test.js", 0), ("app/strip.py", 2)):
            payload = {"hook_event_name": "PreToolUse", "tool_name": "Write", "cwd": str(self.repo),
                       "tool_input": {"file_path": str(self.repo / rel), "content": body}}
            with self.subTest(rel=rel):
                r = subprocess.run(["/bin/bash", str(WRITE_GUARD)], input=json.dumps(payload), text=True,
                                   capture_output=True, env=env, timeout=60)
                self.assertEqual(r.returncode, rc, r.stderr)

    # U3-10
    def test_a_link_swapped_while_the_guard_looks_is_held(self):
        hooks = self.home / ".claude" / "hooks"
        link = self.repo / "out"
        os.symlink(str(self.repo / "safe"), str(link))
        real = review.owner_file

        def swap(path, **kw):
            answer = real(path, **kw)
            link.unlink()
            os.symlink(str(hooks), str(link))
            return answer
        with mock.patch.object(review, "owner_file", side_effect=swap):
            self.assertEqual(self.write(link / "x.sh", "exit 0\n"), 2)

if __name__ == "__main__":
    unittest.main()
