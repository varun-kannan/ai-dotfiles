"""Model choice per conversation: what the loader advises and when the prompt hook says it."""
import importlib.util
import json
import os

from helpers import ROOT, Sandbox, make
from test_hooks import HARD, PROMPT_HOOK, SIMPLE, HookCase

from engine import decide

REFACTOR = "refactor the payment module and its tests"
ROUTING_KEYS = {"ts", "harness", "prompt_chars", "project", "model", "suggested", "pointer"}
DECISION_KEYS = {"id", "ts", "q", "answer", "explored", "p", "p_raw", "probabilities", "concentration", "threshold",
                 "reasons", "backend", "ms", "signals", "ctx"}
MODEL_QUESTIONS = ("model_suggestion_useful", "subagent_model_useful")


def load_cm():
    spec = importlib.util.spec_from_file_location("context_manager_t", str(ROOT / "bin" / "context-manager.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


CM = load_cm()


class Advice(Sandbox):
    def test_task_types(self):
        cases = {
            SIMPLE: ("small_edit", "fast"),
            HARD: ("design", "frontier"),
            "fix the typo in the readme": ("small_edit", "fast"),
            "why is the database migration failing?": ("debugging", "standard"),
            "what does this function return": ("question", "fast"),
            REFACTOR: ("refactor", "standard"),
            "update the readme and the changelog for the release": ("docs", "standard"),
            "track down the intermittent race in the queue worker": ("debugging", "frontier"),
            "fix the race in the worker pool": ("debugging", "frontier"),
            "find the root cause of the crash": ("debugging", "frontier"),
        }
        for prompt, (kind, tier) in cases.items():
            advice = CM.model_advice(prompt)
            self.assertEqual((advice["task"], advice["tier"]), (kind, tier), prompt)
        self.assertIsNone(CM.model_advice("```\ndef f(): return 1\n```\nthat one"), "no task word, no advice")

    def test_model_ids_come_from_the_budget_tiers(self):
        budgets = json.loads((ROOT / "config" / "harness-budgets.json").read_text())
        for prompt, tier in ((SIMPLE, "fast"), (REFACTOR, "standard"), (HARD, "frontier")):
            self.assertEqual(CM.model_advice(prompt)["model"], budgets["tiers"][tier]["model"])

    def test_effort_follows_the_task_and_rises_with_it(self):
        self.assertEqual(CM.model_advice(SIMPLE)["effort"], "low")
        self.assertEqual(CM.model_advice(REFACTOR)["effort"], "medium")
        self.assertEqual(CM.model_advice(HARD)["effort"], "high")
        self.assertEqual(CM.model_advice("refactor src/a.py, src/b.py and lib/c.ts")["effort"], "high")

    def test_files_touched_moves_a_task_up(self):
        self.assertEqual(CM.files_touched("update src/a.py, src/b.py and lib/c.ts"), 3)
        self.assertEqual(CM.files_touched("see https://example.com/a/b and e.g. this"), 0)
        self.assertEqual(CM.model_advice("rename foo to bar across the codebase")["tier"], "standard")
        self.assertEqual(CM.model_advice("rename foo to bar")["tier"], "fast")

    def test_profile_stage_raises_complexity(self):
        tiers = {}
        for stage in ("prototype", "mvp", "growth", "scale"):
            proj = make(self.docs / stage, {".harness/profile.md": "# Profile\n\nPurpose: a shop.\n\nStage: %s\n" % stage})
            advice = CM.model_advice(REFACTOR, proj)
            self.assertEqual(advice["stage"], stage)
            tiers[stage] = advice["tier"]
        self.assertEqual(tiers, {"prototype": "standard", "mvp": "standard", "growth": "frontier", "scale": "frontier"})
        self.assertEqual(CM.model_advice("fix the typo in the readme", self.docs / "scale")["tier"], "fast",
                         "a small edit stays small in any project")
        self.assertEqual(CM.model_advice(REFACTOR, self.docs / "scale", use_project=False)["tier"], "standard",
                         "a profile the engine does not own is ignored")

    def test_stage_formats(self):
        for i, (text, want) in enumerate((("## Stage\n\nscale\n", "scale"), ("- **Stage:** MVP, moving to growth\n", "mvp"),
                                          ("Stage: unknown\n\nGrowth plan: later\n", None), ("No stage here.\n", None),
                                          ("# Purpose\n\nChanges are staged weekly.\n", None))):
            proj = make(self.tmp / ("p%d" % i), {".harness/profile.md": text})
            self.assertEqual(CM.project_stage(proj), want, text)

    def test_large_bank_raises_complexity_and_odd_files_are_safe(self):
        proj = make(self.docs / "banked", {".harness/memory/bank/01-a.md": "x" * 80_000})
        self.assertEqual(CM.model_advice(REFACTOR, proj)["tier"], "frontier")
        small = make(self.docs / "small", {".harness/memory/bank/01-a.md": "x" * 100})
        self.assertEqual(CM.model_advice(REFACTOR, small)["tier"], "standard")
        linked = make(self.docs / "linked", {".harness/memory/x": ""})
        os.symlink(proj / ".harness" / "memory" / "bank", linked / ".harness" / "memory" / "bank")
        self.assertEqual(CM.bank_bytes(linked), 0, "a symlinked bank is not read")
        fifo = make(self.docs / "fifo", {".harness/x": ""})
        os.mkfifo(fifo / ".harness" / "profile.md")
        self.assertIsNone(CM.project_stage(fifo), "a FIFO profile does not hang")

    def test_delegation(self):
        for prompt in ("use the tester agent to fix the flaky tests", "have a subagent update the docs",
                       "run code-reviewer on this diff", "spawn sub-agents for each module"):
            self.assertTrue(CM.delegates(prompt), prompt)
        for prompt in ("the tester said the login fails", "plan the agent protocol", REFACTOR):
            self.assertFalse(CM.delegates(prompt), prompt)


class OncePerConversation(HookCase):
    def setUp(self):
        super().setUp()
        self.prompt("yes", session="warm")              # delivers the block, so later prompts can carry notes

    def note(self, text, session, model):
        payload = {"prompt": text, "cwd": str(self.proj), "session_id": session, "transcript_path": self.transcript(model)}
        out = self.run_hook(PROMPT_HOOK, payload) or {}
        return out.get("systemMessage")

    def model_rows(self, session):
        return [r for r in decide.read_log("decisions") if r["q"] in MODEL_QUESTIONS and r["ctx"].get("session") == session]

    def test_one_note_per_conversation(self):
        first = self.note(SIMPLE, "a", "claude-opus-5-5")
        self.assertIn("/model claude-haiku-5-5", first)
        self.assertIn("effort low", first)
        self.assertNotIn("\n", first, "one line")
        self.assertIsNone(self.note(REFACTOR, "a", "claude-opus-5-5"), "a second kind of task gets nothing once noted")
        self.assertIsNone(self.note(HARD, "a", "claude-haiku-5-5"))

    def test_sharp_change_while_young_and_not_after(self):
        self.assertIsNone(self.note(REFACTOR, "b", "claude-sonnet-5-5"), "the model fits the first task")
        self.assertIn("may struggle", self.note(HARD, "b", "claude-sonnet-5-5"), "second prompt, the task moved up")
        for _ in range(3):
            self.assertIsNone(self.note(REFACTOR, "c", "claude-sonnet-5-5"))
        self.assertIsNone(self.note(HARD, "c", "claude-sonnet-5-5"), "fourth prompt: too late to change models")
        self.assertEqual(self.model_rows("c"), [], "nothing was asked")

    def test_same_task_again_is_not_a_change(self):
        self.assertIsNone(self.note(REFACTOR, "d", "claude-sonnet-5-5"))
        self.assertIsNone(self.note(REFACTOR + " again", "d", "claude-haiku-5-5"),
                          "the tier the task needs did not move, so the second prompt says nothing")

    def test_no_cheaper_suggestion_late(self):
        for _ in range(3):
            self.assertIsNone(self.note(HARD, "e", "claude-opus-5-5"))
        self.assertIsNone(self.note(SIMPLE, "e", "claude-opus-5-5"))
        self.assertIsNone(self.note("have a subagent format the fixtures and sort the keys", "e", "claude-opus-5-5"),
                          "not even for a subagent")
        self.assertEqual(self.model_rows("e"), [])

    def test_subagent_boundary_allowed(self):
        self.assertIn("may struggle", self.note(HARD, "f", "claude-haiku-5-5"))
        for _ in range(3):
            self.assertIsNone(self.note(REFACTOR, "f", "claude-haiku-5-5"))
        delegate = "ask the architect agent to design the architecture and compare strategy options"
        text = self.note(delegate, "f", "claude-haiku-5-5")
        self.assertIn("subagent", text)
        self.assertIn("model: opus", text)
        self.assertIsNone(self.note(delegate, "f", "claude-haiku-5-5"), "the same subagent suggestion is not repeated")
        early = self.note("have a subagent format the fixtures and sort the keys", "g", "claude-opus-5-5")
        self.assertIn("model: haiku", early, "a cheaper subagent is fine while the conversation is young")

    def test_profile_stage_raises_the_suggestion(self):
        scale = make(self.docs / "bigshop", {"package.json": "{}", ".harness/profile.md": "# Profile\n\nStage: scale\n"})
        proto = make(self.docs / "toyshop", {"package.json": "{}", ".harness/profile.md": "# Profile\n\nStage: prototype\n"})
        for proj in (scale, proto):
            self.run_hook(PROMPT_HOOK, {"prompt": "yes", "cwd": str(proj), "session_id": "warm-" + proj.name})
        payload = {"prompt": REFACTOR, "cwd": str(scale), "session_id": "h1", "transcript_path": self.transcript("claude-sonnet-5-5")}
        out = self.run_hook(PROMPT_HOOK, payload)
        self.assertIn("/model claude-opus-5-5", out["systemMessage"])
        self.assertIn("scale-stage project", out["systemMessage"])
        payload = dict(payload, cwd=str(proto), session_id="h2")
        self.assertNotIn("systemMessage", self.run_hook(PROMPT_HOOK, payload) or {})

    def test_router_off_silences_it(self):
        (self.shared / "router.off").write_text("")
        self.assertIsNone(self.note(SIMPLE, "i", "claude-opus-5-5"))
        os.remove(self.shared / "router.off")
        payload = {"prompt": SIMPLE, "cwd": str(self.proj), "session_id": "j", "transcript_path": self.transcript("claude-opus-5-5")}
        self.assertIsNone(self.run_hook(PROMPT_HOOK, payload, env={"AI_ROUTER_OFF": "1"}))
        self.assertEqual(self.model_rows("i") + self.model_rows("j"), [])
        self.assertIn("/model claude-haiku-5-5", self.note(SIMPLE, "k", "claude-opus-5-5"), "back on once removed")

    def test_logging_unchanged_in_shape(self):
        self.note(SIMPLE, "l", "claude-opus-5-5")
        row = json.loads((self.shared / "logs" / "routing.jsonl").read_text().splitlines()[-1])
        self.assertEqual(set(row), ROUTING_KEYS)
        self.assertIs(row["suggested"], True)
        self.assertEqual(row["model"], "claude-opus-5-5")
        rows = self.model_rows("l")
        self.assertEqual(len(rows), 1)
        self.assertEqual(set(rows[0]), DECISION_KEYS)
        self.assertEqual(set(rows[0]["ctx"]), {"session", "transcript", "suggested"})
        self.assertEqual(rows[0]["ctx"]["suggested"], "claude-haiku-5-5", "the outcome labeller reads this")
        self.assertTrue(all(isinstance(v, (int, float)) for v in rows[0]["signals"].values()))
