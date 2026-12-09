"""Pre-commit review stamps: one per staged diff, read by the git hook and the Claude Code hook.

A stamp is .harness/reviews/<fingerprint>.json, where the fingerprint is the sha256 of
`git diff --cached --binary --no-color --no-ext-diff`. /precommit (in a session) or
`harness review` (from a terminal) runs the qc-analyst and security-reviewer agents on the
staged changes and writes it. A commit is blocked only by a stamp for exactly the staged
changes that lists an open critical or high security finding; a missing, stale or malformed
stamp is a warning for the git hook. The Claude Code hook is stricter, since Claude can run
/precommit itself: it holds back a commit until a valid stamp exists.

Every git call here reads objects and the index, never the working tree, except the
temporary index the Claude Code hook builds for a commit that stages as it goes (a `git add`
earlier in the same command, `-a`, or paths). There it runs what git itself would run.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

from . import SHARED, gitsafe, harness_off, project, safefs

VERSION = 1
DIFF_ARGS = ("diff", "--cached", "--binary", "--no-color", "--no-ext-diff")
EMPTY = hashlib.sha256(b"").hexdigest()
SEVERITIES = ("critical", "high", "medium", "low", "info")
BLOCKING = ("critical", "high")
FINDING_STATUSES = ("open", "fixed", "accepted")
SECTION_STATUSES = ("done", "skipped")
NOT_RUN = "security and QC review not run for these changes"
FIX = "run /precommit in Claude Code, or `harness review` in a terminal"
HOOK_GIT_TIMEOUT = 10
CLI_GIT_TIMEOUT = 120
LOG_LIMIT = 1_000_000
CLAUDE_FLAGS = ("--print", "--permission-prompts", "--allowedTools")
# What the headless review may do without asking. Writes are confined to .harness/, so the
# agents can leave reports and the stamp but cannot change the code under review.
ALLOWED_TOOLS = ",".join([
    "Read", "Grep", "Glob", "Agent",
    "Bash(git diff:*)", "Bash(git log:*)", "Bash(git show:*)", "Bash(git ls-files:*)",
    "Bash(git status:*)", "Bash(shasum:*)",
    "Edit(.harness/**)", "Write(.harness/**)",
])
FINGERPRINT = re.compile(r"^[0-9a-f]{64}$")
CREATED = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|\+00:00)$")


# --- git -------------------------------------------------------------------------------

def _env(index=None):
    env = gitsafe._env()
    # Inside a git hook, git points GIT_INDEX_FILE at the index the commit is built from (for
    # `git commit -a` a temporary one). It is the only GIT_ variable worth keeping.
    index = index or os.environ.get("GIT_INDEX_FILE")
    if index:
        env["GIT_INDEX_FILE"] = os.path.abspath(index)
    return env


def _git(cwd, *args, index=None, timeout=HOOK_GIT_TIMEOUT):
    git = gitsafe.git_binary()
    if not git:
        return None
    try:
        return subprocess.run([git] + gitsafe.HARDEN + ["-C", str(cwd)] + list(args), capture_output=True,
                              text=True, timeout=timeout, env=_env(index), cwd="/", stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None


def toplevel(path, timeout=HOOK_GIT_TIMEOUT):
    r = _git(path, "rev-parse", "--show-toplevel", timeout=timeout)
    if r is None or r.returncode != 0 or not r.stdout.strip():
        return None
    return Path(r.stdout.strip())


def fingerprint(root, index=None, timeout=HOOK_GIT_TIMEOUT):
    """sha256 hex of the staged diff, or None when git is missing, fails or is too slow.

    The diff is hashed as it streams, so a large binary change costs time, not memory."""
    git = gitsafe.git_binary()
    if not git:
        return None
    cmd = [git] + gitsafe.HARDEN + ["-C", str(root)] + list(DIFF_ARGS)
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=_env(index),
                                cwd="/", stdin=subprocess.DEVNULL)
    except OSError:
        return None
    late = []
    timer = threading.Timer(timeout, lambda: (late.append(True), proc.kill()))
    timer.start()
    digest = hashlib.sha256()
    try:
        for chunk in iter(lambda: proc.stdout.read(65536), b""):
            digest.update(chunk)
    finally:
        timer.cancel()
        proc.stdout.close()
        code = proc.wait()
    return None if late or code != 0 else digest.hexdigest()


def commit_fingerprint(top, cwd, options=None, adds=(), timeout=HOOK_GIT_TIMEOUT):
    """Fingerprint of what a commit would record. The hook runs before the whole shell command,
    so a `git add` earlier in it, `git commit -a` and `git commit <paths>` take changes that are
    not staged yet. Their diff is read from a copy of the index with those changes added, the
    way git builds it. adds is [(folder, git add arguments)] in the order they run."""
    options = options or {}
    take_all, paths = options.get("all"), options.get("paths") or []
    if not take_all and not paths and not adds:
        return fingerprint(top, timeout=timeout)
    r = _git(top, "rev-parse", "--git-path", "index", timeout=timeout)
    if r is None or r.returncode != 0:
        return None
    real = Path(r.stdout.strip())
    real = real if real.is_absolute() else Path(top) / real
    with tempfile.TemporaryDirectory(prefix="review-index-") as tmp:
        index = os.path.join(tmp, "index")
        if real.is_file():
            shutil.copyfile(str(real), index)
        steps = [(folder, ["add"] + list(args)) for folder, args in adds]
        if paths and options.get("only", True):
            # --only, the default with paths: HEAD plus those paths, whatever else is staged.
            os.remove(index) if os.path.exists(index) else None
            head = _git(top, "rev-parse", "-q", "--verify", "HEAD", timeout=timeout)
            steps = [(top, ["read-tree", "HEAD"])] if head is not None and head.returncode == 0 else []
        if paths:
            # Paths on a commit line are relative to where the command runs, not the repo root.
            steps.append((cwd, ["add", "--"] + list(paths)))
        if take_all:
            steps.append((top, ["add", "-u"]))
        for folder, args in steps:
            r = _git(folder, *args, index=index, timeout=timeout)
            if r is None or r.returncode != 0:
                return None
        return fingerprint(top, index=index, timeout=timeout)


# --- stamps ----------------------------------------------------------------------------

def stamp_path(root, fp):
    return Path(root) / ".harness" / "reviews" / (fp + ".json")


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _relative(value):
    return isinstance(value, str) and not value.startswith("/") and ".." not in Path(value).parts


def validate(data, fp):
    """Problems that make a stamp unusable, empty when it matches the shared format."""
    if not isinstance(data, dict):
        return ["the stamp is not a JSON object"]
    errors = []
    if not _is_int(data.get("version")) or data["version"] != VERSION:
        errors.append("version is not %d" % VERSION)
    if not isinstance(data.get("fingerprint"), str) or not FINGERPRINT.match(data["fingerprint"]):
        errors.append("fingerprint is not a sha256 hex digest")
    elif data["fingerprint"] != fp:
        errors.append("fingerprint does not match the file name")
    created = data.get("created")
    if not isinstance(created, str) or not CREATED.match(created):
        errors.append("created is not an ISO-8601 UTC time")
    else:
        try:
            datetime.datetime.strptime(created[:19], "%Y-%m-%dT%H:%M:%S")
        except ValueError:
            errors.append("created is not a real date and time")
    for name in ("qc", "security"):
        section = data.get(name)
        if not isinstance(section, dict):
            errors.append("%s is missing or not an object" % name)
            continue
        if section.get("status") not in SECTION_STATUSES:
            errors.append("%s.status is not done or skipped" % name)
        report = section.get("report")
        if not _relative(report):
            errors.append("%s.report is not a relative path inside the project" % name)
        elif section.get("status") == "done" and not report:
            errors.append("%s.report is empty for a review marked done" % name)
    qc = data.get("qc")
    if isinstance(qc, dict):
        counts = qc.get("counts")
        if not isinstance(counts, dict) or any(not _is_int(counts.get(k)) or counts[k] < 0
                                               for k in ("pass", "fail", "rare")):
            errors.append("qc.counts needs whole numbers pass, fail and rare")
    security = data.get("security")
    if isinstance(security, dict):
        findings = security.get("findings")
        if not isinstance(findings, list):
            errors.append("security.findings is not a list")
            findings = []
        for n, f in enumerate(findings):
            where = "security.findings[%d]" % n
            if not isinstance(f, dict):
                errors.append("%s is not an object" % where)
                continue
            for key in ("id", "title", "file"):
                if not isinstance(f.get(key), str):
                    errors.append("%s.%s is not text" % (where, key))
            if not _is_int(f.get("line")) or f["line"] < 0:
                errors.append("%s.line is not a whole number" % where)
            if f.get("severity") not in SEVERITIES:
                errors.append("%s.severity is not one of %s" % (where, ", ".join(SEVERITIES)))
            if f.get("status") not in FINDING_STATUSES:
                errors.append("%s.status is not one of %s" % (where, ", ".join(FINDING_STATUSES)))
    return errors


def load_stamp(root, fp):
    """("ok", data), ("missing", None), ("stale", None) or ("malformed", [problems]).

    stale: no stamp for these changes, but one for other changes, so the last review is out
    of date. A stamp at this name that names other changes inside is stale as well."""
    path = stamp_path(root, fp)
    raw = safefs.read_text(root, path)
    if raw is None:
        if safefs.exists(root, path):
            return "malformed", ["the stamp cannot be read (not a regular UTF-8 file, or too big)"]
        folder = path.parent
        try:
            others = safefs.is_dir(root, folder) and any(p.suffix == ".json" for p in folder.iterdir())
        except OSError:
            others = False
        return ("stale" if others else "missing"), None
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        return "malformed", ["not valid JSON (%s)" % exc]
    errors = validate(data, fp)
    if errors == ["fingerprint does not match the file name"]:
        return "stale", None
    return ("malformed", errors) if errors else ("ok", data)


def blocking(data):
    return [f for f in data["security"]["findings"] if f["severity"] in BLOCKING and f["status"] == "open"]


def _finding(f):
    return "[%s] %s %s (%s:%d)" % (f["severity"], f["id"], f["title"], f["file"], f["line"])


def verdict(data):
    """(block, messages) for a valid stamp."""
    stop = blocking(data)
    messages = []
    if stop:
        messages.append("%d open critical or high security finding%s for these changes:" %
                        (len(stop), "" if len(stop) == 1 else "s"))
        messages.extend("  " + _finding(f) for f in stop)
        messages.append("fix them and review again, or record the risk as accepted in the stamp "
                        "(only on the owner's decision)")
    rest = [f for f in data["security"]["findings"] if f["status"] == "open" and f["severity"] not in BLOCKING]
    if rest:
        messages.append("%d open lower-severity security finding%s: see %s" %
                        (len(rest), "" if len(rest) == 1 else "s", data["security"]["report"]))
    for name, what in (("qc", "QC"), ("security", "security")):
        if data[name]["status"] == "skipped":
            messages.append("%s review was skipped for these changes" % what)
    if data["qc"]["counts"]["fail"]:
        messages.append("QC lists %d fail and error case%s: see %s" % (
            data["qc"]["counts"]["fail"], "" if data["qc"]["counts"]["fail"] == 1 else "s", data["qc"]["report"]))
    return bool(stop), messages


def excluded(top):
    """True when the engine is off, or the repo (or the project it belongs to) is kept out."""
    if harness_off():
        return True
    patterns = project.load_excludes(SHARED / "harness-exclude")
    if project.is_excluded(top, patterns):
        return True
    root, _ = project.locate(top)
    return root is not None and project.is_excluded(root, patterns)


def stamp_verdict(root):
    """(block, messages) for the staged changes of the repo holding root. For the git
    pre-commit hook: block only on an open critical or high security finding in a stamp for
    exactly these changes; every other outcome, an error included, is at most a warning."""
    try:
        top = toplevel(root)
        if top is None or excluded(top):
            return False, []
        fp = fingerprint(top)
        if fp is None:
            return False, ["the staged changes could not be read, so the review stamp was not checked"]
        if fp == EMPTY:
            return False, []
        state, info = load_stamp(top, fp)
        if state == "ok":
            return verdict(info)
        if state == "stale":
            return False, ["the last review was for other changes, so " + NOT_RUN + "; " + FIX]
        if state == "malformed":
            return False, ["the review stamp %s is malformed and was ignored: %s" % (
                stamp_path(top, fp).relative_to(top), "; ".join(info))]
        return False, [NOT_RUN + "; " + FIX]
    except Exception as exc:          # a broken check must never stop a commit by itself
        return False, ["the review stamp was not checked (%s)" % exc]


# --- Claude Code hook ------------------------------------------------------------------

GIT_VALUE_OPTIONS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env", "--super-prefix"}
COMMIT_VALUE_SHORT = set("mFCct")
COMMIT_VALUE_LONG = {"--message", "--file", "--reuse-message", "--reedit-message", "--template", "--author",
                     "--date", "--cleanup", "--fixup", "--squash", "--trailer", "--pathspec-from-file"}
SEPARATORS = {";", "&&", "||", "|", "&", "|&", "\n", "(", ")", ";;", "&;"}
REDIRECTS = {"<", ">", ">>", ">&", "<&", "&>", "&>>", ">|", "<<", "<<<", "<>", "<<-"}
KEYWORDS = {"if", "then", "else", "elif", "do", "while", "until", "!", "{", "}", "time"}
WRAPPERS = {"command", "exec", "nohup", "builtin", "nice"}
SHELLS = {"sh", "bash", "zsh", "dash"}
# Git commands that change the index in ways the hook does not replay. A branch switch is left
# out: it carries staged changes along, and holding back `git checkout -b x && git commit` helps nobody.
INDEX_COMMANDS = {"rm", "mv", "reset", "restore", "stash", "apply", "update-index",
                  "read-tree", "merge", "pull", "cherry-pick", "revert", "rebase", "am"}
ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _simple_commands(command):
    """The command split into simple commands (lists of words), with redirections dropped.
    None when it does not parse as shell words."""
    lex = shlex.shlex(command, posix=True, punctuation_chars="();<>|&\n")
    lex.whitespace = " \t\r"
    try:
        tokens = list(lex)
    except ValueError:
        return None
    out, words, skip = [], [], False
    for i, tok in enumerate(tokens):
        if skip:
            skip = False
            continue
        if tok in SEPARATORS:
            if words:
                out.append(words)
            words = []
        elif tok in REDIRECTS:
            # `2>&1` arrives as "2", ">&", "1": the descriptor before the operator is not a word.
            if words and words[-1].isdigit():
                words.pop()
            skip = True
        else:
            words.append(tok)
    if words:
        out.append(words)
    return out


def _strip_prefix(words):
    """The words after env assignments, shell keywords and wrappers such as env or nohup."""
    i = 0
    while i < len(words):
        w = words[i]
        if ASSIGNMENT.match(w) or w in KEYWORDS or w in WRAPPERS:
            i += 1
        elif os.path.basename(w) == "env":
            i += 1
            while i < len(words) and (words[i].startswith("-") or ASSIGNMENT.match(words[i])):
                i += 2 if words[i] in ("-u", "--unset", "-C", "--chdir") else 1
        else:
            break
    return words[i:]


def _commit_options(args):
    """{"all", "only", "paths", "dry_run"} for the words after `git commit`."""
    take_all, include, dry_run, paths = False, False, False, []
    i = 0
    while i < len(args):
        a = args[i]
        i += 1
        if a == "--":
            paths.extend(args[i:])
            break
        if a.startswith("--"):
            name = a.split("=", 1)[0]
            if name == "--all":
                take_all = True
            elif name == "--include":
                include = True
            elif name == "--dry-run":
                dry_run = True
            elif name in COMMIT_VALUE_LONG and "=" not in a:
                i += 1
        elif a.startswith("-") and len(a) > 1:
            for n, c in enumerate(a[1:]):
                if c == "a":
                    take_all = True
                elif c == "i":
                    include = True
                elif c in COMMIT_VALUE_SHORT:
                    if n == len(a) - 2:
                        i += 1                # the value is the next word
                    break
                elif c in "Su":
                    break                     # optional value, only ever attached
        else:
            paths.append(a)
    return {"all": take_all, "only": not include, "paths": paths, "dry_run": dry_run}


def find_commits(command, cwd):
    """One dict per `git commit` the shell command would run: folder, options (from
    _commit_options), adds (the `git add` runs before it, as (folder, arguments)) and other
    (git commands before it that change the index in ways the hook cannot replay)."""
    found, adds, other = [], [], []
    _scan(command, cwd, found, adds, other, 0)
    return found


def _scan(command, cwd, found, adds, other, depth):
    for words in _simple_commands(command) or []:
        words = _strip_prefix(words)
        if not words:
            continue
        name = os.path.basename(words[0])
        if name == "cd" and len(words) > 1 and "$" not in words[1]:
            cwd = os.path.join(cwd, os.path.expanduser(words[1]))
            continue
        if name in SHELLS and "-c" in words[1:-1] and depth < 3:
            _scan(words[words.index("-c", 1) + 1], cwd, found, adds, other, depth + 1)
            continue
        if name != "git":
            continue
        folder, i = cwd, 1
        while i < len(words) and words[i].startswith("-"):
            opt = words[i].split("=", 1)[0]
            value = words[i].split("=", 1)[1] if "=" in words[i] else (words[i + 1] if i + 1 < len(words) else "")
            if opt in ("-C", "--work-tree") and value:
                folder = os.path.join(folder, os.path.expanduser(value))
            i += 2 if opt in GIT_VALUE_OPTIONS and "=" not in words[i] else 1
        sub, rest = (words[i], words[i + 1:]) if i < len(words) else ("", [])
        if sub == "commit":
            found.append({"folder": folder, "options": _commit_options(rest), "adds": list(adds),
                          "other": list(other)})
        elif sub in ("add", "stage"):
            adds.append((folder, rest))
        elif sub in INDEX_COMMANDS:
            other.append((folder, sub))


def check_commit(commit):
    """(block, message) for a find_commits entry, or None when there is nothing to say.

    Only an open critical or high finding in a valid stamp holds a commit back; a missing, stale or
    malformed stamp and staging the gate cannot check in advance are warnings, as the git hook does."""
    folder, options = commit["folder"], commit["options"]
    if options["dry_run"]:
        return None
    top = toplevel(folder)
    if top is None or excluded(top):
        return None
    current = fingerprint(top)
    blocked = _blocking(top, current)
    same = [(f, x) for f, x in commit["other"] if toplevel(f) == top]
    if same:
        if blocked:
            return True, blocked
        return False, ("Review gate note for %s: this command runs git %s before git commit, so the gate "
                       "cannot check the result in advance. Run that on its own first, then /precommit."
                       % (top, ", git ".join(sorted({x for _, x in same}))))
    adds = [(f, args) for f, args in commit["adds"] if toplevel(f) == top]
    fp = commit_fingerprint(top, folder, options, adds)
    if fp is None:
        log({"event": "no-fingerprint", "folder": str(folder)})
        return None
    if fp == EMPTY:
        return None
    state, info = load_stamp(top, fp)
    if state == "ok":
        block, messages = verdict(info)
        if block:
            return True, "Commit held back in %s by the pre-commit review.\n%s" % (top, "\n".join(messages))
        return (False, "\n".join(messages)) if messages else None
    if fp != current and blocked:
        # Staging more in the same command must not slip past findings already open for the index.
        return True, blocked
    lines = ["Review gate note for %s: %s (fingerprint %s)." % (top, NOT_RUN, fp[:12])]
    if state == "malformed":
        lines.append("The stamp %s is malformed: %s." % (stamp_path(top, fp).relative_to(top), "; ".join(info)))
    elif state == "stale":
        lines.append("The last review was for other changes.")
    if fp != current:
        lines.append("This commit takes changes that are not staged yet (git add in the same command, -a, "
                     "or paths), so a review of the staged changes would not cover them.")
    lines.append("Run /precommit to review the staged changes and write the stamp.")
    return False, "\n".join(lines)


def _blocking(top, fp):
    """The hold-back message when a valid stamp for fp has open critical or high findings, else None."""
    if fp in (None, EMPTY):
        return None
    state, info = load_stamp(top, fp)
    if state != "ok":
        return None
    block, messages = verdict(info)
    if not block:
        return None
    return "Commit held back in %s by the pre-commit review.\n%s" % (top, "\n".join(messages))


def log(record):
    """One JSON line in ~/.ai-rules/logs/pre-commit-review.log, which is cut back when it grows."""
    try:
        folder = SHARED / "logs"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / "pre-commit-review.log"
        if path.exists() and path.stat().st_size > LOG_LIMIT:
            path.write_text("", encoding="utf-8")
        record = dict(record, time=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")
    except OSError:
        pass


def hook(stdin, default_cwd=None):
    """PreToolUse on Bash. 2 with the reason on stderr holds the command back; 0 lets it run, with
    any warning as a systemMessage on stdout. Any error of its own lets the command run and is logged."""
    try:
        payload = json.load(stdin)
        if not isinstance(payload, dict) or payload.get("tool_name") not in (None, "Bash"):
            return 0
        command = (payload.get("tool_input") or {}).get("command")
        if not isinstance(command, str) or "commit" not in command:
            return 0
        cwd = payload.get("cwd")
        cwd = cwd if isinstance(cwd, str) and cwd.startswith("/") else default_cwd or os.getcwd()
        results = [r for r in map(check_commit, find_commits(command, cwd)) if r]
        held = [message for block, message in results if block]
        if held:
            sys.stderr.write("\n\n".join(held) + "\n")
            return 2
        notes = [message for block, message in results if not block]
        if notes:
            print(json.dumps({"systemMessage": "\n\n".join(notes)}))
        return 0
    except Exception:
        log({"event": "error", "error": traceback.format_exc()})
        return 0


# --- harness review --------------------------------------------------------------------

PROMPT = """Review the staged changes in this repository before they are committed, and record the result.

Staged-diff fingerprint: {fp}
(the sha256 of `git diff --cached --binary --no-color --no-ext-diff`). Do not stage, unstage, commit or edit anything outside .harness/: that would change what is being reviewed.

1. Use the qc-analyst subagent on the staged changes, and tell it the caller is the precommit flow. From the JSON line it returns, write the stamp {stamp}:
   {{"version": 1, "fingerprint": "{fp}", "created": "<now, ISO-8601 UTC such as 2026-01-31T14:05:00Z>", "qc": {{"status": "done", "report": "<its report path>", "counts": {{"pass": 0, "fail": 0, "rare": 0}}}}, "security": {{"status": "skipped", "report": "", "findings": []}}}}
2. Use the security-reviewer subagent on the staged changes, tell it the caller is the precommit flow and give it the fingerprint. It replaces the security key of the stamp. If it did not, write the security key yourself from its findings:
   {{"status": "done", "report": "<its report path>", "findings": [{{"id": "S1", "severity": "critical|high|medium|low|info", "title": "...", "file": "path", "line": 0, "status": "open"}}]}}
   New findings are open. Never mark a finding fixed or accepted on your own judgment.
3. If a subagent is not available, set its section's status to "skipped" with an empty report, and say so.
4. Paths in the stamp are relative to the repository root. Keep the stamp valid JSON with exactly these keys.
5. End with a short summary: QC counts, security findings by severity, every open critical or high finding with file and line, and the report and stamp paths.
"""


def _claude():
    safe = os.pathsep.join(p for p in os.environ.get("PATH", "").split(os.pathsep) if os.path.isabs(p))
    return shutil.which("claude", path=safe or "/usr/bin:/bin")


def _status_lines(top, fp):
    """(block, lines) describing the stamp for fp."""
    lines = ["fingerprint %s" % fp, "stamp       %s" % stamp_path(top, fp).relative_to(top)]
    state, info = load_stamp(top, fp)
    if state == "ok":
        block, messages = verdict(info)
        counts = info["qc"]["counts"]
        lines.append("verdict     %s" % ("blocked" if block else "ok"))
        lines.append("qc          %s (%d pass, %d fail, %d rare)" % (
            info["qc"]["status"], counts["pass"], counts["fail"], counts["rare"]))
        lines.append("security    %s (%d finding%s)" % (info["security"]["status"], len(info["security"]["findings"]),
                                                       "" if len(info["security"]["findings"]) == 1 else "s"))
        return block, lines + ["  " + m for m in messages]
    if state == "malformed":
        return False, lines + ["verdict     malformed stamp, ignored: %s" % "; ".join(info)]
    if state == "stale":
        return False, lines + ["verdict     the last review was for other changes; " + NOT_RUN]
    return False, lines + ["verdict     " + NOT_RUN]


def _reject(top, fp):
    """Move a malformed stamp aside, so nothing reads it as a review."""
    path = stamp_path(top, fp)
    try:
        safefs.inside(top, path)
        os.replace(str(path), str(path) + ".rejected")
    except (safefs.Unsafe, OSError):
        pass


def cli(target, status_only=False, out=print):
    """`harness review [--status] [DIR]`. Exit 0 done or nothing to do, 1 the stamp blocks the
    commit or the review did not produce a valid stamp, 2 Claude Code cannot run the review,
    3 not a git repository."""
    top = toplevel(target, timeout=CLI_GIT_TIMEOUT)
    if top is None:
        out("harness review: %s is not in a git repository" % target)
        return 3
    if excluded(top):
        out("review: %s is excluded from the engine (harness-exclude, .harness-skip or harness.off); nothing to do" % top)
        return 0
    fp = fingerprint(top, timeout=CLI_GIT_TIMEOUT)
    if fp is None:
        out("harness review: could not read the staged changes in %s" % top)
        return 1
    if fp == EMPTY:
        out("review: nothing is staged in %s, so there is nothing to review" % top)
        return 0
    if status_only:
        block, lines = _status_lines(top, fp)
        out("\n".join(lines))
        return 1 if block else 0

    claude = _claude()
    if not claude:
        out("harness review: the claude command was not found. Install Claude Code, or run /precommit "
            "in your agent, which writes the same stamp.")
        return 2
    try:
        helptext = subprocess.run([claude, "--help"], capture_output=True, text=True, timeout=60,
                                  stdin=subprocess.DEVNULL, cwd=str(top)).stdout
    except (OSError, subprocess.TimeoutExpired):
        helptext = ""
    missing = [flag for flag in CLAUDE_FLAGS if flag not in helptext]
    if missing:
        out("harness review: this claude has no %s, which a headless review needs. Update Claude Code, "
            "or run /precommit in a session." % ", ".join(missing))
        return 2

    prompt = PROMPT.format(fp=fp, stamp=stamp_path(top, fp).relative_to(top))
    # The prompt goes right after -p: --allowedTools takes several values and would swallow it.
    cmd = [claude, "-p", prompt, "--permission-prompts", "none", "--allowedTools", ALLOWED_TOOLS]
    out("review: running the QC and security reviews through Claude Code on %s (fingerprint %s)" % (top, fp[:12]))
    try:
        code = subprocess.call(cmd, cwd=str(top), stdin=subprocess.DEVNULL)
    except OSError as exc:
        out("harness review: could not start claude (%s)" % exc)
        return 2
    if code != 0:
        out("harness review: claude exited with %d" % code)
    after = fingerprint(top, timeout=CLI_GIT_TIMEOUT)
    if after != fp:
        out("harness review: the staged changes changed during the review, so its stamp does not cover "
            "them; run harness review again")
        return 1
    state, info = load_stamp(top, fp)
    if state == "malformed":
        _reject(top, fp)
        out("harness review: the stamp the review wrote is malformed and was moved aside (.rejected): %s"
            % "; ".join(info))
        return 1
    if state != "ok":
        out("harness review: the review wrote no stamp for these changes")
        return 1
    block, lines = _status_lines(top, fp)
    out("\n".join(lines))
    return 1 if block else 0
