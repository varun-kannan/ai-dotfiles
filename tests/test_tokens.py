"""Measured token use from Claude Code transcripts: harness tokens and the doctor's growth check.

Every transcript here is a synthetic fixture in a throwaway HOME, shaped like the lines
Claude Code writes: one line per content block of a reply, attachments before the first
reply, subagent files under <session>/subagents/, compaction boundaries, resumed copies.
"""
import datetime
import json
import os
import subprocess
import sys
import time

from helpers import ROOT, Sandbox, make

from engine import doctor, token_usage

HARNESS = ROOT / "bin" / "harness"
SECRET_PROMPT = "PROMPT-SECRET-please-refactor-the-billing-module"
SECRET_REPLY = "REPLY-SECRET-here-is-the-plan"
SECRET_FILE = "RULES-SECRET-never-print-me"
DAY = 86400


def stamp(ts):
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def usage(fresh, created=0, read=0, out=50):
    return {"input_tokens": fresh, "cache_creation_input_tokens": created, "cache_read_input_tokens": read,
            "output_tokens": out, "service_tier": "standard"}


class Transcript:
    """Builds one session file line by line."""

    def __init__(self, session_id, cwd, start):
        self.id, self.cwd, self.t, self.rows, self.n = session_id, str(cwd), start, [], 0

    def base(self, kind, **extra):
        self.n += 1
        self.t += 1
        row = {"type": kind, "sessionId": self.id, "cwd": self.cwd, "uuid": "%s-u%d" % (self.id, self.n),
               "timestamp": stamp(self.t), "isSidechain": False, "version": "2.0.0"}
        row.update(extra)
        self.rows.append(row)
        return row

    def attach(self, attachment):
        self.base("attachment", attachment=attachment)
        return self

    def prompt(self, text=SECRET_PROMPT, meta=False):
        self.base("user", message={"role": "user", "content": text}, **({"isMeta": True} if meta else {}))
        return self

    def reply(self, msg_id, u, blocks=2, **extra):
        # Claude Code writes a reply as one line per content block, each carrying the full usage.
        for i in range(blocks):
            block = {"type": "thinking", "thinking": SECRET_REPLY} if i == 0 and blocks > 1 else {"type": "text", "text": SECRET_REPLY}
            msg = {"id": msg_id, "role": "assistant", "model": "claude-test", "content": [block]}
            if u is not None:
                msg["usage"] = u
            self.base("assistant", message=msg, requestId="req-" + msg_id, **extra)
        return self

    def tool_result(self):
        self.base("user", message={"role": "user", "content": [{"type": "tool_result", "content": SECRET_REPLY}]})
        return self

    def raw(self, row):
        self.rows.append(row)
        return self

    def write(self, folder, mtime=None):
        path = folder / (self.id + ".jsonl")
        path.write_text("".join(json.dumps(r) + "\n" for r in self.rows), encoding="utf-8")
        os.utime(path, (mtime or self.t, mtime or self.t))
        return path


class Fixture(Sandbox):
    def setUp(self):
        super().setUp()
        self.root = make(self.docs / "my_app.v2", {"package.json": "{}", "CLAUDE.md": "# Rules\n" + "r" * 392})
        self.folder = make(self.home / ".claude" / "projects" / token_usage.encode(self.root))
        self.now = time.time()

    def fresh(self, sid, start, first=40000, later=(45000,), out=100, instructions=True):
        t = Transcript(sid, self.root, start).raw({"type": "queue-operation", "operation": "enqueue", "sessionId": sid})
        if instructions:
            t.attach({"type": "instructions", "files": [
                {"path": str(self.home / ".claude" / "CLAUDE.md"), "type": "User", "content": SECRET_FILE + "g" * 3973},
                {"path": str(self.root / "CLAUDE.md"), "type": "Project", "content": "p" * 800}]})
        t.attach({"type": "skill_listing", "content": "s" * 2000, "names": ["a", "b"], "skillCount": 2, "isInitial": True})
        t.attach({"type": "agent_listing_delta", "addedLines": ["a" * 100] * 4, "addedTypes": ["x"] * 4, "isInitial": True})
        t.attach({"type": "hook_additional_context", "content": ["h" * 400], "hookName": "SessionStart:startup",
                  "hookEvent": "SessionStart", "toolUseID": "t1"})
        t.attach({"type": "prompt_snapshot", "systemPrompt": ["y" * 6000, "z" * 2000]})
        t.prompt()
        t.reply(sid + "-m1", usage(4, first - 4, 0, out))
        for i, total in enumerate(later):
            t.tool_result()
            t.reply("%s-m%d" % (sid, i + 2), usage(2, 1000, total - 1002, out))
        return t


class ReadingTranscripts(Fixture):
    def test_folder_name_is_the_path_with_every_other_character_a_hyphen(self):
        self.assertEqual(token_usage.encode("/Users/a/Documents/my_app.v2"), "-Users-a-Documents-my-app-v2")
        self.assertEqual(token_usage.encode("/private/tmp/x/-y"), "-private-tmp-x--y")
        self.assertEqual(token_usage.transcript_dirs(self.root), [self.folder])
        link = self.tmp / "link"
        os.symlink(self.root, link)
        self.assertEqual(token_usage.transcript_dirs(link), [self.folder], "a linked path finds the real folder")
        self.assertEqual(token_usage.transcript_dirs(self.docs / "none"), [])

    def test_first_turn_totals_and_cache_ratio_count_each_reply_once(self):
        self.fresh("s1", self.now - 3600, first=40000, later=(45000, 46000), out=100).write(self.folder)
        [s] = token_usage.sessions([self.folder])
        self.assertEqual(s["first_turn"], 40000)
        self.assertEqual(s["turns"], 3, "two lines per reply are one reply")
        self.assertEqual(s["input"], 40000 + 45000 + 46000)
        self.assertEqual(s["cache_read"], 43998 + 44998)
        self.assertEqual(s["output"], 300)
        self.assertAlmostEqual(s["cache_hit_ratio"], round((43998 + 44998) / 131000, 4))
        self.assertFalse(s["resumed"])
        self.assertAlmostEqual(s["start"], self.now - 3600 + 1, delta=1)

    def test_resumed_session_copies_history_and_gives_no_first_turn_sample(self):
        first = self.fresh("s1", self.now - 7200, first=40000, later=(45000,))
        first.write(self.folder)
        resumed = Transcript("s2", self.root, self.now - 3600)
        resumed.rows = [dict(r, sessionId="s2") for r in first.rows]      # the copied history keeps its ids
        resumed.t = self.now - 3600
        resumed.prompt().reply("s2-m1", usage(3, 2000, 45000)).write(self.folder)
        one, two = token_usage.sessions([self.folder])
        self.assertEqual((one["id"], one["first_turn"]), ("s1", 40000))
        self.assertEqual(two["id"], "s2")
        self.assertTrue(two["resumed"])
        self.assertIsNone(two["first_turn"])
        self.assertEqual(two["turns"], 1, "only the new reply counts")
        self.assertEqual(two["input"], 47003)
        self.assertEqual(two["sources"], {}, "no attribution without a first-turn sample")
        self.assertEqual(token_usage.median_first_turn([one, two]), (40000, 1))

    def test_sidechain_and_subagent_replies_never_count_as_the_first_turn(self):
        t = Transcript("s1", self.root, self.now - 3600).prompt()
        t.base("assistant", isSidechain=True, agentId="a1",
               message={"id": "side-1", "role": "assistant", "content": [], "usage": usage(10, 900000, 0, 7)})
        t.reply("main-1", usage(5, 30000, 0, 20)).write(self.folder)
        sub = make(self.folder / "s1" / "subagents")
        agent = Transcript("s1", self.root, self.now - 3500)
        agent.base("user", isSidechain=True, agentId="a2", message={"role": "user", "content": SECRET_PROMPT})
        for _ in range(2):
            agent.base("assistant", isSidechain=True, agentId="a2",
                       message={"id": "sub-1", "role": "assistant", "content": [], "usage": usage(1, 5000, 1000, 30)})
        agent.write(sub).rename(sub / "agent-a2.jsonl")
        [s] = token_usage.sessions([self.folder])
        self.assertEqual(s["first_turn"], 30005)
        self.assertEqual(s["input"], 30005)
        self.assertEqual((s["sub_input"], s["sub_output"]), (900010 + 6001, 37))

    def test_missing_usage_and_error_replies(self):
        no_usage = Transcript("a", self.root, self.now - 900).prompt().reply("a-1", None).tool_result()
        no_usage.reply("a-2", usage(1, 0, 50000)).write(self.folder)
        partial = Transcript("b", self.root, self.now - 800).prompt()
        partial.reply("err", usage(0, 0, 0, 0), isApiErrorMessage=True)
        partial.base("assistant", message={"id": "syn", "role": "assistant", "model": "<synthetic>", "content": []})
        partial.reply("b-1", {"input_tokens": 12000}).reply("b-2", {"output_tokens": 9}).write(self.folder)
        a, b = token_usage.sessions([self.folder])
        self.assertIsNone(a["first_turn"], "the second reply carries the first, so it is no first-turn sample")
        self.assertEqual((a["missing_usage"], a["input"]), (1, 50001))
        self.assertEqual(b["first_turn"], 12000, "error and synthetic replies are skipped, missing fields are zero")
        self.assertEqual(b["missing_usage"], 1)

    def test_compaction_is_counted_and_a_session_continued_from_a_summary_is_resumed(self):
        t = self.fresh("s1", self.now - 7200, first=40000, later=(150000,))
        t.base("system", subtype="compact_boundary", compactMetadata={"trigger": "auto", "preTokens": 150000})
        t.base("user", isCompactSummary=True, message={"role": "user", "content": SECRET_REPLY})
        t.reply("s1-after", usage(2, 9000, 20000)).write(self.folder)
        cont = Transcript("s2", self.root, self.now - 3600)
        cont.base("user", isCompactSummary=True, message={"role": "user", "content": SECRET_REPLY})
        cont.reply("s2-1", usage(2, 30000, 0)).write(self.folder)
        one, two = token_usage.sessions([self.folder])
        self.assertEqual((one["first_turn"], one["compactions"], one["turns"]), (40000, 1, 3))
        self.assertTrue(two["resumed"])
        self.assertIsNone(two["first_turn"])

    def test_bad_lines_and_timestamps_without_a_zone_or_with_long_fractions(self):
        when = datetime.datetime(2026, 1, 2, 3, 4, 5, tzinfo=datetime.timezone.utc).timestamp()
        self.assertEqual(token_usage._when({"timestamp": "2026-01-02T03:04:05.1234567Z"}), when + 0.123456)
        self.assertEqual(token_usage._when({"timestamp": "2026-01-02T03:04:05"}), when)
        self.assertIsNone(token_usage._when({"timestamp": "yesterday"}))
        path = self.folder / "junk.jsonl"
        path.write_text("not json\n[1, 2]\n{\"message\": \"text\"}\n", encoding="utf-8")
        [s] = token_usage.sessions([self.folder])
        self.assertEqual((s["first_turn"], s["turns"], s["start"]), (None, 0, os.path.getmtime(path)))

    def test_window_and_trend(self):
        self.fresh("old", self.now - 10 * DAY, first=40000).write(self.folder)
        self.fresh("mid", self.now - 9 * DAY, first=42000).write(self.folder)
        self.fresh("new", self.now - 2 * DAY, first=55000).write(self.folder)
        recent = token_usage.sessions([self.folder], since=self.now - 7 * DAY)
        self.assertEqual([s["id"] for s in recent], ["new"])
        found = token_usage.sessions([self.folder], since=self.now - 14 * DAY)
        self.assertEqual(token_usage.trend(found, self.now), {"previous": 41000, "recent": 55000, "change": 0.3415})
        self.assertTrue(token_usage.grew(found, self.now))
        self.assertIsNone(token_usage.trend(recent, self.now), "no previous week, no trend")


class Attribution(Fixture):
    def test_sources_recorded_in_the_transcript_and_an_honest_remainder(self):
        self.fresh("s1", self.now - 60, first=40000).write(self.folder)
        [s] = token_usage.sessions([self.folder])
        rows, rest = token_usage.attribution(s, self.root)
        got = dict(rows)
        self.assertEqual(got["Claude Code system prompt"], 2000)
        self.assertEqual(got["rules file ~/.claude/CLAUDE.md"], 1000)
        self.assertEqual(got["rules file ~/Documents/my_app.v2/CLAUDE.md"], 200)
        self.assertEqual(got["skill listing"], 500)
        self.assertEqual(got["agent listing"], 100)
        self.assertEqual(got["hook context SessionStart:startup"], 100)
        self.assertEqual(got["first prompt"], (len(SECRET_PROMPT) + 3) // 4)
        self.assertEqual(rest, 40000 - sum(got.values()))
        self.assertFalse(any("size now" in label for label in got), "nothing from disk when the transcript has it")
        self.assertEqual(rows, sorted(rows, key=lambda r: (-r[1], r[0])))

    def test_files_on_disk_stand_in_when_the_transcript_recorded_none(self):
        make(self.home / ".claude", {"CLAUDE.md": "c" * 4000})
        t = Transcript("s1", self.root, self.now - 60).prompt("hi")
        t.attach({"type": "hook_additional_context", "content": "k" * 80, "hookName": "UserPromptSubmit"})
        t.reply("m1", usage(1, 20000)).write(self.folder)
        [s] = token_usage.sessions([self.folder])
        got = dict(token_usage.attribution(s, self.root)[0])
        self.assertEqual(got["rules file ~/.claude/CLAUDE.md (size now)"], 1000)
        self.assertEqual(got["project rule files and imports (size now)"], doctor.project_tokens(self.root))
        self.assertEqual(got["hook context UserPromptSubmit"], 20)
        self.assertNotIn("skill, agent, command descriptions (size now)", got, "zero rows are left out")


class TokensCommand(Fixture):
    def harness(self, *args):
        return subprocess.run([sys.executable, str(HARNESS), "tokens", *map(str, args)], capture_output=True, text=True,
                              env=dict(os.environ), timeout=60, cwd=str(self.tmp))

    def populate(self):
        self.fresh("old", self.now - 20 * DAY, first=30000).write(self.folder)
        self.fresh("prev", self.now - 10 * DAY, first=40000).write(self.folder)
        self.fresh("cur", self.now - 1 * DAY, first=50000).write(self.folder)
        other = make(self.docs / "other")
        folder = make(self.home / ".claude" / "projects" / token_usage.encode(other))
        Transcript("o1", other, self.now - 3600).prompt().reply("o-1", usage(1, 9999, 0, 5)).write(folder)

    def test_project_table_attribution_and_no_text_leaks(self):
        self.populate()
        r = self.harness("--project", self.root, "--since", "14d")
        self.assertEqual(r.returncode, 0, r.stderr)
        out = r.stdout
        row = next(line for line in out.splitlines() if line.rstrip().endswith("~/Documents/my_app.v2"))
        self.assertEqual(row.split()[:4], ["2", "2", "45000", "49%"])
        self.assertIn("+25%", row)
        self.assertIn("First turn of the newest fresh session", out)
        self.assertIn("hook context SessionStart:startup", out)
        self.assertIn("not attributed", out)
        for secret in (SECRET_PROMPT, SECRET_REPLY, SECRET_FILE):
            self.assertNotIn(secret, out + r.stderr)

    def test_all_projects_are_labelled_by_their_recorded_folder(self):
        self.populate()
        r = self.harness()
        self.assertEqual(r.returncode, 0, r.stderr)
        labels = [line.split()[-1] for line in r.stdout.splitlines()[3:] if line.strip()]
        self.assertEqual(sorted(labels), ["~/Documents/my_app.v2", "~/Documents/other"])
        self.assertNotIn("First turn of the newest", r.stdout, "attribution needs --project")

    def test_json_has_numbers_and_names_only(self):
        self.populate()
        r = self.harness("--project", self.root, "--json", "--since", "14d")
        self.assertEqual(r.returncode, 0, r.stderr)
        data = json.loads(r.stdout)
        [p] = data["projects"]
        self.assertEqual(p["summary"]["median_first_turn"], 45000)
        self.assertEqual([s["id"] for s in p["sessions"]], ["prev", "cur"])
        self.assertEqual(p["attribution"]["session"], "cur")
        self.assertEqual(p["trend"]["recent"], 50000)
        for secret in (SECRET_PROMPT, SECRET_REPLY, SECRET_FILE):
            self.assertNotIn(secret, r.stdout)

    def test_compare_splits_at_a_date_over_every_session(self):
        self.populate()
        day = datetime.datetime.fromtimestamp(self.now - 5 * DAY).strftime("%Y-%m-%d")
        r = self.harness("--project", self.root, "--compare", day, "--json")
        c = json.loads(r.stdout)["projects"][0]["compare"]
        self.assertEqual((c["before"]["sessions"], c["before"]["median_first_turn"]), (2, 35000))
        self.assertEqual((c["after"]["sessions"], c["after"]["median_first_turn"]), (1, 50000))
        text = self.harness("--project", self.root, "--compare", day).stdout
        self.assertIn("Before and after %s" % day, text)
        self.assertIn("+43%", text)

    def test_usage_errors_and_nothing_recorded(self):
        for args in (("--since", "week"), ("--compare", "12/01/2026"), ("--bogus",), ("extra",)):
            r = self.harness(*args)
            self.assertEqual(r.returncode, 3, args)
        r = self.harness("--project", self.docs / "nowhere")
        self.assertEqual(r.returncode, 0)
        self.assertIn("no Claude Code sessions for", r.stdout)


class DoctorMeasured(Fixture):
    def test_growth_over_twenty_percent_is_flagged_next_to_the_estimates(self):
        self.fresh("prev", self.now - 10 * DAY, first=40000).write(self.folder)
        self.fresh("cur", self.now - 1 * DAY, first=50000).write(self.folder)
        lines, failed = doctor.run(str(self.root))
        measured = next(i for i, l in enumerate(lines) if "whole first turn" in l)
        self.assertIn("45000", lines[measured])
        self.assertTrue(any("project files" in l for l in lines[:measured]), "the measured row sits with the estimates")
        warn = [l for l in lines if "WARN measured first turn grew 25%" in l]
        self.assertEqual(len(warn), 1, lines)
        self.assertIn("40000 -> 50000", warn[0])

    def test_growth_of_twenty_percent_or_less_is_not_flagged(self):
        self.fresh("prev", self.now - 10 * DAY, first=40000).write(self.folder)
        self.fresh("cur", self.now - 1 * DAY, first=48000).write(self.folder)
        lines, _ = doctor.run(str(self.root))
        self.assertFalse(any("WARN measured" in l for l in lines), lines)
        self.assertTrue(any("median first-turn context over 2 recent sessions here is 44000 tokens" in l for l in lines))
