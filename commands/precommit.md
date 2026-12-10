---
description: QC and security review of the staged changes, recorded as a stamp the commit gate reads
argument-hint: [optional note for the reviewers]
---

Review the staged changes before they are committed, and record the result as a review stamp. Note from the user: $ARGUMENTS

1. Run `~/.ai-rules/bin/harness review --status`. It prints the fingerprint of the staged diff (the sha256 of `git diff --cached --binary --no-color --no-ext-diff --no-textconv`) and the stamp path, `.harness/reviews/<fingerprint>.json`. If it says nothing is staged, say so and stop. If harness is missing, compute the fingerprint with `git diff --cached --binary --no-color --no-ext-diff --no-textconv | shasum -a 256`.
2. Do not stage, unstage, commit or edit code from here on: that changes what is being reviewed.
3. Use the qc-analyst subagent on the staged changes, and tell it the caller is the precommit flow. From the JSON line it returns, write the stamp:
   `{"version": 1, "fingerprint": "<fingerprint>", "created": "<now, ISO-8601 UTC, e.g. 2026-01-31T14:05:00Z>", "qc": {"status": "done", "report": "<its report path>", "counts": {"pass": 0, "fail": 0, "rare": 0}}, "security": {"status": "skipped", "report": "", "findings": []}}`
4. Use the security-reviewer subagent on the staged changes, tell it the caller is the precommit flow, and give it the fingerprint. It replaces the `security` key of the stamp. If it did not, write that key yourself from its findings:
   `{"status": "done", "report": "<its report path>", "findings": [{"id": "S1", "severity": "critical|high|medium|low|info", "title": "...", "file": "path", "line": 0, "status": "open"}]}`
   New findings are `open`. Mark one `fixed` only when the staged diff removes it. Never mark a finding `accepted` and never edit or delete a stamp to lift a block: open critical and high findings are copied to a review ledger in the git directory, and a changed stamp lifts nothing. If the user wants to accept the risk, tell them to run `~/.ai-rules/bin/harness review --accept <id>` themselves in a terminal; Claude Code holds that command back, and the Write and Edit tools cannot change the ledger. Do not suggest `--no-verify` or `AI_GATE_BYPASS`: the first no longer skips these checks, and the second is the owner's alone.
5. If a subagent is not available, set its section's status to `skipped` with an empty report, and say so.
6. Paths in the stamp are relative to the repository root. Run `~/.ai-rules/bin/harness review --status` again: it reports a malformed stamp with what is wrong in it, or prints the verdict. A malformed stamp counts as no review. Fix the stamp until `--status` reads it without a problem.
7. Summarize: QC counts, security findings by severity, every open critical or high finding with file and line, the report and stamp paths, and whether the commit may go ahead. Open critical or high findings block the commit, and keep blocking while their files (or copies of them) are staged until a newer review of those files no longer lists them or the owner accepts them with `harness review --accept`, even after the staged diff changes; secrets and conflict markers also block; everything else is a warning.
