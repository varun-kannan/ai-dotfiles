"""Owner workflow: exclusions, trusted clones, container repos, and bulk commands."""
import os
import subprocess
import sys
from pathlib import Path

from helpers import ROOT, Sandbox, commit_all, git, git_init, make
from engine import generate, project

HARNESS = ROOT / "bin" / "harness"
HOOKS = ("pre-commit", "commit-msg", "pre-applypatch", "applypatch-msg", "post-checkout", "post-merge")


class OwnerGoals(Sandbox):
    def harness(self, *args):
        return subprocess.run([sys.executable, str(HARNESS), *map(str, args)], capture_output=True, text=True,
                              env=dict(os.environ), timeout=30)

    def test_excluded_command_covers_path_glob_and_skip_file(self):
        plain = git_init(self.docs / "plain")
        globbed = git_init(self.docs / "work-one")
        skipped = git_init(self.docs / "skipped")
        (skipped / ".harness-skip").write_text("", encoding="utf-8")
        (self.shared / "harness-exclude").write_text(
            "%s\n%s/work-*\n" % (plain, self.docs), encoding="utf-8")
        for root in (plain, globbed, skipped):
            self.assertEqual(self.harness("excluded", "--cwd", root).returncode, 0, root)

    def test_all_hooks_run_local_then_leave_excluded_repo_unchanged(self):
        self.link_shared()
        repo = git_init(self.docs / "excluded", files={"bad.py": "x = \u201cbad\u201d\n"})
        (self.shared / "harness-exclude").write_text(str(repo) + "\n", encoding="utf-8")
        hooks = repo / ".git" / "hooks"
        for name in HOOKS:
            source = ROOT / "hooks" / "git" / name
            target = hooks / name
            target.write_bytes(source.read_bytes())
            target.chmod(0o755)
            local = hooks / (name + ".local")
            local.write_text("#!/bin/sh\necho '%s' >> \"$HOME/locals\"\n" % name, encoding="utf-8")
            local.chmod(0o755)
        git(repo, "add", "bad.py")
        message = repo / ".git" / "message"
        message.write_text("Generated with Codex\n", encoding="utf-8")
        null = "0" * 40
        args = {"commit-msg": [str(message)], "applypatch-msg": [str(message)],
                "post-checkout": [null, git(repo, "rev-parse", "HEAD").stdout.strip(), "1"]}
        for name in HOOKS:
            run = subprocess.run([str(hooks / name), *args.get(name, [])], cwd=repo, env=dict(os.environ),
                                 capture_output=True, text=True, timeout=30)
            self.assertEqual(run.returncode, 0, (name, run.stderr))
        self.assertEqual(message.read_text(encoding="utf-8"), "Generated with Codex\n")
        self.assertFalse((repo / ".harness").exists())
        self.assertEqual((self.home / "locals").read_text(encoding="utf-8").splitlines(), list(HOOKS))

    def test_trusted_owner_url_accepts_standard_forms_and_rejects_tricks(self):
        owners = {"github.com/varun-kannan"}
        good = ("git@github.com:varun-kannan/repo.git", "ssh://git@github.com/varun-kannan/repo.git",
                "https://GitHub.com/varun-kannan/repo")
        bad = ("https://user@github.com/varun-kannan/repo", "https://github.com:443/varun-kannan/repo",
               "https://github.com/team/varun-kannan/repo", "https://github.com/../repo",
               "git@github.com:varun-kannan/sub/repo.git")
        self.assertTrue(all(generate._trusted_owner_url(url, owners) for url in good))
        self.assertFalse(any(generate._trusted_owner_url(url, owners) for url in bad))

    def test_trusted_owner_matching_ignores_host_and_owner_case(self):
        (self.shared / "trusted-owners").write_text("GitHub.com/Varun-Kannan\n", encoding="utf-8")
        owners = generate._load_trusted_owners()
        self.assertEqual(owners, {"github.com/varun-kannan"})
        self.assertTrue(generate._trusted_owner_url(
            "git@GITHUB.com:vArUn-KaNnAn/repo.git", owners))
        self.assertTrue(generate._trusted_owner_url(
            "https://github.com/VARUN-KANNAN/repo", owners))

    def test_initial_clone_from_trusted_owner_gets_full_mode_once(self):
        upstream = git_init(self.tmp / "upstream")
        clone = self.docs / "clone"
        git(self.tmp, "clone", "-q", str(upstream), str(clone))
        git(clone, "remote", "set-url", "origin", "git@github.com:varun-kannan/repo.git")
        (self.shared / "trusted-owners").write_text("github.com/varun-kannan\n", encoding="utf-8")
        result = generate.auto(clone, "git", "0" * 40)
        self.assertEqual(result["mode"], "full")
        self.assertTrue(generate.is_trusted(clone))
        self.assertIn("trusted (clone from trusted owner)", self.harness("status", clone).stdout)
        later = git_init(self.docs / "later")
        git(later, "remote", "add", "origin", "git@github.com:varun-kannan/repo.git")
        self.assertFalse(generate.trust_initial_clone(later, "0" * 40))

    def test_empty_container_repo_does_not_enclose_child_and_doctor_warns(self):
        git(self.docs, "init", "-q")
        child = make(self.docs / "child", {"package.json": "{}"})
        self.assertIsNone(project.enclosing_repo(child))
        out = self.harness("doctor", child)
        self.assertIn("empty git repository on container folder %s" % self.docs, out.stdout)

    def test_bulk_status_lists_excluded_and_init_skips_it(self):
        first = make(self.docs / "a", {"package.json": "{}"})
        excluded = make(self.docs / "b", {"pyproject.toml": ""})
        (self.shared / "harness-exclude").write_text(str(excluded) + "\n", encoding="utf-8")
        status = self.harness("status", "--all", self.docs)
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertIn("%s\tmode=full" % first, status.stdout)
        self.assertIn("%s\tmode=full\tstate=not-set-up\texcluded=yes" % excluded, status.stdout)
        init = self.harness("init", "--all", self.docs)
        self.assertEqual(init.returncode, 0, init.stderr)
        self.assertTrue((first / "AGENTS.md").exists())
        self.assertFalse((excluded / "AGENTS.md").exists())
