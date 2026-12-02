"""Round 32 regressions for workflow masking, dependency checks, and install locks."""
import importlib.util
import os
import runpy
import subprocess
import sys
import unittest
from unittest import mock

from helpers import ROOT, Sandbox
from test_install import Installed


SCANNER = ROOT / "bin" / "content-hygiene"


class WorkflowFlowValues(unittest.TestCase):
    def scan(self, value):
        return subprocess.run(
            [sys.executable, str(SCANNER), "--stdin", "--name", ".github/workflows/ci.yml"],
            input="steps:\n  - %s\n" % value,
            capture_output=True,
            text=True,
        )

    def assert_hard(self, value):
        result = self.scan(value)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("HARD", result.stdout)

    def assert_warning_only(self, value):
        result = self.scan(value)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("warn", result.stdout)
        self.assertNotIn("HARD", result.stdout)

    def test_bare_uri_input_is_exact(self):
        self.assert_hard("with: {uri: adm%sn}" % chr(0x131))

    def test_version_containing_input_is_exact(self):
        self.assert_hard("with: {node-version-file: adm%sn}" % chr(0x131))

    def test_url_looking_input_value_is_exact(self):
        self.assert_hard('with: {source: "https://adm%sn.example"}' % chr(0x131))

    def test_nested_flow_list_in_display_input_stays_text(self):
        self.assert_warning_only("with: {message: [adm%sn]}" % chr(0x131))

    def test_verbatim_tagged_env_flow_value_stays_text(self):
        self.assert_warning_only("env: !<tag:example> {GREETING: adm%sn}" % chr(0x131))


class Python39Dependencies(unittest.TestCase):
    def test_python39_standard_library_fallback_needs_no_dependency(self):
        marker = object()
        saved = getattr(sys, "stdlib_module_names", marker)
        if saved is not marker:
            del sys.stdlib_module_names
        try:
            values = runpy.run_path(str(ROOT / "bin" / "check-deps"), run_name="check_deps_round32")
        finally:
            if saved is not marker:
                sys.stdlib_module_names = saved
        self.assertTrue({"zoneinfo", "graphlib", "ast", "pathlib"} <= values["PY_STDLIB"])


_SPEC = importlib.util.spec_from_file_location(
    "session_start_round32", ROOT / "agents" / "claude-code" / "hooks" / "session-start.py"
)
SESSION_START = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(SESSION_START)


class InstallLockInspection(Sandbox):
    def setUp(self):
        super().setUp()
        SESSION_START.SHARED = self.shared
        os.symlink("123:MonDec112:34:562023", self.shared / ".install.lock")

    def inspect(self, returncode, stdout):
        completed = subprocess.CompletedProcess(["/bin/ps"], returncode, stdout=stdout, stderr="")
        with mock.patch.object(SESSION_START.os, "kill"), \
                mock.patch.object(SESSION_START.subprocess, "run", return_value=completed):
            return SESSION_START._install_running()

    def test_spaced_ps_start_time_matches_compact_lock_value(self):
        self.assertTrue(self.inspect(0, "Mon Dec  1 12:34:56 2023\n"))

    def test_nonzero_ps_status_never_matches_start_time(self):
        self.assertFalse(self.inspect(1, "Mon Dec  1 12:34:56 2023\n"))


class LegacyHookOwnership(Installed):
    def test_generic_legacy_hook_is_replaced_without_local_copy_or_execution(self):
        self.assertEqual(self.install().returncode, 0)
        hooks = self.home / ".git-templates" / "hooks"
        hook = hooks / "pre-commit"
        ran = self.tmp / "legacy-ran"
        hook.write_text(
            "#!/bin/sh\n# pre-commit - universal output-hygiene gate\nprintf ran > %s\n" % ran,
            encoding="utf-8",
        )
        hook.chmod(0o755)

        result = self.install()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(hook.read_bytes(), (ROOT / "hooks" / "git" / "pre-commit").read_bytes())
        self.assertFalse((hooks / "pre-commit.local").exists())
        self.assertFalse(ran.exists())


if __name__ == "__main__":
    unittest.main()
