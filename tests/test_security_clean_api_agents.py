"""The security-reviewer, clean-code and api-documenter subagents and their slash commands:
frontmatter that Claude Code will load, commands that hand off to agents that exist, and the
contract text other parts of the harness rely on (severity rule, stamp keys, output files)."""
import re
import subprocess
import sys
import unittest
from pathlib import Path

from helpers import ROOT

AGENTS = ROOT / "agents" / "definitions"
COMMANDS = ROOT / "commands"
KNOWN_TOOLS = {"Read", "Grep", "Glob", "Bash", "Edit", "Write"}
OWN_AGENTS = {
    "security-reviewer": {"Read", "Grep", "Glob", "Bash", "Write", "Edit"},
    "clean-code": {"Read", "Grep", "Glob", "Bash", "Edit"},
    "api-documenter": {"Read", "Grep", "Glob", "Write"},
}
OWN_COMMANDS = {"security": "security-reviewer", "clean": "clean-code", "api-docs": "api-documenter"}


def frontmatter(path):
    text = path.read_text(encoding="utf-8")
    m = re.match(r"---\n(.*?)\n---\n(.*)", text, re.S)
    if not m:
        raise AssertionError("%s has no frontmatter block" % path.name)
    fields = {}
    for line in m.group(1).splitlines():
        key, sep, value = line.partition(":")
        if not sep:
            raise AssertionError("%s: frontmatter line without a key: %r" % (path.name, line))
        fields[key.strip()] = value.strip()
    return fields, m.group(2)


def flat(text):
    return " ".join(text.split())


class AgentFrontmatter(unittest.TestCase):
    def test_own_agents_load_with_the_agreed_tools(self):
        for name, tools in OWN_AGENTS.items():
            fields, body = frontmatter(AGENTS / (name + ".md"))
            self.assertEqual(fields.get("name"), name)
            self.assertIn(fields.get("model"), {"opus", "sonnet", "haiku"}, name)
            self.assertEqual({t.strip() for t in fields.get("tools", "").split(",")}, tools, name)
            self.assertTrue(body.strip(), name)

    def test_descriptions_are_short_enough_for_the_session_budget(self):
        paths = [AGENTS / (n + ".md") for n in OWN_AGENTS] + [COMMANDS / (n + ".md") for n in OWN_COMMANDS]
        for path in paths:
            desc = frontmatter(path)[0].get("description", "")
            self.assertTrue(desc, path.name)
            self.assertLess(len(desc), 200, path.name)

    def test_frontmatter_values_are_plain_yaml_scalars(self):
        # A ": " or leading YAML indicator inside an unquoted value makes the whole block
        # unparseable, and Claude Code then drops the agent or command without a message.
        paths = [AGENTS / (n + ".md") for n in OWN_AGENTS] + [COMMANDS / (n + ".md") for n in OWN_COMMANDS]
        for path in paths:
            for key, value in frontmatter(path)[0].items():
                self.assertNotIn(": ", value, "%s %s" % (path.name, key))
                self.assertNotIn(" #", value, "%s %s" % (path.name, key))
            desc = frontmatter(path)[0].get("description", "")
            self.assertTrue(desc and desc[0] not in "[{&*!|>'\"%@`", path.name)

    def test_every_agent_names_only_known_tools(self):
        for path in sorted(AGENTS.glob("*.md")):
            fields, _ = frontmatter(path)
            self.assertEqual(fields.get("name"), path.stem)
            tools = {t.strip() for t in fields.get("tools", "").split(",")}
            self.assertLessEqual(tools, KNOWN_TOOLS, path.name)


class Commands(unittest.TestCase):
    def test_own_commands_hand_off_to_their_agent(self):
        for cmd, agent in OWN_COMMANDS.items():
            fields, body = frontmatter(COMMANDS / (cmd + ".md"))
            self.assertIn("argument-hint", fields, cmd)
            self.assertIn("Use the %s subagent" % agent, body, cmd)
            self.assertIn("$ARGUMENTS", body, cmd)

    def test_every_named_subagent_exists(self):
        for path in sorted(COMMANDS.glob("*.md")):
            _, body = frontmatter(path)
            for agent in re.findall(r"\b[Tt]he ([a-z][a-z-]*) subagent\b", body):
                self.assertTrue((AGENTS / (agent + ".md")).is_file(), "%s names %s" % (path.name, agent))


class SecurityReviewer(unittest.TestCase):
    def setUp(self):
        self.body = flat(frontmatter(AGENTS / "security-reviewer.md")[1])

    def test_severity_calibration_rule(self):
        for level in ("critical:", "high:", "medium:", "low:", "info:"):
            self.assertIn(level, self.body)
        self.assertIn("high and critical block the commit", self.body)
        self.assertIn("Use high or critical only for an exploitable issue", self.body)
        self.assertIn("use medium at most", self.body)

    def test_stamp_format_keys(self):
        self.assertIn(".harness/reviews/<fingerprint>.json", self.body)
        self.assertIn("git diff --cached --binary --no-color --no-ext-diff", self.body)
        for key in ('"version": 1', '"fingerprint"', '"created"', '"qc"', '"counts"', '"pass"', '"fail"', '"rare"',
                    '"security"', '"status"', '"report"', '"findings"', '"id"', '"severity"', '"title"',
                    '"file"', '"line"'):
            self.assertIn(key, self.body)
        self.assertIn("ISO-8601 UTC", self.body)
        for status in ("`open`", "`fixed`", "`accepted`"):
            self.assertIn(status, self.body)
        self.assertIn("replace only the `security` key", self.body, "the QC part of a stamp is kept")

    def test_report_threat_model_and_finding_fields(self):
        self.assertIn(".harness/security/<YYYY-MM-DD>-<slug>.md", self.body)
        self.assertIn(".harness/profile.md", self.body)
        for field in ("id:", "severity, with a one-line justification", "file and line", "exploit:", "fix:"):
            self.assertIn(field, self.body)
        self.assertIn("~/.ai-rules/bin/check-deps", self.body)
        self.assertIn("dependency audit skipped", self.body)
        self.assertIn("errors file", self.body)


class CleanCode(unittest.TestCase):
    def test_behaviour_guard(self):
        body = flat(frontmatter(AGENTS / "clean-code.md")[1])
        self.assertIn("Run the same test command", body)
        self.assertIn("undo the edit", body)
        self.assertIn("Never edit a file outside the scope", body)
        self.assertIn("Never undo with `git checkout`", body, "a revert must not discard the user's own edits")
        self.assertIn("No path given: only files changed", body)


class ApiDocumenter(unittest.TestCase):
    def test_names_the_four_output_files(self):
        body = flat(frontmatter(AGENTS / "api-documenter.md")[1])
        for out in (".harness/api/openapi.yaml", ".harness/api/endpoints/<group>.md", ".harness/api/types.ts",
                    ".harness/api/CHANGELOG.md"):
            self.assertIn(out, body)
        self.assertIn("OpenAPI 3.1", body)
        self.assertIn("inferred, confirm", body)
        self.assertIn("sequenceDiagram", body)


class Hygiene(unittest.TestCase):
    def test_files_pass_the_hygiene_scanner(self):
        paths = [str(AGENTS / (n + ".md")) for n in OWN_AGENTS] + [str(COMMANDS / (n + ".md")) for n in OWN_COMMANDS]
        r = subprocess.run([sys.executable, str(ROOT / "bin" / "content-hygiene"), "--quiet"] + paths,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for path in paths:
            self.assertTrue(Path(path).read_bytes().isascii(), path)


if __name__ == "__main__":
    unittest.main()
