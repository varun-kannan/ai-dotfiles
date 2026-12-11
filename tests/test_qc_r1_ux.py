"""QC round 1, install and everyday use: stale git hooks after an upgrade, the decision formats
the architect and the templates write, session summary branch names, status --all, doctor caps
and labels, untrust's exit code, remove and info/exclude, and the agents that append to memory."""
import os
import shutil

from helpers import ROOT, Sandbox, commit_all, git, git_init, make
import test_harness_context as thc
import test_install

from engine import context, generate, memory, review

ARCHITECT = """# Decisions

## 2026-11-02: Use Postgres for orders
Status: accepted
Context: orders need multi-row transactions
Decision: A

## 2026-11-20: Cache carts in Redis
Status: no longer fits at prototype: one shop, no load
Context: cart reads were slow
Decision: B

## 2026-12-01: Queue emails through a worker
Status: accepted
Context: sending blocked checkout
"""


class Decisions(Sandbox):
    def test_architect_entries_are_read_and_no_longer_fits_is_skipped(self):
        self.assertEqual(memory.decisions(ARCHITECT),
                         ["2026-12-01: Queue emails through a worker", "2026-11-02: Use Postgres for orders"])

    def test_dated_lines_with_or_without_a_bullet(self):
        text = ("# Decisions\n\nOne dated line per decision: what was decided, why, and what was rejected.\n\n"
                "2026-11-01: SQLite for the prototype, one user; rejected Postgres\n"
                "- 2026-11-05 Plain fetch, no client library\n")
        self.assertEqual(memory.decisions(text), ["2026-11-05 Plain fetch, no client library",
                                                  "2026-11-01: SQLite for the prototype, one user; rejected Postgres"])

    def test_adr_headings_keep_working_next_to_carried_lines(self):
        text = ("# Decisions\n\n### ADR-001: Use Postgres\n\n**Status:** active\n\n- 2026-01-01 a bullet inside the record\n\n"
                "### ADR-002: Redis carts\n\n**Status:** superseded by ADR-003\n\n"
                "## Recorded before fieldbook was set up\n\n2026-10-01: Ship prices in cents\n")
        self.assertEqual(memory.decisions(text), ["2026-10-01: Ship prices in cents", "ADR-001: Use Postgres"])

    def test_subheadings_of_a_dated_entry_are_not_decisions(self):
        text = "# Decisions\n\n## 2026-11-02: Use Postgres\nStatus: accepted\n\n### Options\n- A\n### Consequences\n- B\n"
        self.assertEqual(memory.decisions(text), ["2026-11-02: Use Postgres"])

    def test_the_architect_brief_and_session_summary_read_harness_decisions(self):
        root = make(self.tmp / "p", {".harness/decisions.md": ARCHITECT})
        brief = context.subagent_brief(root, "architect", True, [])
        self.assertIn("Queue emails through a worker", brief)
        self.assertNotIn("Cache carts", brief)
        _, snap = context.session_summary(root, True, False, None, None)
        self.assertEqual(snap["decisions"][0], "2026-12-01: Queue emails through a worker")
        _, snap = context.session_summary(root, False, False, None, None)
        self.assertEqual(snap["decisions"], [], "a folder that is not the user's own is not read")


class StaleRepoHooks(test_install.Installed):
    def age(self, repo, name="pre-commit"):
        hook = repo / ".git" / "hooks" / name
        hook.write_text(hook.read_text().replace("review", "an older review", 1))

    def test_doctor_names_hooks_from_an_older_release_and_the_command_without_failing(self):
        self.assertEqual(self.install().returncode, 0)
        repo = git_init(self.docs / "r", files={"package.json": "{}"})
        r = self.harness("doctor", str(repo))
        self.assertNotIn("older release", r.stdout)
        self.age(repo)
        before = (repo / ".git" / "hooks" / "pre-commit").read_bytes()
        r = self.harness("doctor", str(repo))
        self.assertIn("WARN git hooks in %s are from an older release (pre-commit)" % repo, r.stdout)
        self.assertIn("install.sh --existing-repos %s" % repo, r.stdout)
        self.assertNotIn("FAIL", r.stdout)
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertEqual((repo / ".git" / "hooks" / "pre-commit").read_bytes(), before, "doctor changes nothing")

    def test_status_all_marks_stale_hooks_and_a_worktree_shares_the_common_hooks(self):
        self.install()
        a = git_init(self.docs / "a", files={"package.json": "{}"})
        b = git_init(self.docs / "b", files={"package.json": "{}"})
        git(a, "worktree", "add", "-q", str(self.docs / "a-wt"))
        make(self.docs / "a-wt", {"package.json": "{}"})
        self.age(b)
        out = self.harness("status", "--all", str(self.docs)).stdout
        lines = [l for l in out.splitlines() if "\tmode=" in l]
        self.assertEqual(lines, sorted(lines))
        hooks = {l.split("\t")[0]: l.rsplit("\thooks=", 1)[1] for l in lines}
        self.assertEqual(hooks, {str(a): "yes", str(self.docs / "a-wt"): "yes", str(b): "stale"})
        self.assertIn("install.sh --existing-repos %s" % self.docs, out)

    def test_status_all_with_nothing_to_list_says_so(self):
        self.install()
        shutil.rmtree(self.docs)
        out = self.harness("status", "--all").stdout
        self.assertIn("harness status --all DIR", out)

    def test_an_upgrade_that_changes_the_hooks_says_old_repos_keep_theirs(self):
        self.install()
        hook = self.home / ".git-templates" / "hooks" / "pre-commit"
        hook.write_text(hook.read_text() + "# older\n")
        r = self.install()
        self.assertIn("repos hooked before keep the old ones", r.stdout)
        self.assertNotIn("repos hooked before", self.install().stdout)


class ExcludeBlock(thc.Base):
    def test_one_engine_block_in_info_exclude_and_remove_clears_its_area_lines(self):
        root = self.shop("theirs", trusted=False)
        generate.setup(root, "session")
        make(root, {".harness/memory/config.yml": "v: 1\n"})
        make(root, {".harness/memory/bank/%s" % k: v for k, v in thc.BANK.items()})
        generate.setup(root, "manual", force=True)
        exclude = root / ".git" / "info" / "exclude"
        text = exclude.read_text()
        self.assertIn("/.claude/rules/api.md", text)
        self.assertEqual(text.count(generate.EXCLUDE_MARK), 1, text)
        self.assertEqual(text.count(generate.EXCLUDE_END), 1, text)
        generate.remove(root)
        text = exclude.read_text()
        self.assertNotIn(".claude/", text)
        self.assertIn(".harness-skip", text, "the opt-out file stays hidden")
        self.assertEqual(self.status(root), "")

    def test_remove_lists_every_generated_file_it_deletes(self):
        root = self.shop()
        generate.setup(root, "session")
        made = [rel for rel in (".harness/context.md", ".harness/README.md", ".claude/rules/api.md") if (root / rel).exists()]
        self.assertEqual(len(made), 3)
        skills_made = [str(p.relative_to(root)) for p in (root / ".claude" / "skills").glob("project-*/SKILL.md")]
        done = generate.remove(root)
        for rel in made + skills_made:
            self.assertIn(rel, done)
            self.assertFalse((root / rel).exists())


class SummaryBranch(Sandbox):
    def branch_line(self, root):
        text, _ = context.session_summary(root, False, False, None, None)
        return text.splitlines()[1]

    def test_detached_head_and_an_unborn_branch_are_named(self):
        repo = git_init(self.docs / "r")
        sha = git(repo, "rev-parse", "--short", "HEAD").stdout.strip()
        git(repo, "checkout", "-q", "--detach")
        self.assertEqual(self.branch_line(repo), "- Detached HEAD at %s." % sha)
        fresh = self.docs / "fresh"
        fresh.mkdir()
        git(fresh, "init", "-q")
        git(fresh, "symbolic-ref", "HEAD", "refs/heads/trunk")
        make(fresh, {"package.json": "{}"})
        self.assertEqual(self.branch_line(fresh), "- Branch name from the repository: `trunk` (no commits yet).")
        git(repo, "checkout", "-q", "-b", "feature/x")
        self.assertEqual(self.branch_line(repo), "- Branch name from the repository: `feature/x`.")


class Cli(test_install.Installed):
    def test_untrust_exits_0_when_it_records_the_change_but_local_mode_is_skipped(self):
        self.install()
        repo = git_init(self.docs / "shows", files={"package.json": "{}", ".gitignore": "!.harness/\n!CLAUDE.local.md\n"})
        commit_all(repo)
        self.assertEqual(self.harness("trust", str(repo)).returncode, 0)
        r = self.harness("untrust", str(repo))
        self.assertIn("no longer trusted", r.stdout)
        self.assertIn("skipped", r.stdout)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_doctor_names_local_mode_for_an_untrusted_skipped_repo(self):
        self.install()
        repo = git_init(self.docs / "shows", files={"package.json": "{}", ".gitignore": "!.harness/\n!CLAUDE.local.md\n"})
        commit_all(repo)
        self.harness("trust", str(repo))
        commit_all(repo)
        self.harness("untrust", str(repo))
        out = self.harness("doctor", str(repo)).stdout
        self.assertNotIn("full mode", out)

    def test_your_own_skills_are_shown_but_not_counted_against_the_description_cap(self):
        self.install()
        for i in range(6):
            make(self.home / ".claude" / "skills" / ("mine-%d" % i),
                 {"SKILL.md": "---\nname: mine-%d\ndescription: %s\n---\nbody\n" % (i, "a long description of my skill " * 15)})
        proj = make(self.docs / "app", {"package.json": "{}"})
        r = self.harness("doctor", str(proj))
        self.assertNotIn("OVER", r.stdout)
        self.assertRegex(r.stdout, r"--   your own skills, agents, commands +\d+  not counted against the cap")
        self.assertEqual(r.returncode, 0, r.stdout)

    def test_plan_prints_the_stable_shared_paths_not_a_release_folder(self):
        self.install()
        proj = make(self.docs / "app", {"package.json": "{}"})
        r = self.harness("plan", "--task", "fix the failing tests", str(proj))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(str(self.shared / "skills" / "testing-guide" / "SKILL.md"), r.stdout)
        self.assertNotIn("/releases/", r.stdout)


class DoctorCache(thc.Hooks):
    def doctor_calls(self):
        return len([c for c in self.calls() if c[0] == "doctor"])

    def test_session_start_reuses_fieldbook_doctor_while_nothing_changed(self):
        root = self.shop()
        start = {"hook_event_name": "SessionStart", "session_id": "a", "cwd": str(root), "source": "startup"}
        self.run_hook(thc.SESSION_HOOK, start)
        first = self.doctor_calls()
        self.assertGreaterEqual(first, 1)
        self.run_hook(thc.SESSION_HOOK, dict(start, session_id="b"))
        self.assertEqual(self.doctor_calls(), first, "nothing changed: the cached result is used")
        bank = root / ".harness" / "memory" / "bank" / "04-decisions.md"
        bank.write_text(bank.read_text() + "\n### ADR-004: Ship prices in cents\n\n**Status:** active\n")
        self.run_hook(thc.SESSION_HOOK, dict(start, session_id="c"))
        self.assertEqual(self.doctor_calls(), first + 1, "a bank change runs it again")
        commit_all(root)
        self.run_hook(thc.SESSION_HOOK, dict(start, session_id="d"))
        self.assertEqual(self.doctor_calls(), first + 2, "a new HEAD runs it again")

    def test_cached_result_has_the_same_shape(self):
        root = self.shop()
        generate.setup(root, "session")
        fresh = memory.doctor_cached(self.fb, root)
        self.assertEqual(memory.doctor_cached(self.fb, root), fresh)
        self.assertEqual(fresh, memory.doctor(self.fb, root))


class ReviewAgentsAppend(Sandbox):
    def test_agents_that_append_to_memory_have_edit_and_are_told_to_use_it(self):
        os.symlink(ROOT / "agents", self.shared / "agents")
        specs = review.agent_definitions()
        for name in ("qc-analyst", "security-reviewer"):
            self.assertIn("Edit", specs[name]["tools"], name)
            self.assertIn("Write", specs[name]["tools"], name)
            self.assertNotIn("Bash", specs[name]["tools"], name)
            body = specs[name]["prompt"]
            self.assertIn("with Edit", body, name)
        self.assertIn("Edit(.harness/**)", review.ALLOWED_TOOLS)
