"""The architect, the QC analyst, their slash commands and the rare-case catalogue skill."""
import glob
import json
import re
import subprocess
import sys
import unittest
from pathlib import Path

from helpers import ROOT

AGENTS = ROOT / "agents" / "definitions"
COMMANDS = ROOT / "commands"
SKILL = ROOT / "skills" / "rare-case-catalogue"
# Claude Code tool names an agent definition may list.
KNOWN_TOOLS = {"Read", "Grep", "Glob", "Bash", "Write", "Edit", "NotebookEdit", "WebFetch", "WebSearch"}
DESCRIPTION_MAX = 200
SKILL_MD_MAX = 2500           # SKILL.md counts toward every session; the cases live in reference/
REFERENCE_MAX = 12000
OUR_COMMANDS = {"architecture": "architect", "harness-design": "architect", "scope": "architect",
                "explain-architecture": "architect", "qc": "qc-analyst"}
CATEGORIES = ("network", "payments", "device", "concurrency", "data", "scale", "field")


def frontmatter(path):
    text = path.read_text(encoding="utf-8")
    m = re.match(r"---\n(.*?)\n---\n", text, re.S)
    if not m:
        return {}, text
    fields = dict(line.split(":", 1) for line in m.group(1).splitlines() if ":" in line)
    return {k.strip(): v.strip() for k, v in fields.items()}, text[m.end():]


def tokens(text):
    return (len(text) + 3) // 4


class AgentDefinitions(unittest.TestCase):
    def check(self, name, tools):
        meta, body = frontmatter(AGENTS / (name + ".md"))
        self.assertEqual(meta.get("name"), name)
        self.assertTrue(meta.get("description"))
        self.assertLess(len(meta["description"]), DESCRIPTION_MAX)
        listed = [t.strip() for t in meta.get("tools", "").split(",")]
        self.assertEqual(listed, tools)
        self.assertLessEqual(set(listed), KNOWN_TOOLS)
        self.assertIn(meta.get("model"), {"opus", "sonnet", "haiku"})
        return body

    def test_architect_frontmatter_and_phases(self):
        body = self.check("architect", ["Read", "Grep", "Glob", "Write", "Edit"])
        for needle in (".harness/profile.md", ".harness/memory/bank/04-decisions.md",
                       ".harness/architecture/overview.md", "prototype | mvp | growth | scale",
                       "(stated)", "(inferred from:", "Checkpoint", "Groundwork now", "Do not build yet",
                       "A, B, C and D", "wait for the user's pick", "Mermaid", "no longer fits at"):
            self.assertIn(needle, body)
        for field in ("Problem it solves", "Pros", "Cons", "Cost", "Operational load",
                      "When it breaks at this project's scale", "Lock-in", "Team fit"):
            self.assertIn("- " + field, body)
        for topic in ("PCI DSS", "GDPR", "HIPAA", "offline", "regions", "budget", "latency"):
            self.assertIn(topic, body)
        self.assertIn("never write source code", body)

    def test_qc_analyst_frontmatter(self):
        self.check("qc-analyst", ["Read", "Grep", "Glob", "Bash", "Write", "Edit"])

    def test_qc_analyst_states_pass_fail_rare_order(self):
        _, body = frontmatter(AGENTS / "qc-analyst.md")
        order = re.search(r"ALWAYS list pass cases first, then fail and error cases, then rare cases", body)
        self.assertTrue(order, "the fixed case order is not stated")
        self.assertIn("Pass cases, Fail and error cases, Rare cases", body, "report sections in another order")
        ids = [body.index(i) for i in ("`P1, P2...`", "`F1, F2...`", "`R1, R2...`")]
        self.assertEqual(ids, sorted(ids))

    def test_qc_analyst_report_paths_and_stamp_counts(self):
        _, body = frontmatter(AGENTS / "qc-analyst.md")
        self.assertIn(".harness/qc/<YYYY-MM-DD>-<slug>.md", body)
        self.assertIn("rare-case-catalogue", body)
        self.assertIn("tester agent", body)
        self.assertIn("Manual checklist", body)
        line = next(l for l in body.splitlines() if l.startswith('{"status"'))
        qc = json.loads(line)
        self.assertEqual(set(qc), {"status", "report", "counts"})
        self.assertEqual(qc["status"], "done")
        self.assertEqual(set(qc["counts"]), {"pass", "fail", "rare"})
        self.assertTrue(qc["report"].startswith(".harness/qc/"))


class Commands(unittest.TestCase):
    def test_each_command_names_an_existing_agent(self):
        for name, agent in OUR_COMMANDS.items():
            meta, body = frontmatter(COMMANDS / (name + ".md"))
            self.assertTrue(meta.get("description"), name)
            self.assertLess(len(meta["description"]), DESCRIPTION_MAX, name)
            named = re.findall(r"Use the ([a-z][a-z-]*) subagent", body)
            self.assertEqual(named, [agent], name)
            self.assertTrue((AGENTS / (agent + ".md")).is_file(), name)
            self.assertIn("$ARGUMENTS", body, name)

    def test_architecture_points_at_the_design_flow(self):
        _, body = frontmatter(COMMANDS / "architecture.md")
        self.assertIn("design mode", body)
        self.assertIn("/harness-design", body)

    def test_qc_hands_automatable_cases_to_the_tester(self):
        _, body = frontmatter(COMMANDS / "qc.md")
        self.assertIn("tester subagent", body)
        self.assertTrue((AGENTS / "tester.md").is_file())


class RareCaseCatalogue(unittest.TestCase):
    def test_skill_frontmatter_and_size(self):
        path = SKILL / "SKILL.md"
        self.assertTrue(path.is_file())
        meta, body = frontmatter(path)
        self.assertEqual(meta.get("name"), "rare-case-catalogue")
        self.assertLess(len(meta.get("description", "")), DESCRIPTION_MAX)
        self.assertLess(len(path.read_text(encoding="utf-8")), SKILL_MD_MAX)
        for category in CATEGORIES:
            self.assertIn("reference/%s.md" % category, body)

    def test_every_case_has_the_four_fields(self):
        for category in CATEGORIES:
            path = SKILL / "reference" / (category + ".md")
            text = path.read_text(encoding="utf-8")
            self.assertLess(len(text), REFERENCE_MAX, category)
            cases = re.split(r"(?m)^### ", text)[1:]
            if category != "field":
                self.assertGreaterEqual(len(cases), 5, category)
            for case in cases:
                title = case.splitlines()[0]
                for field in ("- Trigger:", "- Symptom:", "- Reproduce:", "- Expected:"):
                    self.assertIn(field, case, "%s: %s" % (category, title))

    def test_required_cases_are_present(self):
        wanted = {
            "network": ["Band switch", "Access-point roaming", "Wi-Fi to cellular", "Address change mid-request",
                        "Half-open socket", "Edge-of-range flapping", "High latency, jitter and loss",
                        "Captive portal", "DNS change", "TLS re-handshake",
                        "Timeout after the server processed the request", "Retries without idempotency"],
            "payments": ["Double charge on retry", "Timeout after charge", "Reversal", "Offline queue replay",
                         "Duplicate submit", "Card removed mid-transaction"],
            "device": ["Sleep and doze", "Low battery", "Wrong clock", "Storage full", "App killed and restored",
                       "OS permission revoked"],
            "concurrency": ["Race", "Double tap", "Two tabs", "Stale cache", "Lost update"],
            "data": ["Unicode", "Huge payloads", "Empty, missing and null", "Time zones and daylight saving",
                     "Precision and rounding"],
        }
        for category, titles in wanted.items():
            headings = re.findall(r"(?m)^### (.+)$", (SKILL / "reference" / (category + ".md")).read_text(encoding="utf-8"))
            for title in titles:
                self.assertTrue(any(h.startswith(title) for h in headings), "%s: %s" % (category, title))


class Hygiene(unittest.TestCase):
    FILES = ([AGENTS / "architect.md", AGENTS / "qc-analyst.md"]
             + [COMMANDS / (n + ".md") for n in OUR_COMMANDS]
             + [SKILL / "SKILL.md"] + [SKILL / "reference" / (c + ".md") for c in CATEGORIES])

    def test_plain_ascii_and_no_hard_hygiene_findings(self):
        for path in self.FILES:
            path.read_bytes().decode("ascii")
        result = subprocess.run([sys.executable, str(ROOT / "bin" / "content-hygiene"), "--quiet"]
                                + [str(p) for p in self.FILES], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_descriptions_fit_the_session_budget(self):
        # harness doctor sums these from the installed copies; the repo's own share must fit on its own.
        cap = json.loads((ROOT / "config" / "harness-budgets.json").read_text(encoding="utf-8"))["session"]["descriptions"]
        total = 0
        for pattern in ("skills/*/SKILL.md", "agents/definitions/*.md", "commands/*.md"):
            for path in glob.glob(str(ROOT / pattern)):
                text = Path(path).read_text(encoding="utf-8")
                m = re.search(r"^description:\s*(.+)$", text, re.M)
                total += tokens(m.group(1)) if m else 0
        self.assertLessEqual(total, cap)


if __name__ == "__main__":
    unittest.main()
