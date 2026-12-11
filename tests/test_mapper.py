"""The context mapper: index build, incremental rebuild, query, budget, session dedupe, shadow
logging, live mode, outcome labelling and evaluation, speed, and the hook and CLI around it."""
import json
import os
import random
import subprocess
import sys
import time

from helpers import ROOT, Sandbox, make, trusted_repo
from test_hooks import HookCase

from engine import context, decide, mapper

HARNESS = ROOT / "bin" / "harness"
DECISIONS = ".harness/memory/bank/04-decisions.md"

PROJECT = {
    ".harness/context.md": "# Project context\n\nAlways loaded; the mapper leaves it out.\n",
    ".harness/profile.md": """# Profile

## Purpose
Shopfront sells refurbished cameras online. It replaces a spreadsheet and email process.

## Stage
mvp: forty paying customers and one developer.

## Scale and growth plan
Target two thousand orders a month by next summer. The order pipeline stays on one database until then.
""",
    ".harness/memory/memory-index.md": "# Memory index\n\n- 04-decisions.md\n",
    ".harness/memory/bank/01-product.md": """# Product

## Customers
Hobby photographers who buy used lenses. Most buy on mobile, so pages must stay light.

## Returns policy
Thirty day returns on every camera body; lenses are final sale.
""",
    ".harness/memory/bank/02-structure.md": """# Structure

## Layout
The storefront lives in `src/web/` and the API in `src/api/`. Shared types are in `src/types.ts`.

## Background jobs
Image resizing runs in `src/workers/resize.ts` through `ResizeQueue`; never resize in a request.
""",
    DECISIONS: """# Decisions

## 2026-03-01 Use Postgres for orders
We chose Postgres over DynamoDB because orders need multi-row transactions. The schema is in
`src/db/orders.sql` and access goes through `OrderRepository`.

## 2026-04-11 Stripe for payments
Payments go through Stripe Checkout. Webhooks land in `src/payments/webhook.ts` and must be idempotent.

## 2026-05-20 No ORM
Queries are plain SQL with parameters. An ORM hid two N+1 problems in the prototype.
""",
    ".harness/memory/bank/05-errors.md": """# Errors and pitfalls

## Webhook retries double-charge
Stripe retries a webhook on any non-2xx reply. Store the event id first, then act.

## Timezone in reports
Reports grouped by day used server time. Always convert to the shop's zone before grouping.
""",
    ".harness/memory/features/checkout.md": """# Checkout

Checkout collects the shipping address, creates a Stripe session and waits for the webhook.

## Steps
1. Validate the cart against stock.
2. Create the order as pending in `src/api/orders.ts`.
3. Redirect to Stripe; the webhook marks the order paid.
""",
    ".harness/memory/features/search.md": """# Search

Search uses Postgres full text over title and brand. Results are cached for five minutes.
""",
    ".harness/architecture/overview.md": """# Architecture

## Components
A server-rendered storefront, a JSON API and one worker process share a Postgres database.

## Data flow
Orders move from pending to paid to shipped. Only the webhook handler moves an order to paid.
""",
    ".harness/api/orders.md": """# Orders API

## POST /api/orders
Creates a pending order from a cart. Body: cart id and shipping address. Returns the order id.

## GET /api/orders/:id
Returns one order with its lines and status. Customers see only their own orders.
""",
    ".claude/rules/api.md": """---
paths:
  - "src/api/**"
---
""" + context.RULE_MARK + """

# Api

Relevant project notes:
- Validate every request body at the handler; the API in src/api/ returns JSON errors only.
""",
    ".claude/rules/style.md": "# My style\n\nTabs, not spaces. This is the user's own rule file.\n",
}


def project(path, extra=None):
    files = dict(PROJECT)
    files.update(extra or {})
    return make(path, files)


def by_heading(cards):
    return {c["heading"]: c for c in cards}


def cards_of(root):
    return json.loads((root / ".harness" / "index" / "cards.json").read_text())


class Build(Sandbox):
    def setUp(self):
        super().setUp()
        self.root = project(self.tmp / "shop")

    def test_cards_cover_every_kind_with_summary_paths_and_tokens(self):
        stats = mapper.build(self.root)
        self.assertTrue(stats["built"] and stats["written"])
        doc = cards_of(self.root)
        cards = doc["cards"]
        kinds = {c["kind"] for c in cards}
        self.assertEqual(kinds, {"profile", "bank", "decision", "errors", "feature", "architecture", "api", "area"})
        files = {c["file"] for c in cards}
        self.assertNotIn(".harness/context.md", files, "the always-loaded index is not a chunk")
        self.assertNotIn(".harness/memory/memory-index.md", files)
        self.assertNotIn(".claude/rules/style.md", files, "only generated area rules are indexed")
        h = by_heading(cards)
        pg = h["2026-03-01 Use Postgres for orders"]
        self.assertEqual(pg["kind"], "decision")
        self.assertEqual(pg["summary"], "We chose Postgres over DynamoDB because orders need multi-row transactions.")
        self.assertIn("src/db/orders.sql", pg["paths"])
        self.assertIn("OrderRepository", pg["symbols"])
        self.assertIn("postgr", pg["keywords"])
        section = "\n".join(PROJECT[DECISIONS].splitlines()[pg["line"] - 1:pg["end"]])
        self.assertEqual(pg["tokens"], (len(section) + 3) // 4, "token estimate is chars/4")
        self.assertIn("GET /api/orders/:id", h)
        self.assertIn("POST /api/orders", h)
        checkout = [c for c in cards if c["file"].endswith("features/checkout.md")]
        self.assertEqual(len(checkout), 1, "a feature page is one card")
        self.assertEqual(checkout[0]["heading"], "Checkout")
        area = h["Api"]
        self.assertEqual(area["kind"], "area")
        self.assertEqual(area["paths"][0], "src/api/**", "the rule's path globs come first")
        self.assertEqual(len({c["id"] for c in cards}), len(cards))
        for c in cards:
            self.assertEqual(doc["files"][c["file"]]["kind"], c["kind"])
            self.assertEqual(len(doc["files"][c["file"]]["sha256"]), 64)

    def test_index_files_and_gitignore(self):
        mapper.build(self.root)
        index = self.root / ".harness" / "index"
        self.assertEqual((index / ".gitignore").read_text(), "*\n")
        terms = json.loads((index / "terms.json").read_text())
        doc = cards_of(self.root)
        self.assertEqual(terms["stamp"], doc["stamp"])
        self.assertEqual(terms["n"], len(doc["cards"]))
        self.assertIn("postgr", terms["postings"])
        self.assertIsNotNone(mapper.load(self.root))
        terms["stamp"] = "other"
        (index / "terms.json").write_text(json.dumps(terms))
        self.assertIsNone(mapper.load(self.root), "a half-written pair is not used")
        self.assertTrue(mapper.build(self.root)["written"], "and the next build repairs it")
        self.assertIsNotNone(mapper.load(self.root))

    def test_rebuild_rereads_only_changed_files(self):
        mapper.build(self.root)
        before = by_heading(cards_of(self.root)["cards"])
        again = mapper.build(self.root)
        self.assertEqual((again["written"], again["reindexed"]), (False, 0))
        path = self.root / DECISIONS
        path.write_text(PROJECT[DECISIONS] + "\n## 2026-06-02 Keep one worker\nOne worker process is enough until the "
                        "queue backs up.\n")
        stats = mapper.build(self.root)
        self.assertEqual((stats["written"], stats["reindexed"]), (True, 1))
        after = by_heading(cards_of(self.root)["cards"])
        self.assertIn("2026-06-02 Keep one worker", after)
        for heading in ("Customers", "Components", "2026-03-01 Use Postgres for orders"):
            self.assertEqual(after[heading]["id"], before[heading]["id"], "ids stay stable across a rebuild")
        st = path.stat()
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
        touched = mapper.build(self.root)
        self.assertEqual((touched["written"], touched["reindexed"]), (True, 0), "same hash: cards reused, mtime noted")
        self.assertFalse(mapper.build(self.root)["written"])

    def test_removed_file_drops_its_cards(self):
        mapper.build(self.root)
        (self.root / ".harness/memory/features/search.md").unlink()
        stats = mapper.build(self.root)
        self.assertEqual(stats["removed"], 1)
        self.assertNotIn("Search", by_heading(cards_of(self.root)["cards"]))

    def test_symlinked_source_and_index_folder_are_refused(self):
        outside = make(self.tmp / "outside", {"secret.md": "# Secret\n\nThe production password is hunter2.\n"})
        os.symlink(outside / "secret.md", self.root / ".harness/memory/bank/06-secret.md")
        os.symlink(outside, self.root / ".harness/architecture/linked")
        mapper.build(self.root)
        text = (self.root / ".harness/index/cards.json").read_text()
        self.assertNotIn("hunter2", text)
        self.assertNotIn("Secret", text)
        other = project(self.tmp / "other")
        os.symlink(outside, other / ".harness" / "index")
        stats = mapper.build(other)
        self.assertFalse(stats["built"])
        self.assertEqual(sorted(p.name for p in outside.iterdir()), ["secret.md"], "nothing written through the link")

    def test_damaged_index_is_rebuilt(self):
        mapper.build(self.root)
        path = self.root / ".harness/index/cards.json"
        doc = json.loads(path.read_text())
        doc["cards"][0] = {"id": 5, "file": doc["cards"][0]["file"]}
        path.write_text(json.dumps(doc))
        stats = mapper.build(self.root)
        self.assertEqual((stats["written"], stats["reindexed"]), (True, 1), "only the file with the bad card is re-read")
        self.assertTrue(all(mapper._valid(c) for c in cards_of(self.root)["cards"]))
        path.write_text("{not json")
        self.assertEqual(mapper.build(self.root)["cards"], stats["cards"])
        self.assertIsNotNone(mapper.load(self.root))

    def test_no_harness_folder_builds_nothing(self):
        bare = make(self.tmp / "bare", {"README.md": "# x\n"})
        self.assertFalse(mapper.build(bare)["built"])
        self.assertFalse((bare / ".harness").exists())
        self.assertEqual(mapper.query(bare, "anything at all")["chunks"], [])


class Query(Sandbox):
    def setUp(self):
        super().setUp()
        self.root = project(self.tmp / "shop")
        mapper.build(self.root)

    def headings(self, result):
        return [c["heading"] for c in result["chunks"]]

    def test_ranking_puts_the_matching_decision_first(self):
        r = mapper.query(self.root, "why did we pick postgres instead of dynamodb for the orders table")
        self.assertEqual(self.headings(r)[0], "2026-03-01 Use Postgres for orders")
        r = mapper.query(self.root, "stripe keeps retrying the webhook and customers get charged twice")
        self.assertEqual(self.headings(r)[0], "Webhook retries double-charge")
        self.assertIn("2026-04-11 Stripe for payments", self.headings(r))
        self.assertEqual(mapper.query(self.root, "kubernetes helm chart rollout")["chunks"], [], "no match, nothing sent")

    def test_path_and_symbol_in_prompt_and_touched_files_boost(self):
        r = mapper.query(self.root, "refactor src/workers/resize.ts so it is easier to read")
        self.assertEqual(self.headings(r)[0], "Background jobs")
        r = mapper.query(self.root, "rename ResizeQueue to ImageQueue")
        self.assertEqual(self.headings(r)[0], "Background jobs")
        plain = mapper.score(mapper.load(self.root), "add a field to the response")
        boosted = mapper.score(mapper.load(self.root), "add a field to the response", [str(self.root / "src/api/orders.ts")])
        cards = mapper.load(self.root)[0]["cards"]
        area = next(i for i, c in enumerate(cards) if c["kind"] == "area")
        self.assertGreater(boosted.get(area, 0), plain.get(area, 0), "a touched file under the rule's glob raises it")
        r = mapper.query(self.root, "add a field to the response", [str(self.root / "src/api/orders.ts")])
        self.assertIn("Api", self.headings(r))

    def test_learned_kind_weight_changes_order(self):
        prompt = "stripe webhook"
        first = self.headings(mapper.query(self.root, prompt))[0]
        self.assertEqual(first, "Webhook retries double-charge")
        self.write_json(self.shared / "data" / "weights.json",
                        {"context_mapper": {"weights": {"errors": 0.1, "bogus": 9, "decision": "x"}}})
        self.assertEqual(mapper.kind_weights()["errors"], 0.1)
        self.assertNotIn("bogus", mapper.kind_weights())
        self.assertEqual(mapper.kind_weights()["decision"], mapper.DEFAULT_KIND_WEIGHTS["decision"])
        self.assertNotEqual(self.headings(mapper.query(self.root, prompt))[0], first)

    def test_budget_is_respected(self):
        prompt = "orders postgres stripe webhook checkout api"
        full = mapper.query(self.root, prompt)
        self.assertGreater(len(full["chunks"]), 2)
        small = min(c["tokens"] for c in full["chunks"])
        r = mapper.query(self.root, prompt, budget_tokens=small + 1)
        self.assertLessEqual(r["used"], small + 1)
        self.assertEqual(len(r["chunks"]), 1)
        self.assertEqual(sum(c["tokens"] for c in full["chunks"]), full["used"])
        self.assertEqual(mapper.query(self.root, prompt, budget_tokens=5)["chunks"], [], "nothing fits")

    def test_session_dedupe(self):
        prompt = "why did we pick postgres for the orders table"
        first = mapper.query(self.root, prompt, session_id="s1")
        self.assertTrue(first["chunks"])
        second = mapper.query(self.root, prompt, session_id="s1")
        sent = {c["id"] for c in first["chunks"]}
        self.assertFalse(sent & {c["id"] for c in second["chunks"]}, "nothing is sent twice in a session")
        self.assertEqual(second["skipped_sent"], len(sent))
        other = mapper.query(self.root, prompt, session_id="s2")
        self.assertEqual({c["id"] for c in other["chunks"]}, sent)
        self.assertEqual({c["id"] for c in mapper.query(self.root, prompt)["chunks"]}, sent, "no session, no memory")

    def test_stale_chunk_is_skipped(self):
        path = self.root / DECISIONS
        path.write_text(PROJECT[DECISIONS].replace("multi-row", "multi row"))
        r = mapper.query(self.root, "why did we pick postgres instead of dynamodb for the orders table")
        self.assertNotIn(DECISIONS, {c["file"] for c in r["chunks"]})
        self.assertGreaterEqual(r["skipped_stale"], 1)

    def test_inline_only_for_short_high_scoring_chunks(self):
        r = mapper.query(self.root, "stripe retries a webhook on non-2xx, store the event id first, double charge")
        top = r["chunks"][0]
        self.assertEqual(top["heading"], "Webhook retries double-charge")
        self.assertTrue(top["inline"].startswith("## Webhook retries double-charge"))
        self.assertIn("Store the event id first", top["inline"])
        self.assertTrue(all(c["inline"] is None for c in r["chunks"][1:] if c["score"] < 0.75 * top["score"]))
        big = "\n".join("Checkout step %d validates stock and pricing for the cart." % i for i in range(50))
        (self.root / ".harness/memory/features/checkout.md").write_text("# Checkout\n\n" + big + "\n")
        mapper.build(self.root)
        r = mapper.query(self.root, "checkout validates stock and pricing for the cart")
        self.assertEqual(r["chunks"][0]["heading"], "Checkout")
        self.assertIsNone(r["chunks"][0]["inline"], "a long chunk is a pointer only")
        text = mapper.render(r)
        self.assertIn(".harness/memory/features/checkout.md#Checkout", text)

    def test_focus_by_kind_and_area(self):
        r = mapper.focus(self.root, "decisions")
        self.assertEqual(self.headings(r), ["2026-03-01 Use Postgres for orders", "2026-04-11 Stripe for payments",
                                            "2026-05-20 No ORM"])
        r = mapper.focus(self.root, "Api ")
        self.assertEqual(self.headings(r)[:3], ["POST /api/orders", "GET /api/orders/:id", "Api"],
                         "the API docs, then the generated rule for the api area")
        self.assertIn("Layout", self.headings(r), "and notes that mention a path under the area's glob")
        r = mapper.focus(self.root, "errors")
        self.assertEqual({c["kind"] for c in r["chunks"]}, {"errors"})
        r = mapper.focus(self.root, "returns policy for lenses")
        self.assertEqual(self.headings(r)[0], "Returns policy")

    def test_full_lists_every_section_with_size(self):
        text = mapper.render_full(self.root)
        cards = cards_of(self.root)["cards"]
        self.assertEqual(len(text.splitlines()), len(cards) + 1)
        self.assertIn("total: %d sections" % len(cards), text)
        self.assertRegex(text, r"\d+ tok  \.harness/api/orders\.md#POST /api/orders  Creates a pending order")


class Untrusted(Sandbox):
    """Index text is repository text: what reaches Claude or the terminal is cleaned."""

    def setUp(self):
        super().setUp()
        self.root = project(self.tmp / "shop", {
            ".harness/memory/bank/07-notes.md": "# Notes\n\n## Zebra%supdate%s \x1b[31mred\nZebra notes say %shidden%s and "
                                                 "\x07bell here.\n" % (chr(0x202E), chr(0x200B), chr(0xE000), chr(0x2066)),
            ".claude/rules/old.md": "---\npaths:\n  - \"src/old/**\"\n---\n<!-- generated by ai-dotfiles -->\n\n"
                                    "# Old\n\nZebra legacy notes the user wrote by hand.\n"})
        mapper.build(self.root)

    def test_render_and_full_strip_control_format_and_private_characters(self):
        for text in (mapper.render(mapper.query(self.root, "zebra update notes hidden bell")), mapper.render_full(self.root)):
            self.assertIn("Zebra", text)
            for bad in (chr(0x202E), chr(0x200B), "\x1b", chr(0xE000), chr(0x2066), "\x07"):
                self.assertNotIn(bad, text)

    def test_only_rules_with_the_engine_marker_are_indexed(self):
        files = {c["file"] for c in cards_of(self.root)["cards"]}
        self.assertIn(".claude/rules/api.md", files)
        self.assertNotIn(".claude/rules/old.md", files, "no area-rule marker: the user's own, loaded by Claude Code")
        self.assertNotIn(".claude/rules/style.md", files)


class Shadow(Sandbox):
    def setUp(self):
        super().setUp()
        self.root = project(self.tmp / "shop")

    def log_rows(self):
        path = self.shared / "logs" / "mapper.jsonl"
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []

    def test_shadow_logs_ids_scores_tokens_never_prompt_text(self):
        prompt = "zebracorn note: why did we pick postgres instead of dynamodb for the orders table"
        self.assertIsNone(mapper.auto(self.root, prompt, "s1", None), "shadow mode injects nothing")
        raw = (self.shared / "logs" / "mapper.jsonl").read_text()
        self.assertNotIn("zebracorn", raw)
        self.assertNotIn("dynamodb", raw.lower())
        row = self.log_rows()[-1]
        self.assertEqual(row["mode"], "shadow")
        self.assertNotIn("prompt", row)
        self.assertTrue(row["chunks"])
        self.assertEqual(set(row["chunks"][0]), {"id", "file", "kind", "score", "tokens", "inline"})
        self.assertEqual(row["chunks"][0]["file"], DECISIONS)
        self.assertEqual(row["session"], "s1")
        self.assertIsNone(mapper.auto(self.root, prompt, "s1", None))
        self.assertEqual(self.log_rows()[-1]["chunks"], [], "would-send counts as sent for the session")

    def test_live_mode_switch(self):
        prompt = "why did we pick postgres instead of dynamodb for the orders table"
        self.assertFalse(mapper.live(self.root))
        (self.shared / "mapper.live").write_text("")
        self.assertTrue(mapper.live(self.root))
        text = mapper.auto(self.root, prompt, "s1", None)
        self.assertIn(DECISIONS + "#2026-03-01 Use Postgres for orders", text)
        self.assertEqual(self.log_rows()[-1]["mode"], "live")
        (self.root / ".harness" / "config.json").write_text(json.dumps({"mapper": "shadow"}))
        self.assertFalse(mapper.live(self.root), "a project can stay in shadow mode under the global flag")
        self.assertTrue(mapper.live(self.root, use_config=False))
        (self.shared / "mapper.live").unlink()
        (self.root / ".harness" / "config.json").write_text(json.dumps({"mapper": "live"}))
        self.assertTrue(mapper.live(self.root))
        self.assertFalse(mapper.live(self.root, use_config=False), "a config the engine may not trust is ignored")
        (self.root / ".harness" / "config.json").write_text("[1, 2")
        self.assertFalse(mapper.live(self.root))

    def test_touched_reads_the_transcript_tail(self):
        t = self.tmp / "t.jsonl"
        rows = [
            {"message": {"role": "assistant", "content": [
                {"type": "tool_use", "name": "Read", "input": {"file_path": str(self.root / "src/a.ts")}}]}},
            {"isSidechain": True, "message": {"role": "assistant", "content": [
                {"type": "tool_use", "name": "Read", "input": {"file_path": str(self.root / "src/sub.ts")}}]}},
            "not json",
            {"message": {"role": "assistant", "content": [
                {"type": "tool_use", "name": "Bash", "input": {"command": "ls"}},
                {"type": "tool_use", "name": "Edit", "input": {"file_path": str(self.root / "src/b.ts")}},
                {"type": "tool_use", "name": "Write", "input": {"file_path": "/elsewhere/c.ts"}}]}},
        ]
        t.write_text("\n".join(r if isinstance(r, str) else json.dumps(r) for r in rows) + "\n")
        self.assertEqual(mapper.touched(str(t), self.root), ["/elsewhere/c.ts", "src/b.ts", "src/a.ts"])
        self.assertEqual(mapper.touched(str(self.tmp / "missing"), self.root), [])
        self.assertEqual(mapper.touched(None), [])


def stamp(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(ts))


class Eval(Sandbox):
    def setUp(self):
        super().setUp()
        self.root = project(self.tmp / "shop")

    def transcript(self, t0, reads, complete=True):
        uses = [{"type": "tool_use", "id": "u%d" % i, "name": "Read", "input": {"file_path": str(self.root / r)}}
                for i, r in enumerate(reads)]
        rows = [
            {"type": "user", "timestamp": stamp(t0), "message": {"role": "user", "content": "the prompt"}},
            {"type": "assistant", "timestamp": stamp(t0 + 2),
             "message": {"role": "assistant", "model": "claude-opus-5-5", "content": uses}},
            {"type": "user", "timestamp": stamp(t0 + 3),
             "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "u0", "content": "x"}]}},
            {"type": "assistant", "timestamp": stamp(t0 + 4),
             "message": {"role": "assistant", "model": "claude-opus-5-5", "content": [{"type": "text", "text": "done"}]}},
        ]
        if complete:
            rows.append({"type": "user", "timestamp": stamp(t0 + 60), "message": {"role": "user", "content": "next"}})
        path = self.tmp / ("t-%d.jsonl" % t0)
        path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
        return str(path)

    def record(self, t0, path, files, session="s1"):
        decide._append("mapper", {"id": "m%d" % t0, "ts": t0, "mode": "shadow", "session": session, "transcript": path,
                                  "chunks": [{"id": "c%d" % i, "file": f, "kind": "x", "score": 5.0, "tokens": 40,
                                              "inline": False} for i, f in enumerate(files)]})

    def test_precision_recall_and_pointer_comparison(self):
        t0 = int(time.time()) - 300
        path = self.transcript(t0, [DECISIONS, ".harness/architecture/overview.md", "src/app.ts"])
        self.record(t0, path, [DECISIONS, ".harness/memory/features/checkout.md"])
        decide._append("decisions", {"id": "d1", "ts": t0, "q": "pointer_useful", "answer": True,
                                     "ctx": {"session": "s1", "transcript": path, "names": {"memory": ["05-errors.md"]}}})
        report = mapper.evaluate()
        self.assertEqual(report["labelled_now"], 1)
        self.assertEqual(report["knowledge_files_read"], 2, "src/app.ts is code, not project knowledge")
        m = report["mapper"]
        self.assertEqual((m["chunks_sent"], m["chunks_used"], m["chunk_precision"]), (2, 1, 0.5))
        self.assertEqual((m["file_precision"], m["recall"], m["f1"]), (0.5, 0.5, 0.5))
        p = report["pointer_note"]
        self.assertEqual((p["files_named"], p["files_used"], p["file_precision"], p["recall"], p["f1"]),
                         (1, 0, 0.0, 0.0, 0.0))
        self.assertIs(report["beats_pointer"], True)
        out = json.loads((self.shared / "logs" / "mapper-outcomes.jsonl").read_text().splitlines()[0])
        self.assertEqual(out["used"], ["c0"])
        self.assertEqual(out["read"], [".harness/architecture/overview.md", DECISIONS])
        again = mapper.evaluate()
        self.assertEqual((again["labelled_now"], again["labelled"]), (0, 1), "labelled once")

    def test_pointer_that_named_the_read_file_scores(self):
        t0 = int(time.time()) - 300
        path = self.transcript(t0, [DECISIONS])
        self.record(t0, path, [".harness/memory/features/search.md"])
        decide._append("decisions", {"id": "d1", "ts": t0 + 1, "q": "pointer_useful", "answer": True,
                                     "ctx": {"session": "s1", "transcript": path, "names": {"memory": ["04-decisions.md"]}}})
        report = mapper.evaluate()
        self.assertEqual(report["pointer_note"]["recall"], 1.0)
        self.assertEqual(report["mapper"]["recall"], 0.0)
        self.assertIs(report["beats_pointer"], False)

    def test_open_turn_waits_and_no_data_says_none(self):
        self.assertIsNone(mapper.evaluate()["beats_pointer"])
        t0 = int(time.time()) - 30
        self.record(t0, self.transcript(t0, [DECISIONS], complete=False), [DECISIONS])
        report = mapper.evaluate()
        self.assertEqual((report["records"], report["labelled"]), (1, 0), "a turn still open is labelled later")


class Speed(Sandbox):
    def big_bank(self, root, files=100, sections=20):
        rnd = random.Random(7)
        vocab = ["%s%s" % (a, b) for a in ("alpha", "bravo", "cargo", "delta", "ember", "fable", "gamma", "harbor")
                 for b in ("ledger", "queue", "cache", "token", "route", "shard", "batch", "index", "audit", "vault",
                           "store", "graph", "stream", "parse", "frame", "level", "metric", "probe", "quota", "relay")]
        vocab += ["word%d" % i for i in range(1500)]
        for f in range(files):
            parts = ["# Bank file %d" % f, ""]
            for s in range(sections):
                words = " ".join(rnd.choice(vocab) for _ in range(70))
                parts += ["## Section %d of file %d" % (s, f),
                          "%s. See `src/mod%d/file%d.ts` and `Handler%d%d`." % (words.capitalize(), f, s, f, s), ""]
            make(root, {".harness/memory/bank/%03d-notes.md" % f: "\n".join(parts)})
        return root

    def test_query_under_50ms_for_2000_cards(self):
        root = self.big_bank(self.tmp / "big")
        stats = mapper.build(root)
        self.assertEqual(stats["cards"], 2000)
        prompt = "fix the alphaledger cache and the deltaqueue retry in src/mod3/file4.ts, see Handler512 word77 word900"
        touched = [str(root / ("src/mod%d/file%d.ts" % (i, i))) for i in range(10)]
        times = []
        for _ in range(5):
            started = time.perf_counter()
            r = mapper.query(root, prompt, touched)
            times.append(time.perf_counter() - started)
        self.assertTrue(r["chunks"])
        self.assertLess(min(times), 0.050, "query took %.1f ms" % (min(times) * 1000))

    def test_build_under_1s_for_a_typical_bank(self):
        times = []
        for n in range(3):
            root = project(self.tmp / ("shop%d" % n))
            self.big_bank(root, files=15, sections=8)
            started = time.perf_counter()
            stats = mapper.build(root)
            times.append(time.perf_counter() - started)
        self.assertGreater(stats["cards"], 120)
        self.assertLess(min(times), 1.0, "build took %.0f ms" % (min(times) * 1000))


class HookAndCli(HookCase):
    def setUp(self):
        super().setUp()
        self.repo = trusted_repo(self.docs / "store", files=PROJECT)

    def mapper_rows(self):
        path = self.shared / "logs" / "mapper.jsonl"
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []

    def test_hook_logs_in_shadow_and_injects_in_live(self):
        prompt = "why did we pick postgres instead of dynamodb for the orders table"
        self.prompt("yes", cwd=self.repo)
        out = self.prompt(prompt, session="s1", cwd=self.repo) or {}
        self.assertNotIn("Project knowledge for this prompt", json.dumps(out))
        rows = self.mapper_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["mode"], "shadow")
        self.assertEqual(rows[0]["chunks"][0]["file"], DECISIONS)
        self.assertNotIn("dynamodb", json.dumps(rows).lower())
        self.assertTrue((self.repo / ".harness/index/cards.json").exists())
        (self.shared / "mapper.live").write_text("")
        out = self.prompt(prompt, session="s2", cwd=self.repo)
        text = out["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Project knowledge for this prompt", text)
        self.assertIn(DECISIONS + "#2026-03-01 Use Postgres for orders", text)
        self.assertEqual(self.mapper_rows()[-1]["mode"], "live")

    def test_hook_leaves_a_repo_nobody_trusted_alone(self):
        from helpers import git_init
        stranger = git_init(self.docs / "cloned", authors=("someone@else.example",), files=PROJECT)
        (self.shared / "mapper.live").write_text("")
        self.prompt("yes", cwd=stranger)
        out = self.prompt("why did we pick postgres instead of dynamodb for the orders table", cwd=stranger) or {}
        self.assertNotIn("Project knowledge for this prompt", json.dumps(out))
        self.assertEqual(self.mapper_rows(), [])
        self.assertFalse((stranger / ".harness/index").exists())

    def harness(self, *args):
        r = subprocess.run([sys.executable, str(HARNESS)] + list(args), capture_output=True, text=True,
                           env=dict(os.environ), timeout=60)
        return r.returncode, r.stdout, r.stderr

    def test_cli_context_modes(self):
        code, out, err = self.harness("context", "--build", "--cwd", str(self.repo))
        self.assertEqual(code, 0, err)
        self.assertRegex(out, r"indexed \d+ sections from \d+ files")
        code, out, _ = self.harness("context", "--full", "--cwd", str(self.repo))
        self.assertEqual(code, 0)
        self.assertIn("total:", out)
        self.assertIn(".harness/api/orders.md#POST /api/orders", out)
        code, out, _ = self.harness("context", "--cwd", str(self.repo), "--", "decisions")
        self.assertIn("2026-05-20 No ORM", out)
        code, out, _ = self.harness("context", "--cwd", str(self.repo), "webhook", "retries", "double", "charge")
        self.assertIn("Webhook retries double-charge", out.splitlines()[1])
        code, out, _ = self.harness("context", "--eval")
        self.assertEqual(code, 0)
        self.assertIn("beats_pointer", json.loads(out))
        code, _, err = self.harness("context", "--cwd", str(self.repo))
        self.assertEqual(code, 3)
        self.assertIn("needs a query", err)
        code, _, err = self.harness("context", "--budget", "lots", "--cwd", str(self.repo), "x")
        self.assertEqual(code, 3)
        (self.repo / ".harness-skip").write_text("")
        (self.repo / ".harness/index/cards.json").unlink()
        code, _, err = self.harness("context", "--full", "--cwd", str(self.repo))
        self.assertEqual(code, 3)
        self.assertIn(".harness-skip", err)
        self.assertFalse((self.repo / ".harness/index/cards.json").exists(), "an excluded project gets no index")
