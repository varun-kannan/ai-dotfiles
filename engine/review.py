"""Pre-commit review stamps: one per staged diff, read by the git hook and the Claude Code hook.

A stamp is .harness/reviews/<fingerprint>.json, where the fingerprint is the sha256 of
`git diff --cached --binary --no-color --no-ext-diff --no-textconv`. /precommit (in a session)
or `harness review` (from a terminal) runs the qc-analyst and security-reviewer agents on the
staged changes and writes it. A commit is blocked by a stamp for exactly the staged changes that
lists an open critical or high security finding. Without a valid stamp for exactly these changes
the newest valid stamp still counts: its open critical or high findings block while their files
are staged, so changing the diff, or a diff too slow to hash, does not turn a block into a
warning. Anything else (no stamp at all, a stale or malformed one) is a warning, in the git hook
and the Claude Code hook alike.

Every git call here reads objects and the index, never the working tree, except the
temporary index the Claude Code hook builds for a commit that stages as it goes (a `git add`
earlier in the same command, `-a`, or paths). There it runs what git itself would run, and only
when the repository's own config names no filter program.
"""
from __future__ import annotations

import calendar
import datetime
import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

from . import SHARED, gitsafe, harness_off, project, safefs

VERSION = 1
DIFF_ARGS = ("diff", "--cached", "--binary", "--no-color", "--no-ext-diff", "--no-textconv")
EMPTY = hashlib.sha256(b"").hexdigest()
SEVERITIES = ("critical", "high", "medium", "low", "info")
BLOCKING = ("critical", "high")
FINDING_STATUSES = ("open", "fixed", "accepted")
SECTION_STATUSES = ("done", "skipped")
NOT_RUN = "security and QC review not run for these changes"
FIX = "run /precommit in Claude Code, or `harness review` in a terminal"
AGAIN = "review the new changes with /precommit"
HOOK_GIT_TIMEOUT = 10
CLI_GIT_TIMEOUT = 120
LOG_LIMIT = 1_000_000
MAX_DIFF = 50_000_000
PRUNE_AGE = 30 * 86400
FUTURE_SLACK = 86400
# Every flag the headless review passes; checked against `claude --help` before the run.
CLAUDE_FLAGS = ("--print", "--permission-prompts", "--allowedTools", "--disallowedTools", "--setting-sources",
                "--strict-mcp-config", "--agents")
REVIEW_AGENTS = ("qc-analyst", "security-reviewer")
# What the headless review may do without asking; anything else would prompt and is denied.
# Bash is taken away altogether (--disallowedTools): `git diff --output=` and friends write
# anywhere, so the agents read the staged diff from a file instead. Reads stay in the repo
# (a bare Read would reach any file), and writes go only to .harness/, so the agents can leave
# reports and the stamp but cannot change the code under review. Claude Code checks Write calls
# against Edit rules, so one Edit rule covers both.
ALLOWED_TOOLS = ",".join(["Read(./**)", "Agent", "Edit(.harness/**)"])
REVIEW_FILE = re.compile(r"^[0-9a-f]{64}\.(?:json|diff|json\.rejected)$")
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


def _git(cwd, *args, index=None, timeout=HOOK_GIT_TIMEOUT, raw=False):
    git = gitsafe.git_binary()
    if not git:
        return None
    try:
        return subprocess.run([git] + gitsafe.HARDEN + ["-C", str(cwd)] + list(args), capture_output=True,
                              text=not raw, timeout=timeout, env=_env(index), cwd="/", stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired, UnicodeDecodeError):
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


def staged_paths(top, index=None, timeout=HOOK_GIT_TIMEOUT):
    """The paths the staged changes touch (both sides of a rename), or None when git cannot say."""
    r = _git(top, "diff", "--cached", "--name-only", "--no-textconv", "--no-renames", "-z", index=index,
             timeout=timeout, raw=True)
    if r is None or r.returncode != 0:
        return None
    return {p.decode("utf-8", "surrogateescape") for p in r.stdout.split(b"\0") if p}


def repo_filters(top, timeout=HOOK_GIT_TIMEOUT):
    """True when the repository's own config (or a file it includes) names a filter program, or
    git cannot say. `git add` would run it on the working tree. A filter in your global or system
    config, such as git-lfs, is a program you installed and is left alone."""
    r = _git(top, "config", "--show-scope", "--get-regexp", r"^filter\.", timeout=timeout)
    if r is None or r.returncode not in (0, 1):
        return True
    return any(line.split("\t", 1)[0] not in ("global", "system") for line in r.stdout.splitlines() if line)


def commit_fingerprint(top, cwd, options=None, adds=(), timeout=HOOK_GIT_TIMEOUT, current=None):
    """Fingerprint of what a commit would record. The hook runs before the whole shell command,
    so a `git add` earlier in it, `git commit -a` and `git commit <paths>` take changes that are
    not staged yet. Their diff is read from a copy of the index with those changes added, the
    way git builds it. adds is [(folder, git add arguments)] in the order they run. current is
    the fingerprint of the index as it is, when the caller has it already."""
    return _commit_state(top, cwd, options, adds, timeout, current)[0]


def _commit_state(top, cwd, options=None, adds=(), timeout=HOOK_GIT_TIMEOUT, current=None):
    """(fingerprint, staged paths) of what a commit would record; either is None when unknown.
    Paths are None for a commit of the index as it is: the caller reads those itself."""
    options = options or {}
    take_all, paths = options.get("all"), options.get("paths") or []
    if not take_all and not paths and not adds:
        return (current if current is not None else fingerprint(top, timeout=timeout)), None
    if repo_filters(top, timeout=timeout):
        return None, None
    r = _git(top, "rev-parse", "--git-path", "index", timeout=timeout)
    if r is None or r.returncode != 0:
        return None, None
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
                return None, None
        return fingerprint(top, index=index, timeout=timeout), staged_paths(top, index=index, timeout=timeout)


def staged_diff(top, timeout=CLI_GIT_TIMEOUT):
    """The staged diff's bytes, exactly what fingerprint() hashes, or None when git fails or the
    diff is over MAX_DIFF."""
    git = gitsafe.git_binary()
    if not git:
        return None
    try:
        r = subprocess.run([git] + gitsafe.HARDEN + ["-C", str(top)] + list(DIFF_ARGS), capture_output=True,
                           timeout=timeout, env=_env(), cwd="/", stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0 or len(r.stdout) > MAX_DIFF:
        return None
    return r.stdout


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


def _plain(text, limit=200):
    """Stamp text made safe for a terminal or a hook message: one line, no control or escape characters."""
    text = "".join(c if c.isprintable() else " " for c in str(text))
    return " ".join(text.split())[:limit]


def _finding(f):
    return "[%s] %s %s (%s:%d)" % (f["severity"], _plain(f["id"], 40), _plain(f["title"]), _plain(f["file"]), f["line"])


def _plural(n):
    return "" if n == 1 else "s"


def _verdict_lines(data):
    """[(blocks, message)] for a valid stamp; blocks marks the lines that explain a block."""
    stop = blocking(data)
    lines = []
    if stop:
        lines.append((True, "%d open critical or high security finding%s for these changes:" % (len(stop), _plural(len(stop)))))
        lines.extend((True, "  " + _finding(f)) for f in stop)
        lines.append((True, "fix them and review again, or record the risk as accepted in the stamp "
                            "(only on the owner's decision)"))
    rest = [f for f in data["security"]["findings"] if f["status"] == "open" and f["severity"] not in BLOCKING]
    if rest:
        lines.append((False, "%d open lower-severity security finding%s: see %s" %
                      (len(rest), _plural(len(rest)), _plain(data["security"]["report"]))))
    for name, what in (("qc", "QC"), ("security", "security")):
        if data[name]["status"] == "skipped":
            lines.append((False, "%s review was skipped for these changes" % what))
    fails = data["qc"]["counts"]["fail"]
    if fails:
        lines.append((False, "QC lists %d fail and error case%s: see %s" % (fails, _plural(fails), _plain(data["qc"]["report"]))))
    return lines


def verdict(data):
    """(block, messages) for a valid stamp."""
    lines = _verdict_lines(data)
    return any(b for b, _ in lines), [m for _, m in lines]


def _created(data):
    try:
        return calendar.timegm(time.strptime(data["created"][:19], "%Y-%m-%dT%H:%M:%S"))
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


def _reviews(root):
    return Path(root) / ".harness" / "reviews"


def stamps(root):
    """[(fingerprint, data)] for the valid stamps in .harness/reviews/, newest first: by created,
    then by file time. A stamp dated more than a day ahead is left out, or it would stay the
    newest for good."""
    found = []
    limit = time.time() + FUTURE_SLACK
    for name, st in safefs.list_dir(root, _reviews(root), limit=5000):
        fp = name[:-5]
        if not name.endswith(".json") or not FINGERPRINT.match(fp) or not stat.S_ISREG(st.st_mode):
            continue
        state, data = load_stamp(root, fp)
        created = _created(data) if state == "ok" else None
        if created is not None and created <= limit:
            found.append((created, st.st_mtime, fp, data))
    found.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [(fp, data) for _, _, fp, data in found]


def held_by_newest(root, paths):
    """[(blocks, message)] when the newest valid stamp lists open critical or high findings on a
    file among paths, else []. With paths None (git could not list them) every such finding counts."""
    newest = stamps(root)
    if not newest:
        return []
    fp, data = newest[0]
    hits = [f for f in blocking(data) if paths is None or os.path.normpath(f["file"]) in paths]
    if not hits:
        return []
    return ([(True, "%d open critical or high security finding%s from the last review (%s) on files still staged:"
                    % (len(hits), _plural(len(hits)), fp[:12]))]
            + [(True, "  " + _finding(f)) for f in hits]
            + [(True, "the staged changes are not the ones reviewed; " + AGAIN + " (or `harness review` "
                      "in a terminal), or record the risk as accepted in that stamp (only on the owner's decision)")])


def prune(root):
    """Delete stamps, staged-diff copies and rejected stamps in .harness/reviews/ older than 30
    days, so an old review does not make every later one read as stale. The newest valid stamp
    always stays: it is what holds back files with open findings."""
    folder = _reviews(root)
    cutoff = time.time() - PRUNE_AGE
    old = [n for n, st in safefs.list_dir(root, folder, limit=5000)
           if REVIEW_FILE.match(n) and stat.S_ISREG(st.st_mode) and st.st_mtime < cutoff]
    if not old:
        return
    newest = stamps(root)
    keep = newest[0][0] + ".json" if newest else None
    for name in old:
        if name != keep:
            try:
                safefs.remove(root, folder / name)
            except (safefs.Unsafe, OSError):
                pass


def skip_file_counts(root):
    """True when a .harness-skip at root keeps the gates out: it is yours, so untracked, or in a
    repository you trust. One that came with someone else's repository does not switch them off."""
    if not os.path.lexists(os.path.join(str(root), ".harness-skip")):
        return False
    from . import generate
    return generate.is_trusted(Path(root)) or not generate._tracked_any(Path(root), ".harness-skip")


def excluded(top):
    """True when the engine is off, or the repo (or the project it belongs to) is kept out by
    ~/.ai-rules/harness-exclude or by a .harness-skip that counts (skip_file_counts)."""
    if harness_off():
        return True
    patterns = project.load_excludes(SHARED / "harness-exclude")
    root, _ = project.locate(top)
    folders = [top] + ([root] if root is not None and root != top else [])
    if any(project.is_excluded(f, patterns, skip_file=False) for f in folders):
        return True
    return any(skip_file_counts(f) for f in folders)


def stamp_lines(root):
    """(block, [(blocks, message)]) for the staged changes of the repo holding root. For the git
    pre-commit hook: block on an open critical or high security finding in a stamp for exactly
    these changes or, with no valid stamp for them, in the newest stamp on a file still staged;
    every other outcome, an error included, is at most a warning."""
    try:
        top = toplevel(root)
        if top is None or excluded(top):
            return False, []
        fp = fingerprint(top)
        if fp == EMPTY:
            return False, []
        prune(top)
        state, info = load_stamp(top, fp) if fp is not None else ("unread", None)
        if state == "ok":
            lines = _verdict_lines(info)
            return any(b for b, _ in lines), lines
        held = held_by_newest(top, staged_paths(top))
        if held:
            return True, held
        if state == "unread":
            return False, [(False, "the staged changes could not be read, so the review stamp was not checked")]
        if state == "stale":
            return False, [(False, "the last review was for other changes, so " + NOT_RUN + "; " + FIX)]
        if state == "malformed":
            return False, [(False, "the review stamp %s is malformed and was ignored: %s" % (
                stamp_path(top, fp).relative_to(top), _plain("; ".join(info), 400)))]
        return False, [(False, NOT_RUN + "; " + FIX)]
    except Exception as exc:          # a broken check must never stop a commit by itself
        return False, [(False, "the review stamp was not checked (%s)" % _plain(exc))]


def stamp_verdict(root):
    """(block, messages): stamp_lines without the per-line marks."""
    block, lines = stamp_lines(root)
    return block, [m for _, m in lines]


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
# Git's own commands. An alias can never take one of these names, so only another word after
# `git` can be an alias that runs commit.
BUILTINS = INDEX_COMMANDS | {
    "commit", "add", "stage", "status", "log", "diff", "show", "push", "fetch", "branch", "checkout", "switch",
    "tag", "remote", "config", "grep", "ls-files", "ls-tree", "rev-parse", "rev-list", "init", "clone", "blame",
    "describe", "worktree", "submodule", "notes", "reflog", "shortlog", "clean", "commit-tree", "help", "version",
    "gc", "bisect", "cat-file", "for-each-ref", "symbolic-ref", "var", "whatchanged", "archive", "format-patch",
    "send-email", "range-diff", "maintenance", "sparse-checkout", "difftool", "mergetool", "lfs"}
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
    """{"all", "only", "paths", "dry_run", "no_verify"} for the words after `git commit`."""
    take_all, include, dry_run, no_verify, paths = False, False, False, False, []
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
            elif name == "--no-verify":
                no_verify = True
            elif name in COMMIT_VALUE_LONG and "=" not in a:
                i += 1
        elif a.startswith("-") and len(a) > 1:
            for n, c in enumerate(a[1:]):
                if c == "a":
                    take_all = True
                elif c == "i":
                    include = True
                elif c == "n":
                    no_verify = True
                elif c in COMMIT_VALUE_SHORT:
                    if n == len(a) - 2:
                        i += 1                # the value is the next word
                    break
                elif c in "Su":
                    break                     # optional value, only ever attached
        else:
            paths.append(a)
    return {"all": take_all, "only": not include, "paths": paths, "dry_run": dry_run, "no_verify": no_verify}


def find_commits(command, cwd, aliases=None):
    """One dict per `git commit` the shell command would run: folder, options (from
    _commit_options), adds (the `git add` runs before it, as (folder, arguments)) and other
    (git commands before it that change the index in ways the hook cannot replay). An alias of
    commit counts: one set with -c or --config-env on that git, and, when aliases is given, one
    that aliases(folder) -> {name: value} reports from the repository's config."""
    found, adds, other = [], [], []
    _scan(command, cwd, found, adds, other, 0, aliases)
    return found


def _alias_commit(value, rest):
    """The words after `commit` when an alias with this value runs git commit, else None. value
    None is an alias whose value cannot be known here (--config-env), so it counts."""
    if value is None:
        return list(rest)
    value = value.strip()
    if value.startswith("!"):
        return list(rest) if re.search(r"\bcommit\b", value) else None
    try:
        words = shlex.split(value)
    except ValueError:
        return list(rest) if "commit" in value else None
    return words[1:] + list(rest) if words and words[0] == "commit" else None


def _scan(command, cwd, found, adds, other, depth, aliases=None):
    for words in _simple_commands(command) or []:
        words = _strip_prefix(words)
        if not words:
            continue
        name = os.path.basename(words[0])
        if name == "cd" and len(words) > 1 and "$" not in words[1]:
            cwd = os.path.join(cwd, os.path.expanduser(words[1]))
            continue
        if name in SHELLS and "-c" in words[1:-1] and depth < 3:
            _scan(words[words.index("-c", 1) + 1], cwd, found, adds, other, depth + 1, aliases)
            continue
        if name != "git":
            continue
        folder, i, inline = cwd, 1, {}
        while i < len(words) and words[i].startswith("-"):
            opt = words[i].split("=", 1)[0]
            value = words[i].split("=", 1)[1] if "=" in words[i] else (words[i + 1] if i + 1 < len(words) else "")
            if opt in ("-C", "--work-tree") and value:
                folder = os.path.join(folder, os.path.expanduser(value))
            elif opt in ("-c", "--config-env") and value.lower().startswith("alias.") and "=" in value:
                key, _, val = value.partition("=")
                inline[key[len("alias."):].lower()] = val if opt == "-c" else None
            i += 2 if opt in GIT_VALUE_OPTIONS and "=" not in words[i] else 1
        sub, rest = (words[i], words[i + 1:]) if i < len(words) else ("", [])
        if sub and sub not in BUILTINS:
            known = inline if sub.lower() in inline else (aliases(folder) if aliases else {})
            if sub.lower() in known:
                taken = _alias_commit(known[sub.lower()], rest)
                if taken is not None:
                    sub, rest = "commit", taken
        if sub == "commit":
            found.append({"folder": folder, "options": _commit_options(rest), "adds": list(adds),
                          "other": list(other)})
        elif sub in ("add", "stage"):
            adds.append((folder, rest))
        elif sub in INDEX_COMMANDS:
            other.append((folder, sub))


def repo_aliases(folder):
    """{name: value} of the git aliases the repository holding folder has configured, {} when none
    or git fails. Reading config runs nothing."""
    r = _git(folder, "config", "-z", "--get-regexp", r"^alias\.")
    if r is None or r.returncode != 0:
        return {}
    out = {}
    for entry in r.stdout.split("\0"):
        key, _, value = entry.partition("\n")
        if key.lower().startswith("alias."):
            out[key[len("alias."):].lower()] = value
    return out


def check_commit(commit):
    """(block, message) for a find_commits entry, or None when there is nothing to say.

    An open critical or high finding holds a commit back: in a valid stamp for what it commits,
    in the stamp for the index as it stands, or, with no valid stamp for either, in the newest
    stamp on a file still staged. A missing, stale or malformed stamp and staging the gate
    cannot check in advance are warnings, as in the git hook."""
    folder, options = commit["folder"], commit["options"]
    if options["dry_run"]:
        return None
    top = toplevel(folder)
    if top is None or excluded(top):
        return None
    prune(top)
    current = fingerprint(top)
    blocked = _blocking(top, current)
    if blocked and options.get("no_verify"):
        # --no-verify skips the git hook, the only other check between this command and the commit.
        return True, blocked
    same = [(f, x) for f, x in commit["other"] if toplevel(f) == top]
    if same:
        if blocked:
            return True, blocked
        return False, ("Review gate note for %s: this command runs git %s before git commit, so the gate "
                       "cannot check the result in advance. Run that on its own first, then /precommit."
                       % (top, ", git ".join(sorted({x for _, x in same}))))
    adds = [(f, args) for f, args in commit["adds"] if toplevel(f) == top]
    fp, paths = _commit_state(top, folder, options, adds, current=current)
    if fp is None:
        log({"event": "no-fingerprint", "folder": str(folder)})
        if blocked:
            return True, blocked
        return False, ("Review gate note for %s: the gate could not work out what this commit records (a filter "
                       "in this repository's git config, or git was too slow), so it was not checked. Stage the "
                       "changes on their own first, then /precommit." % top)
    if fp == EMPTY:
        return None
    state, info = load_stamp(top, fp)
    if state == "ok":
        block, messages = verdict(info)
        if block:
            return True, _held(top, messages)
        return (False, "\n".join(messages)) if messages else None
    if blocked:
        # Staging more in the same command must not slip past findings already open for the index.
        return True, blocked
    if fp != current:
        held = held_by_newest(top, paths)
        if held:
            return True, _held(top, [m for _, m in held])
    lines = ["Review gate note for %s: %s (fingerprint %s)." % (top, NOT_RUN, fp[:12])]
    if state == "malformed":
        lines.append("The stamp %s is malformed: %s." % (stamp_path(top, fp).relative_to(top), _plain("; ".join(info), 400)))
    elif state == "stale":
        lines.append("The last review was for other changes.")
    if fp != current:
        lines.append("This commit takes changes that are not staged yet (git add in the same command, -a, "
                     "or paths), so a review of the staged changes would not cover them.")
    lines.append("Run /precommit to review the staged changes and write the stamp.")
    return False, "\n".join(lines)


def _held(top, messages):
    return "Commit held back in %s by the pre-commit review.\n%s" % (top, "\n".join(messages))


def _blocking(top, fp):
    """The hold-back message for the index as it stands, else None: a valid stamp for fp with open
    critical or high findings, or with no valid stamp for fp (or fp None, unreadable) the newest
    stamp's open critical or high findings on files still staged."""
    if fp == EMPTY:
        return None
    if fp is not None:
        state, info = load_stamp(top, fp)
        if state == "ok":
            block, messages = verdict(info)
            return _held(top, messages) if block else None
    held = held_by_newest(top, staged_paths(top))
    return _held(top, [m for _, m in held]) if held else None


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
        # Not "commit": an alias such as `git ci` runs commit without the word.
        if not isinstance(command, str) or "git" not in command:
            return 0
        cwd = payload.get("cwd")
        cwd = cwd if isinstance(cwd, str) and cwd.startswith("/") else default_cwd or os.getcwd()
        results = [r for r in map(check_commit, find_commits(command, cwd, repo_aliases)) if r]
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
(the sha256 of `git diff --cached --binary --no-color --no-ext-diff --no-textconv`). The staged diff, byte for byte, is in {diff}: review that file and the files it touches. Bash is not available in this run, so neither you nor the subagents can run git; read the diff file instead. Do not edit anything outside .harness/: that would change what is being reviewed.

1. Use the qc-analyst subagent on the staged changes: give it the diff file {diff}, and tell it the caller is the precommit flow and that Bash is not available. From the JSON line it returns, write the stamp {stamp}:
   {{"version": 1, "fingerprint": "{fp}", "created": "<now, ISO-8601 UTC such as 2026-01-31T14:05:00Z>", "qc": {{"status": "done", "report": "<its report path>", "counts": {{"pass": 0, "fail": 0, "rare": 0}}}}, "security": {{"status": "skipped", "report": "", "findings": []}}}}
2. Use the security-reviewer subagent on the staged changes: give it the diff file {diff} and the fingerprint, and tell it the caller is the precommit flow and that Bash is not available. It replaces the security key of the stamp. If it did not, write the security key yourself from its findings:
   {{"status": "done", "report": "<its report path>", "findings": [{{"id": "S1", "severity": "critical|high|medium|low|info", "title": "...", "file": "path", "line": 0, "status": "open"}}]}}
   New findings are open. Never mark a finding fixed or accepted on your own judgment.
3. If a subagent is not available, set its section's status to "skipped" with an empty report, and say so.
4. Paths in the stamp are relative to the repository root. Keep the stamp valid JSON with exactly these keys.
5. End with a short summary: QC counts, security findings by severity, every open critical or high finding with file and line, and the report and stamp paths.
"""


def agent_definitions():
    """{name: --agents definition} for the review agents, read from the install
    (~/.ai-rules/agents/definitions), or None when one is missing or out of date. Passed to Claude
    so that a repository's .claude/agents/ cannot stand in for them. Bash is left out of their
    tools: the headless review takes it away."""
    out = {}
    for name in REVIEW_AGENTS:
        try:
            text = (SHARED / "agents" / "definitions" / (name + ".md")).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return None
        parts = text.split("---\n", 2)
        if len(parts) != 3 or parts[0].strip():
            return None
        meta = {}
        for line in parts[1].splitlines():
            key, sep, value = line.partition(":")
            if sep:
                meta[key.strip()] = value.strip()
        tools = [t.strip() for t in meta.get("tools", "").split(",") if t.strip()]
        if meta.get("name") != name or not meta.get("description") or "Write" not in tools or not parts[2].strip():
            return None
        spec = {"description": meta["description"], "prompt": parts[2].strip(),
                "tools": [t for t in tools if t != "Bash"]}
        if meta.get("model"):
            spec["model"] = meta["model"]
        out[name] = spec
    return out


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
    commit or the review did not produce a valid stamp, 2 Claude Code cannot run the review or may
    not (a repository you have not trusted), 3 not a git repository."""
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

    # claude -p never shows the workspace trust dialog, so whatever the repository configures for
    # Claude Code would load. Only your own repositories are reviewed headless.
    from . import generate
    if not generate.is_trusted(top):
        out("harness review: %s is not on your trust list, and a headless Claude Code run skips the workspace "
            "trust dialog. Run `harness trust %s` if the repository is yours, or run /precommit in a session."
            % (top, top))
        return 2
    harness, reviews = top / ".harness", _reviews(top)
    if not safefs.is_dir(top, harness):
        out("harness review: %s is missing or not a plain folder (a symlink, say); run `harness init` first" % harness)
        return 2
    if os.path.lexists(str(reviews)) and not safefs.is_dir(top, reviews):
        out("harness review: .harness/reviews in %s is not a plain folder (a symlink, say); remove it first" % top)
        return 2
    agents = agent_definitions()
    if agents is None:
        out("harness review: the qc-analyst and security-reviewer definitions in %s are missing or out of date; "
            "run install.sh to update the agents" % (SHARED / "agents" / "definitions"))
        return 2
    claude = _claude()
    if not claude:
        out("harness review: the claude command was not found. Install Claude Code, or run /precommit "
            "in your agent, which writes the same stamp.")
        return 2
    try:
        helptext = subprocess.run([claude, "--help"], capture_output=True, text=True, timeout=60,
                                  stdin=subprocess.DEVNULL, cwd="/").stdout
    except (OSError, subprocess.TimeoutExpired):
        helptext = ""
    missing = [flag for flag in CLAUDE_FLAGS if flag not in helptext]
    if missing:
        out("harness review: this claude has no %s, which a headless review needs. Update Claude Code, "
            "or run /precommit in a session." % ", ".join(missing))
        return 2

    diff = staged_diff(top)
    if diff is None:
        out("harness review: could not read the staged changes in %s, or the diff is over %d MB; run /precommit "
            "in a session" % (top, MAX_DIFF // 1_000_000))
        return 1
    if hashlib.sha256(diff).hexdigest() != fp:
        out("harness review: the staged changes changed while the review was starting; run harness review again")
        return 1
    diff_path = reviews / (fp + ".diff")
    try:
        safefs.write_bytes(top, diff_path, diff)
    except (safefs.Unsafe, OSError) as exc:
        out("harness review: could not write %s (%s)" % (diff_path.relative_to(top), exc))
        return 2
    prune(top)

    prompt = PROMPT.format(fp=fp, stamp=stamp_path(top, fp).relative_to(top), diff=diff_path.relative_to(top))
    # Project and local settings (hooks, permissions, .mcp.json) stay out, every MCP server not
    # named here stays out, and the review agents come from the install. The prompt goes right
    # after -p, and the variadic --allowedTools goes last, or it would swallow what follows.
    cmd = [claude, "-p", prompt, "--setting-sources", "user", "--strict-mcp-config", "--agents", json.dumps(agents),
           "--permission-prompts", "none", "--disallowedTools", "Bash", "--allowedTools", ALLOWED_TOOLS]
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
